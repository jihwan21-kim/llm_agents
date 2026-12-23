import json
import tempfile
import unittest
from pathlib import Path

from convert_legacy_recording import reconstruct_transitions, convert


class ReconstructTransitionsTests(unittest.TestCase):
    def test_url_change_becomes_a_forward_edge_from_the_active_step(self):
        steps = [
            {"index": 0, "url": "https://x.test/", "timestamp": 100},
            {"index": 1, "url": "https://x.test/", "timestamp": 200},   # fill frame
            {"index": 2, "url": "https://x.test/next", "timestamp": 400},
        ]
        actions = [
            {"type": "navigate", "url": "https://x.test/", "timestamp": 90},
            {"type": "click", "selector": "#email", "tag": "input", "timestamp": 150},
            {"type": "click", "selector": "form > button", "tag": "button", "timestamp": 300},
            {"type": "submit", "selector": "form", "tag": "form", "timestamp": 300},
            {"type": "navigate", "url": "https://x.test/next", "timestamp": 320},
        ]
        edges = reconstruct_transitions(steps, actions)
        # The navigation to /next is triggered from the second same-URL frame
        # (state 1, active at t=300), landing on state 2.
        self.assertTrue(any(e["from"] == 1 and e["to"] == 2 and e["kind"] == "submit"
                            for e in edges))
        self.assertTrue(any(e["from"] == 1 and e["to"] == 2 and e["tag"] == "button"
                            for e in edges))
        # The field click (an input, no URL change) is never a forward edge.
        self.assertFalse(any(e["selector"] == "#email" for e in edges))

    def test_no_navigation_yields_no_edges(self):
        steps = [{"index": 0, "url": "https://x.test/", "timestamp": 100},
                 {"index": 1, "url": "https://x.test/", "timestamp": 200}]
        actions = [{"type": "click", "selector": "#a", "tag": "input", "timestamp": 150}]
        self.assertEqual(reconstruct_transitions(steps, actions), [])


class ConvertRoundTripTests(unittest.TestCase):
    def test_converted_recording_loads_and_advances(self):
        from capture_replay import CaptureReplay
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / "old"; old.mkdir()
            a = "https://p.test/login"
            b = "https://p.test/done"
            (old / "bundle.json").write_text(json.dumps({
                "startUrl": a,
                "steps": [
                    {"index": 0, "url": a, "timestamp": 100,
                     "domSnapshotFile": "step-000.html"},
                    {"index": 1, "url": b, "timestamp": 300,
                     "domSnapshotFile": "step-001.html"},
                ]}), encoding="utf-8")
            (old / "actions.json").write_text(json.dumps([
                {"type": "navigate", "url": a, "timestamp": 90},
                {"type": "click", "selector": "form > button", "tag": "button",
                 "timestamp": 200},
                {"type": "submit", "selector": "form", "tag": "form", "timestamp": 200},
                {"type": "navigate", "url": b, "timestamp": 220},
            ]), encoding="utf-8")
            (old / "step-000.html").write_text(
                '<html><head><link rel="stylesheet" href="/s.css"></head>'
                '<body><form><input id="u"><button>Go</button></form></body></html>',
                encoding="utf-8")
            (old / "step-001.html").write_text(
                "<html><body><h1>Done</h1></body></html>", encoding="utf-8")
            (old / "trace.har").write_text(json.dumps({"log": {"entries": [
                {"request": {"method": "GET", "url": "https://p.test/s.css"},
                 "response": {"status": 200, "content": {
                     "text": "body{color:red}", "mimeType": "text/css"}}},
            ]}}), encoding="utf-8")

            out = Path(tmp) / "new"
            bundle = convert(old, out, app="p-test",
                             labels={"0": ["Email", "Password"]})
            # Current-format artefacts are present.
            self.assertTrue(bundle["transitions"])
            for f in ("bundle.json", "transitions.json", "session-labels.json",
                      "navigation-analysis.json", "assets.json", "trace.har"):
                self.assertTrue((out / f).exists(), f)
            # The replay loads it and carries the recorded stylesheet asset.
            cap = CaptureReplay(out, clean_urls=True)
            self.assertIn(0, cap.pages)
            page = cap.pages[0].decode()
            self.assertIn("/__mock_capture/assets/", page)


if __name__ == "__main__":
    unittest.main()
