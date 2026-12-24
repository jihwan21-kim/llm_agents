"""Session tracking on labelled offline recordings. All data is synthetic.

Covers the label file, flow construction, tracker injection, both replay
proxies' same-origin event endpoint and the recorder's label command.
"""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

from session_lab import lab
import label_recording


def make_recording(directory, host="flow.example.test", scheme="https"):
    """States: 0 landing, 1 email, 2 email error, 3 loading, 4 password, 5 done."""
    directory.mkdir(parents=True, exist_ok=True)
    base = f"{scheme}://{host}"
    paths = ["/", "/signin", "/signin", "/wait", "/password", "/done"]
    steps = [{"index": i, "url": base + p, "html": f"step-{i:03d}.html",
              "screenshot": f"step-{i:03d}.png"} for i, p in enumerate(paths)]
    edges = [(0, 1, "#start"), (1, 2, "#next"), (2, 3, "#next"),
             (3, 4, "#go"), (4, 5, "#login")]
    (directory / "bundle.json").write_text(json.dumps({
        "version": 2, "app": "synthetic-shop", "id": "flow-20261218T000000Z",
        "startUrl": base + "/",
        "steps": steps,
        "transitions": [{"from": a, "to": b, "selector": sel, "kind": "click",
                         "outcome": "changed", "observed": True}
                        for a, b, sel in edges],
    }), encoding="utf-8")
    bodies = [
        "<h1>Welcome</h1><button id='start'>Start</button>",
        "<h1>Email</h1><input type='email'><button id='next'>Next</button>",
        "<h1>Email again</h1><input type='email'><button id='next'>Next</button>",
        "<h1>Loading</h1><button id='go'>Go</button>",
        "<h1>Password</h1><input type='password'><button id='login'>Log in</button>",
        "<h1>Done</h1>",
    ]
    for i, body in enumerate(bodies):
        (directory / f"step-{i:03d}.html").write_text(
            f"<!doctype html><html><body>{body}</body></html>", encoding="utf-8")
    (directory / "trace.har").write_text(json.dumps({"log": {"entries": []}}),
                                         encoding="utf-8")
    return directory


def fake_mitmproxy():
    class FakeResponse:
        @staticmethod
        def make(status, body, headers):
            return types.SimpleNamespace(status_code=status, content=body,
                                         headers=dict(headers))
    http = types.ModuleType("mitmproxy.http")
    http.Response = FakeResponse
    root = types.ModuleType("mitmproxy")
    root.http = http
    options = types.ModuleType("mitmproxy.options")
    options.Options = object
    tools = types.ModuleType("mitmproxy.tools")
    dump = types.ModuleType("mitmproxy.tools.dump")
    dump.DumpMaster = object
    return {"mitmproxy": root, "mitmproxy.http": http, "mitmproxy.options": options,
            "mitmproxy.tools": tools, "mitmproxy.tools.dump": dump}


class IsolatedLab(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        patches = [mock.patch.object(lab, "DATABASE", self.root / "sessions.sqlite3"),
                   mock.patch.dict(lab.RECORDED, clear=True)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)


class DisabledControlStripTests(unittest.TestCase):
    def test_disabled_and_readonly_are_stripped(self):
        from capture_replay import SnapshotSanitizer
        raw = ("<html><body><form>"
               "<input id='email' type='email' readonly>"
               "<button id='buy' disabled aria-disabled='true'>Buy Now</button>"
               "</form></body></html>")
        san = SnapshotSanitizer("https://shop.test/", {}, {})
        san.feed(raw); san.close()
        page = "".join(san.result)
        # The captured JS that would enable these never runs in replay, so the
        # controls must not stay disabled/read-only.
        self.assertNotIn("disabled", page.lower())
        self.assertNotIn("readonly", page.lower())
        # The controls themselves survive.
        self.assertIn("id=\"email\"", page)
        self.assertIn("id=\"buy\"", page)


class SiblingFrameTransitionTests(unittest.TestCase):
    def test_recorded_advance_click_marks_submitted(self):
        from capture_replay import CaptureReplay, SESSION_JS
        from session_lab import lab
        import html as _html, re
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            start = "https://pay.test/checkout"
            # A login/checkout form whose submit button advances via a recorded
            # click. The tracker must mark Submitted on that click even though
            # the button carries no usable label (a JS-rendered SPA button).
            steps = [{"url": start, "html": "s0.html"}, {"url": start, "html": "s1.html"}]
            (f / "bundle.json").write_text(json.dumps(
                {"app": "pay", "id": "x", "startUrl": start, "steps": steps,
                 "transitions": [{"from": 0, "to": 1, "selector": "#go", "kind": "click",
                                  "outcome": "changed", "observed": True}]}), encoding="utf-8")
            (f / "s0.html").write_text(
                "<html><body><input type='email'><button id='go' type='button'></button>"
                "</body></html>", encoding="utf-8")
            (f / "s1.html").write_text("<html><body>done</body></html>", encoding="utf-8")
            (f / "trace.har").write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")
            lab.save_labels(f, {0: ["Email"]})
            cap = CaptureReplay(f, clean_urls=True)
            page = cap.pages[0].decode()
            selectors = json.loads(_html.unescape(
                re.search(r'data-advance-selectors="([^"]*)"', page).group(1)))
            self.assertIn("#go", selectors)
            self.assertIn("isAdvanceClick", SESSION_JS)

    def test_same_url_sibling_inherits_session_flow_step(self):
        from capture_replay import CaptureReplay
        from session_lab import lab
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            start = "https://pay.test/checkout"
            # The checkout page is captured as two same-URL frames; only the
            # second (state 1) carries the session labels. Replay may show the
            # first (state 0), so it must inherit the same flow step or field
            # fills record nothing.
            steps = [{"url": start, "html": "s0.html"}, {"url": start, "html": "s1.html"}]
            (f / "bundle.json").write_text(json.dumps(
                {"app": "pay", "id": "x", "startUrl": start, "steps": steps,
                 "transitions": [{"from": 0, "to": 1, "selector": "body", "kind": "click",
                                  "outcome": "changed", "observed": True}]}), encoding="utf-8")
            for name in ("s0.html", "s1.html"):
                (f / name).write_text(
                    "<html><body><input type='email'></body></html>", encoding="utf-8")
            (f / "trace.har").write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")
            lab.save_labels(f, {1: ["Email", "Card"]})
            cap = CaptureReplay(f, clean_urls=True)
            self.assertEqual(cap.session_state_steps.get(1), 0)
            # The unlabelled same-URL sibling (shown frame) inherits the step.
            self.assertEqual(cap.session_state_steps.get(0), 0)

    def test_same_url_sibling_button_advances(self):
        from capture_replay import CaptureReplay
        import html as _html, re
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            chal = "https://chal.test/c.html"; pop = "https://pop.test/"; shop = "https://shop.test/pay"
            steps = [{"url": chal, "html": "s0.html"}, {"url": pop, "html": "s1.html"},
                     {"url": pop, "html": "s2.html"}, {"url": shop, "html": "s3.html"}]
            # The advancing button (#entryBtn) was recorded on the SECOND
            # same-URL snapshot (2->3); the first frame's own click lands on a
            # different element (.content, 1->2).
            trans = [{"from": 0, "to": 1, "selector": "body", "kind": "click",
                      "outcome": "changed", "observed": True},
                     {"from": 1, "to": 2, "selector": "div.content", "kind": "click",
                      "outcome": "changed", "observed": True},
                     {"from": 2, "to": 3, "selector": "#entryBtn", "kind": "click",
                      "outcome": "changed", "observed": True}]
            (f / "bundle.json").write_text(json.dumps(
                {"startUrl": chal, "steps": steps, "transitions": trans}), encoding="utf-8")
            (f / "s0.html").write_text("<html><body><div id=t>c</div></body></html>", encoding="utf-8")
            pop_html = ("<html><body><div class='content'>info</div>"
                        "<div class='actions'><button id='entryBtn'>Go</button></div></body></html>")
            (f / "s1.html").write_text(pop_html, encoding="utf-8")
            (f / "s2.html").write_text(pop_html, encoding="utf-8")
            (f / "s3.html").write_text("<html><body><input name=card></body></html>", encoding="utf-8")
            (f / "trace.har").write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")
            cap = CaptureReplay(f, clean_urls=True)
            self.assertEqual(cap.same_path_siblings.get(1), [2])
            page = cap.pages[1].decode()
            edges = json.loads(_html.unescape(
                re.search(r'data-transitions="([^"]*)"', page).group(1)))
            # The sibling button is offered on the first frame, to its recorded
            # destination (the checkout), marked as coming from the sibling.
            sibling = [e for e in edges if e["selector"] == "#entryBtn"]
            self.assertEqual(len(sibling), 1)
            self.assertEqual(sibling[0]["to"], 3)
            self.assertEqual(sibling[0].get("sibling_from"), 2)
            # The frame's own transition is still present and takes its selector.
            self.assertTrue(any(e["selector"] == "div.content" and e["to"] == 2 for e in edges))


class HttpRecordingInAllRecordingsTests(unittest.TestCase):
    def test_http_start_url_recording_loads(self):
        import json as _json, tempfile as _tf
        from pathlib import Path as _P
        import run_capture_proxy as rp
        from session_lab import lab as _lab
        with _tf.TemporaryDirectory() as t:
            f = _P(t) / "rec"; f.mkdir()
            start = "http://phish.test/login"
            (f / "bundle.json").write_text(_json.dumps(
                {"startUrl": start,
                 "steps": [{"url": start, "html": "s0.html"}],
                 "transitions": []}), encoding="utf-8")
            (f / "s0.html").write_text("<html><body><input></body></html>", encoding="utf-8")
            (f / "trace.har").write_text(_json.dumps({"log": {"entries": []}}), encoding="utf-8")
            _lab.DATABASE = str(_P(t) / "s.sqlite3")
            addon = rp.ConfiguredMailboxProxy(folders=[str(f)], lenient=True)
            # An http:// start URL now loads in the all-recordings proxy.
            self.assertIn("phish.test", addon.captures)
            self.assertTrue(addon.captures["phish.test"].start_url.startswith("http://"))

class RobustHarAndSaveTests(unittest.TestCase):
    def test_chunked_reader_round_trips_large_json(self):
        from record_site import read_json_lenient
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "big.json"
            payload = {"items": ["x" * 1000 for _ in range(3000)]}
            f.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(read_json_lenient(f), payload)

    def test_sanitize_uses_lenient_reader_and_strips_sensitive(self):
        from record_site import sanitize_har, read_json_lenient
        with tempfile.TemporaryDirectory() as t:
            raw = Path(t) / "raw.har"; clean = Path(t) / "trace.har"
            raw.write_text(json.dumps({"log": {"pages": [{"title": "secret"}], "entries": [
                {"request": {"method": "GET", "url": "https://x/a.css",
                             "headers": [{"n": "Cookie"}], "cookies": [{"c": 1}]},
                 "response": {"headers": [{"h": 1}], "cookies": [{"c": 1}],
                              "content": {"mimeType": "text/css", "text": "b{}"}}},
                {"request": {"method": "POST", "url": "https://x/submit"},
                 "response": {"content": {"text": "pw"}}}]}}), encoding="utf-8")
            kept = sanitize_har(raw, clean)
            self.assertEqual(kept, 1)
            data = read_json_lenient(clean)
            self.assertEqual(data["log"]["pages"], [])
            entries = data["log"]["entries"]
            self.assertEqual([e["request"]["method"] for e in entries], ["GET"])
            self.assertEqual(entries[0]["request"]["headers"], [])
            self.assertEqual(entries[0]["request"]["cookies"], [])

    def test_sanitize_drops_oversized_bodies_keeps_small(self):
        from record_site import sanitize_har, read_json_lenient, MAX_EMBEDDED_BODY
        with tempfile.TemporaryDirectory() as t:
            raw = Path(t) / "raw.har"; clean = Path(t) / "trace.har"
            big = "A" * (MAX_EMBEDDED_BODY + 10)
            raw.write_text(json.dumps({"log": {"entries": [
                {"request": {"method": "GET", "url": "https://x/huge.pdf"},
                 "response": {"content": {"mimeType": "application/pdf", "text": big}}},
                {"request": {"method": "GET", "url": "https://x/a.css"},
                 "response": {"content": {"mimeType": "text/css", "text": "b{}"}}}]}},
                ), encoding="utf-8")
            sanitize_har(raw, clean)
            data = read_json_lenient(clean)
            by_url = {e["request"]["url"]: e["response"]["content"]
                      for e in data["log"]["entries"]}
            self.assertEqual(by_url["https://x/huge.pdf"]["text"], "")
            self.assertTrue(by_url["https://x/huge.pdf"].get("_droppedLargeBody"))
            self.assertEqual(by_url["https://x/a.css"]["text"], "b{}")
            self.assertLess(clean.stat().st_size, 10000)

    def test_analyze_recording_reads_har_robustly(self):
        from navigation_analysis import analyze_recording
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "bundle.json").write_text(json.dumps(
                {"startUrl": "https://x/p.html",
                 "steps": [{"index": 0, "url": "https://x/p.html", "html": "step-000.html"}],
                 "transitions": []}), encoding="utf-8")
            (d / "step-000.html").write_text(
                "<html><body><a href='/n'>n</a></body></html>", encoding="utf-8")
            (d / "trace.har").write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")
            report = analyze_recording(d)
            self.assertIn("html_route_count", report)

    def test_replay_tolerates_a_missing_trace_har(self):
        from capture_replay import CaptureReplay
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            a = "https://g.test/p.html"
            (f / "bundle.json").write_text(json.dumps(
                {"startUrl": a, "steps": [{"url": a, "html": "s0.html"}],
                 "transitions": []}), encoding="utf-8")
            (f / "s0.html").write_text("<html><body>hi</body></html>", encoding="utf-8")
            cap = CaptureReplay(f)
            self.assertEqual(cap.respond("GET", "/p.html")[0], 200)


class LabelAndFlowTests(IsolatedLab):
    def test_labels_round_trip_without_touching_bundle(self):
        folder = make_recording(self.root / "rec")
        before = (folder / "bundle.json").read_bytes()
        lab.save_labels(folder, {4: "Password", 1: "Email"})
        self.assertEqual(lab.load_labels(folder), {1: ["Email"], 4: ["Password"]})
        self.assertEqual((folder / "bundle.json").read_bytes(), before)
        lab.save_labels(folder, {})
        self.assertFalse((folder / lab.LABELS_FILE).exists())

    def test_category_numbers_and_names_resolve(self):
        self.assertEqual(lab.resolve_category("1"), "Email")
        self.assertEqual(lab.resolve_category("password"), "Password")
        with self.assertRaises(ValueError):
            lab.resolve_category("Bank PIN")

    def test_states_sharing_a_category_form_one_ordered_step(self):
        steps = [{}] * 6
        key, pages, state_steps = lab.recorded_flow(
            {"app": "a", "id": "b"}, steps, {4: "Password", 1: "Email", 2: "Email"},
            lambda i: f"https://x.test/?_step={i}")
        self.assertEqual(key, "a/b")
        self.assertEqual([p["category"] for p in pages], ["Email", "Password"])
        self.assertEqual(pages[0]["states"], [1, 2])
        self.assertEqual(pages[0]["url"], "https://x.test/?_step=1")
        self.assertEqual(state_steps, {1: 0, 2: 0, 4: 1})
        self.assertIsNone(lab.recorded_flow({}, steps, {}, str))

    def test_label_cli_sets_lists_and_removes(self):
        folder = make_recording(self.root / "rec")
        with contextlib.redirect_stdout(io.StringIO()):
            label_recording.main([str(folder), "--set", "1=1", "--set", "4=Password"])
        self.assertEqual(lab.load_labels(folder), {1: ["Email"], 4: ["Password"]})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            label_recording.main([str(folder), "--set", "4=-", "--list"])
        # --list only displays; it does not apply --set.
        self.assertEqual(lab.load_labels(folder), {1: ["Email"], 4: ["Password"]})
        with contextlib.redirect_stdout(io.StringIO()):
            label_recording.main([str(folder), "--set", "4=-"])
        self.assertEqual(lab.load_labels(folder), {1: ["Email"]})
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            label_recording.main([str(folder), "--set", "99=1"])


class ReplayInjectionTests(IsolatedLab):
    def test_unlabelled_recording_has_no_tracker(self):
        from capture_replay import CaptureReplay, SESSION_TRACKER
        capture = CaptureReplay(make_recording(self.root / "rec"))
        self.assertIsNone(capture.session_flow)
        self.assertTrue(all(SESSION_TRACKER.encode() not in page
                            for page in capture.pages.values()))
        self.assertEqual(capture.respond("GET", SESSION_TRACKER)[0], 404)

    def test_labelled_recording_injects_tracker_on_every_screen(self):
        from capture_replay import CaptureReplay, SESSION_TRACKER, SESSION_EVENTS
        folder = make_recording(self.root / "rec")
        lab.save_labels(folder, {1: "Email", 2: "Email", 4: "Password"})
        capture = CaptureReplay(folder)
        key, pages = capture.session_flow
        self.assertEqual(key, "synthetic-shop/flow-20261218T000000Z")
        self.assertEqual(pages[1]["url"], "https://flow.example.test/password?_step=4")
        for index, page in capture.pages.items():
            self.assertIn(f'src="{SESSION_TRACKER}" data-state="{index}"'.encode(), page)
        status, body, mime = capture.respond("GET", SESSION_TRACKER)
        self.assertEqual((status, mime), (200, "text/javascript; charset=utf-8"))
        self.assertIn(SESSION_EVENTS.encode(), body)
        # The tracker never reads or posts field values.
        self.assertNotIn(b"body.value", body)
        self.assertNotIn(b"value:", body)


class ProxyEndpointTests(IsolatedLab):
    def request(self, proxy, host, path, method="GET", body=None, origin=True,
                scheme="https"):
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if origin:
            headers["Origin"] = origin if isinstance(origin, str) else f"{scheme}://{host}"
        raw = json.dumps(body).encode() if body is not None else b""
        request = types.SimpleNamespace(
            scheme=scheme, host=host, path=path, port=443 if scheme == "https" else 80,
            method=method, headers=headers, raw_content=raw, pretty_url=path,
            get_text=lambda strict=False: raw.decode())
        flow = types.SimpleNamespace(request=request, response=None)
        proxy.handle(flow)
        return flow.response

    def run_flow(self, proxy, host):
        post = lambda data, **kw: self.request(proxy, host, "/__mock_capture/session",
                                               "POST", data, **kw)
        first = post({"step": 0, "action": "Entered"})
        self.assertEqual(first.status_code, 200)
        token = json.loads(first.content)["token"]
        self.assertEqual(post({"step": 1, "action": "Entered", "token": token}).status_code, 400)
        for data in ({"step": 0, "action": "Filled", "token": token},
                     {"step": 0, "action": "Submitted", "token": token},
                     {"step": 1, "action": "Entered", "token": token}):
            self.assertEqual(post(data).status_code, 200, data)
        self.assertEqual(post({"step": 0, "action": "Entered"},
                              origin="https://evil.example.test").status_code, 403)
        self.assertEqual(post({"site": "demo", "step": 0, "action": "Entered"}).status_code, 400)
        runs = lab.history()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["site"], "synthetic-shop/flow-20261218T000000Z")
        self.assertEqual(runs[0]["states"], ["Submitted", "Entered"])
        catalog = self.request(proxy, "mock.test", "/session-lab/api/catalog",
                               origin=False, scheme="http")
        self.assertEqual(catalog.status_code, 200)
        self.assertIn("synthetic-shop/flow-20261218T000000Z", json.loads(catalog.content))

    def test_single_recording_proxy_tracks_labelled_steps(self):
        folder = make_recording(self.root / "rec")
        lab.save_labels(folder, {1: "Email", 4: "Password"})
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with contextlib.redirect_stdout(io.StringIO()):
                proxy = run_capture_proxy.RecordedMockProxy(folder)
            proxy.logfile = self.root / "proxy.jsonl"
            self.run_flow(proxy, "flow.example.test")
            logged = (self.root / "proxy.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("token", logged)
        sys.modules.pop("run_capture_proxy", None)

    def test_mailbox_proxy_tracks_labelled_steps(self):
        folder = make_recording(self.root / "recordings" / "alpha")
        lab.save_labels(folder, {1: "Email", 4: "Password"})
        manifest = self.root / "mailbox.json"
        manifest.write_text(json.dumps({"recordings": ["recordings/alpha"]}), encoding="utf-8")
        from mailbox_recordings import load_recording_directories
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with mock.patch.object(run_capture_proxy, "load_recording_directories",
                                   side_effect=lambda p: load_recording_directories(p, root=self.root)), \
                    contextlib.redirect_stdout(io.StringIO()):
                proxy = run_capture_proxy.ConfiguredMailboxProxy(manifest)
            self.run_flow(proxy, "flow.example.test")
        sys.modules.pop("run_capture_proxy", None)

    def test_unlabelled_recording_refuses_session_events(self):
        folder = make_recording(self.root / "rec")
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with contextlib.redirect_stdout(io.StringIO()):
                proxy = run_capture_proxy.RecordedMockProxy(folder)
            proxy.logfile = self.root / "proxy.jsonl"
            response = self.request(proxy, "flow.example.test", "/__mock_capture/session",
                                    "POST", {"step": 0, "action": "Entered"})
            self.assertEqual(response.status_code, 404)
        sys.modules.pop("run_capture_proxy", None)


class RecorderLabelTests(unittest.TestCase):
    def make_recorder(self):
        from automatic_capture import Recorder
        page = types.SimpleNamespace(on=lambda *a: None, url="https://x.test/")
        recorder = Recorder(page, Path(tempfile.gettempdir()), 10)
        recorder.steps = [{"index": 0}]
        recorder.current_index = 0
        return recorder

    def test_labels_only_the_saved_current_screen(self):
        import hashlib
        recorder = self.make_recorder()
        recorder.state = lambda: ("https://x.test/", "<p>a</p>")
        recorder.saved_signature = hashlib.sha256(b"https://x.test/\n<p>a</p>").hexdigest()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(recorder.label("Email"), 0)
            self.assertEqual(recorder.labels, {0: ["Email"]})
            # A second category toggles on (multiple per screen).
            recorder.label("Password")
            self.assertEqual(recorder.labels, {0: ["Email", "Password"]})
            # Toggling the same category again removes just that one.
            recorder.label("Email")
            self.assertEqual(recorder.labels, {0: ["Password"]})
            recorder.state = lambda: ("https://x.test/", "<p>changed</p>")
            self.assertIsNone(recorder.label("Card"))
            self.assertEqual(recorder.labels, {0: ["Password"]})
            recorder.state = lambda: ("https://x.test/", "<p>a</p>")
            recorder.pending = {"from": 0}
            self.assertIsNone(recorder.label("Card"))
            recorder.pending = None
            self.assertEqual(recorder.label(None), 0)  # clear all
        self.assertEqual(recorder.labels, {})


def make_cross_domain_recording(directory):
    """S3-style email page (0 focus artifact, 1 ready) -> other domain password."""
    directory.mkdir(parents=True, exist_ok=True)
    a, b = "https://docs.example.test", "https://gate.other.test"
    steps = [{"url": a + "/viewer/doc.html", "html": "step-000.html"},
             {"url": a + "/viewer/doc.html", "html": "step-001.html"},
             {"url": b + "/?abc/user%40example.test", "html": "step-002.html"},
             {"url": b + "/?abc/user%40example.test", "html": "step-003.html"}]
    edges = [{"from": 0, "to": 1, "selector": "#email", "tag": "input", "kind": "click",
              "outcome": "changed", "observed": True},
             {"from": 1, "to": 2, "selector": "body > div > button", "tag": "button",
              "kind": "click", "outcome": "changed", "observed": True, "blocked_write": True},
             {"from": 2, "to": 3, "selector": "#login", "tag": "button", "kind": "click",
              "outcome": "changed", "observed": True}]
    (directory / "bundle.json").write_text(json.dumps({
        "app": "cross", "id": "run-1", "startUrl": a + "/viewer/doc.html",
        "steps": steps, "transitions": edges}), encoding="utf-8")
    pages = ["<input type='email' id='email'><div><button>Continue</button></div>",
             "<input type='email' id='email' style=''><div><button>Continue</button></div>",
             "<input type='password'><button id='login'>Log in</button>",
             "<h1>Done</h1>"]
    for i, body in enumerate(pages):
        (directory / f"step-{i:03d}.html").write_text(
            f"<!doctype html><html><body>{body}</body></html>", encoding="utf-8")
    (directory / "trace.har").write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")
    return directory


class CleanUrlMultiHostTests(IsolatedLab):
    def capture(self):
        from capture_replay import CaptureReplay
        folder = make_cross_domain_recording(self.root / "cross")
        lab.save_labels(folder, {1: "Email", 2: "Password"})
        return CaptureReplay(folder, clean_urls=True)

    def test_every_recorded_domain_is_served_and_linked(self):
        capture = self.capture()
        self.assertEqual(capture.hosts, ["docs.example.test", "gate.other.test"])
        # The focus click on the text field is not a replayable start.
        self.assertEqual(capture.initial_step, 1)
        page = capture.pages[1].decode()
        self.assertIn("https://gate.other.test/?abc/user%40example.test", page)
        self.assertIn('data-clean-urls="1"', page)
        status, body, _ = capture.respond("GET", "/", "abc/user%40example.test",
                                          "gate.other.test")
        self.assertEqual(status, 200)
        self.assertIn(b"Log in", body)
        self.assertEqual(capture.respond("GET", "/", "", "unrelated.test")[0], 404)

    def test_clean_urls_follow_transitions_reloads_and_redirect_step_links(self):
        capture = self.capture()
        host, path = "docs.example.test", "/viewer/doc.html"
        self.assertIn(b"Continue", capture.respond("GET", path, "", host)[1])
        capture.expect(3)
        self.assertIn(b"Done", capture.respond("GET", "/", "", "gate.other.test")[1])
        # Reload shows the same state again; the expectation was used up.
        self.assertIn(b"Done", capture.respond("GET", "/", "", "gate.other.test")[1])
        status, location, _ = capture.respond("GET", "/", "_step=2", "gate.other.test")
        self.assertEqual((status, location), (302, b"https://gate.other.test/?abc/user%40example.test"))
        self.assertIn(b"Log in", capture.respond("GET", "/", "", "gate.other.test")[1])
        # An expectation is short-lived.
        capture.expect(3, now=0)
        self.assertIn(b"Log in", capture.respond("GET", "/", "", "gate.other.test")[1])

    def test_old_step_urls_still_work_without_clean_urls(self):
        from capture_replay import CaptureReplay
        folder = make_cross_domain_recording(self.root / "cross")
        capture = CaptureReplay(folder)
        status, body, _ = capture.respond("GET", "/viewer/doc.html", "_step=0")
        self.assertEqual(status, 200)

    def test_session_continues_across_domains_through_the_proxy(self):
        folder = make_cross_domain_recording(self.root / "cross")
        lab.save_labels(folder, {1: "Email", 2: "Password"})
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with contextlib.redirect_stdout(io.StringIO()):
                proxy = run_capture_proxy.RecordedMockProxy(folder)
            proxy.logfile = self.root / "proxy.jsonl"
            post = lambda host, data: ProxyEndpointTests.request(
                self, proxy, host, "/__mock_capture/session", "POST", data)
            token = json.loads(post("docs.example.test",
                                    {"step": 0, "action": "Entered", "state": 1}).content)["token"]
            for data in ({"step": 0, "action": "Filled", "token": token},
                         {"step": 0, "action": "Submitted", "token": token},
                         {"action": "Handoff", "token": token, "to": 2}):
                self.assertEqual(post("docs.example.test", data).status_code, 200, data)
            # The next screen is on the other domain and has no token yet.
            entered = post("gate.other.test", {"step": 1, "action": "Entered", "state": 2})
            self.assertEqual(json.loads(entered.content)["token"], token)
            self.assertEqual(post("docs.example.test", {"action": "Handoff", "token": "forged",
                                                        "to": 2}).status_code, 400)
            runs = lab.history()
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["states"], ["Submitted", "Entered"])
            # A recorded transition makes the proxy show the destination state.
            click = ProxyEndpointTests.request(
                self, proxy, "docs.example.test", "/__mock_capture/event", "POST",
                {"kind": "button_click", "step": 1, "to": 2, "selector": "body > div > button",
                 "filled_types": ["email"]})
            self.assertEqual(json.loads(click.content)["to"], 2)
            page = ProxyEndpointTests.request(self, proxy, "gate.other.test",
                                              "/?abc/user%40example.test", origin=False)
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"Log in", page.content)
            redirect = ProxyEndpointTests.request(self, proxy, "docs.example.test",
                                                  "/viewer/doc.html?_step=1", origin=False)
            self.assertEqual(redirect.status_code, 302)
            self.assertEqual(redirect.headers["Location"],
                             "https://docs.example.test/viewer/doc.html")
        sys.modules.pop("run_capture_proxy", None)


class ResultsViewTests(IsolatedLab):
    def test_results_view_is_served_and_reserved(self):
        status, body, mime = lab.dispatch("/results", "GET", mount="/session-lab")
        self.assertEqual((status, mime), (200, "text/html"))
        self.assertIn(b'id="results"', body)
        self.assertIn(b'href="/session-lab/results"', body)
        self.assertIn(b'href="/session-lab/lab.js"', body.replace(b"src=", b"href="))
        self.assertIn("/results", lab.RESERVED)


def make_spa_recording(directory, host="idp.example.test"):
    """Okta-style SPA: each screen is focus-click + settle, and the submit
    <input type=submit> is reached by a deep selector; a verified click lands
    on a loading frame that settles into the screen holding the next button."""
    directory.mkdir(parents=True, exist_ok=True)
    base = "https://" + host
    url = base + "/"
    steps = [{"url": url, "html": f"step-{i:03d}.html"} for i in range(7)]
    submit = "body > div:nth-of-type(2) > main > form > div:nth-of-type(2) > input"
    trans = [
        {"from": 0, "to": 1, "kind": "click", "selector": "#input-identifier",
         "tag": "input", "outcome": "changed", "observed": True},
        {"from": 1, "to": 2, "kind": "dom_settle", "selector": "", "outcome": "changed",
         "observed": False, "temporal_observation": True},
        {"from": 2, "to": 3, "kind": "click", "selector": submit, "tag": "input",
         "outcome": "changed", "observed": True, "blocked_write": True},
        {"from": 3, "to": 4, "kind": "dom_settle", "selector": "", "outcome": "changed",
         "observed": False, "temporal_observation": True},
        {"from": 4, "to": 5, "kind": "click", "selector": submit, "tag": "input",
         "outcome": "changed", "observed": True, "blocked_write": True},
        {"from": 5, "to": 6, "kind": "dom_settle", "selector": "", "outcome": "changed",
         "observed": False, "temporal_observation": True},
        {"from": 0, "to": 0, "kind": "click", "selector": "body",
         "outcome": "no-change", "observed": True},
    ]
    (directory / "bundle.json").write_text(json.dumps({
        "app": "idp", "id": "spa-1", "startUrl": url, "steps": steps, "transitions": trans}),
        encoding="utf-8")
    def screen(field):
        # Field in div:nth-of-type(1), submit alone in div:nth-of-type(2),
        # so "form > div:nth-of-type(2) > input" is the submit button.
        return ("<!doctype html><html><body><div></div><div><main><form>"
                "<div>" + field + "</div>"
                "<div><input class='button' type='submit'></div>"
                "</form></main></div></body></html>")
    pages = {0: "<input id='input-identifier' type='text'>",
             1: "<input id='input-identifier' type='text'>",
             2: "<input id='input-identifier' type='text'>",
             3: "<input id='input-password' type='password'>",
             4: "<input id='input-password' type='password'>",
             5: "<input id='input-code' type='text'>",
             6: "<input id='input-code' type='text'>"}
    for i, field in pages.items():
        (directory / f"step-{i:03d}.html").write_text(screen(field), encoding="utf-8")
    (directory / "trace.har").write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")
    return directory


class SpaSettleReplayTests(IsolatedLab):
    def capture(self):
        from capture_replay import CaptureReplay
        folder = make_spa_recording(self.root / "idp")
        lab.save_labels(folder, {1: "Personal Information", 4: "Password", 6: "OTP"})
        return CaptureReplay(folder, clean_urls=True)

    def test_starts_on_the_actionable_settled_screen_not_a_loading_frame(self):
        capture = self.capture()
        # State 0's only clicks are a text-field focus and a body no-change,
        # so the entry is the settled, actionable username screen (state 2).
        self.assertEqual(capture.initial_step, 2)
        self.assertEqual(capture._settle_next, {1: 2, 3: 4, 5: 6})

    def test_submit_button_selector_is_not_treated_as_a_focus_click(self):
        capture = self.capture()
        submit = "body > div:nth-of-type(2) > main > form > div:nth-of-type(2) > input"
        self.assertFalse(capture._focus_click(
            {"kind": "click", "selector": submit, "tag": "input"}, 2))
        self.assertTrue(capture._focus_click(
            {"kind": "click", "selector": "#input-identifier", "tag": "input"}, 0))

    def test_labels_and_flow_follow_the_shown_settled_frames(self):
        capture = self.capture()
        self.assertEqual(capture.session_state_steps, {2: 0, 4: 1, 6: 2})
        _, pages = capture.session_flow
        self.assertEqual([p["category"] for p in pages],
                         ["Personal Information", "Password", "OTP"])

    def test_click_edge_carries_the_settled_destination(self):
        import html as html_mod
        capture = self.capture()
        page = html_mod.unescape(capture.pages[2].decode())
        self.assertIn('"to": 3', page)          # raw destination for validation
        self.assertIn('"settled_to": 4', page)  # the loaded screen to show

    def test_full_spa_session_tracks_every_step_through_the_proxy(self):
        folder = make_spa_recording(self.root / "idp")
        lab.save_labels(folder, {1: "Personal Information", 4: "Password", 6: "OTP"})
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with contextlib.redirect_stdout(io.StringIO()):
                proxy = run_capture_proxy.RecordedMockProxy(folder)
            proxy.logfile = self.root / "proxy.jsonl"
            host = "idp.example.test"
            ev = lambda d: ProxyEndpointTests.request(
                self, proxy, host, "/__mock_capture/session", "POST", d)
            submit = "body > div:nth-of-type(2) > main > form > div:nth-of-type(2) > input"
            click = lambda frm, to: ProxyEndpointTests.request(
                self, proxy, host, "/__mock_capture/event", "POST",
                {"kind": "button_click", "step": frm, "to": to, "selector": submit,
                 "filled_types": []})
            # Username screen (state 2 -> raw 3; shown frame 4).
            token = json.loads(ev({"step": 0, "action": "Entered", "state": 2}).content)["token"]
            ev({"step": 0, "action": "Filled", "token": token})
            ev({"step": 0, "action": "Submitted", "token": token})
            self.assertEqual(json.loads(click(2, 3).content)["to"], 3)
            ev({"action": "Handoff", "token": token, "to": 4})
            # Password screen lands on settled frame 4.
            self.assertEqual(json.loads(ev({"step": 1, "action": "Entered", "state": 4}).content)["token"], token)
            ev({"step": 1, "action": "Submitted", "token": token})
            ev({"action": "Handoff", "token": token, "to": 6})
            ev({"step": 2, "action": "Entered", "state": 6, "token": token})
            runs = lab.history()
            self.assertEqual(runs[0]["states"], ["Submitted", "Submitted", "Entered"])
            # The proxy shows the settled password frame after the first click.
            capture = proxy.capture
            capture.expect(capture.settled(3))
            self.assertIn(b"input-password", capture.respond("GET", "/", "", host)[1])
        sys.modules.pop("run_capture_proxy", None)


class AllRecordingsTests(IsolatedLab):
    def setUp(self):
        super().setUp()
        for name in ("SERVED", "SKIPPED"):
            patch = mock.patch.dict(getattr(lab, name), clear=True)
            patch.start()
            self.addCleanup(patch.stop)
        rec = self.root / "recordings"
        self.cross = make_cross_domain_recording(rec / "docs-example-test" / "run-b")
        lab.save_labels(self.cross, {1: "Email", 2: "Password"})
        self.http = make_recording(rec / "flow-example-test" / "run-a", scheme="http")
        self.old = make_recording(rec / "shop-example-test" / "run-1", host="shop.example.test")
        self.new = make_recording(rec / "shop-example-test" / "run-2", host="shop.example.test")
        import os
        os.utime(self.old / "bundle.json", (1, 1))

    def test_latest_run_per_site(self):
        from mailbox_recordings import latest_recording_directories
        found = latest_recording_directories(self.root)
        self.assertEqual([p.parent.name for p in found],
                         ["docs-example-test", "flow-example-test", "shop-example-test"])
        self.assertEqual(found[-1].name, "run-2")

    def test_overview_lists_every_run_with_status(self):
        lab.register_served(self.cross, "https://docs.example.test/viewer/doc.html",
                            ["docs.example.test", "gate.other.test"])
        lab.register_skipped(self.http, "HTTP recording")
        items = lab.recordings_overview(self.root / "recordings")
        by_run = {(i["site"], i["run"]): i for i in items}
        self.assertEqual(len(items), 4)
        cross = by_run[("docs-example-test", "run-b")]
        self.assertTrue(cross["served"])
        self.assertEqual(cross["flow"], ["Email", "Password"])
        self.assertEqual(cross["hosts"], ["docs.example.test", "gate.other.test"])
        self.assertEqual(by_run[("flow-example-test", "run-a")]["note"], "HTTP recording")
        self.assertTrue(by_run[("shop-example-test", "run-2")]["latest"])
        self.assertFalse(by_run[("shop-example-test", "run-1")]["latest"])
        self.assertFalse(by_run[("shop-example-test", "run-1")]["served"])

    def test_all_recordings_proxy_loads_http_and_https(self):
        from mailbox_recordings import latest_recording_directories
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with contextlib.redirect_stdout(io.StringIO()):
                proxy = run_capture_proxy.ConfiguredMailboxProxy(
                    folders=latest_recording_directories(self.root), lenient=True)
            # An http:// recording (a phishing page served over plain HTTP) now
            # loads in the unified proxy alongside the https ones.
            self.assertEqual(set(proxy.captures),
                             {"docs.example.test", "gate.other.test",
                              "shop.example.test", "flow.example.test"})
            self.assertNotIn(str(self.http.resolve()), lab.SKIPPED)
            self.assertIn(str(self.new.resolve()), lab.SERVED)
            # A non-lenient load of the http recording no longer raises.
            with contextlib.redirect_stdout(io.StringIO()):
                run_capture_proxy.ConfiguredMailboxProxy(folders=[self.http])
        sys.modules.pop("run_capture_proxy", None)


class ClearSessionsTests(IsolatedLab):
    def seed(self):
        lab.initialize()
        sites = {"a": [{"category": "Email"}], "b": [{"category": "Email"}]}
        t1 = lab.track({"site": "a", "step": 0, "action": "Entered"}, sites)["token"]
        t2 = lab.track({"site": "a", "step": 0, "action": "Entered"}, sites)["token"]
        t3 = lab.track({"site": "b", "step": 0, "action": "Entered"}, sites)["token"]
        return t1, t2, t3

    def test_history_exposes_the_token(self):
        self.seed()
        self.assertTrue(all(run.get("token") for run in lab.history()))

    def test_clear_one_token(self):
        t1, t2, t3 = self.seed()
        self.assertEqual(lab.clear_sessions({"token": t1})["removed"], 1)
        self.assertEqual({r["token"] for r in lab.history()}, {t2, t3})

    def test_clear_one_site(self):
        self.seed()
        self.assertEqual(lab.clear_sessions({"site": "a"})["removed"], 2)
        self.assertEqual([r["site"] for r in lab.history()], ["b"])

    def test_clear_all(self):
        self.seed()
        self.assertEqual(lab.clear_sessions({})["removed"], 3)
        self.assertEqual(lab.history(), [])

    def test_clear_rejects_unknown_fields(self):
        with self.assertRaises(ValueError):
            lab.clear_sessions({"everything": True})

    def test_clear_route_requires_json_body(self):
        status, _, _ = lab.dispatch("/api/clear", "POST", b"", mount="/session-lab")
        self.assertEqual(status, 400)
        status, body, _ = lab.dispatch("/api/clear", "POST", b"{}", mount="/session-lab")
        self.assertEqual(status, 200)


class DeleteRecordingTests(IsolatedLab):
    def setUp(self):
        super().setUp()
        self.rec = self.root / "recordings"
        make_cross_domain_recording(self.rec / "siteA" / "run1")
        make_cross_domain_recording(self.rec / "siteA" / "run2")
        make_cross_domain_recording(self.rec / "siteB")  # bundle.json at site root
        (self.root / "secret.txt").write_text("keep", encoding="utf-8")
        (self.root / "outside").mkdir()
        (self.root / "outside" / "x.txt").write_text("keep", encoding="utf-8")

    def test_rejects_paths_outside_recordings(self):
        for bad in ["../secret.txt", "../outside", "..", "siteA/../../secret.txt",
                    "siteA/run1/../../../outside", "", "   ", "./", "C:/Windows",
                    "siteA\\..\\..\\outside"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                lab.delete_recording(bad, root=self.rec)
        self.assertTrue((self.root / "secret.txt").exists())
        self.assertTrue((self.root / "outside").exists())

    def test_deletes_a_run_and_cleans_the_empty_site(self):
        self.assertEqual(lab.delete_recording("siteA/run2", root=self.rec)["path"], "siteA/run2")
        self.assertFalse((self.rec / "siteA" / "run2").exists())
        self.assertTrue((self.rec / "siteA" / "run1").exists())
        lab.delete_recording("siteA/run1", root=self.rec)
        self.assertFalse((self.rec / "siteA").exists())  # emptied site removed

    def test_delete_drops_the_in_memory_session_flow(self):
        key = "siteA/run1"
        lab.register_recorded(key, [{"category": "Email", "states": [0]}])
        self.assertIn(key, lab.RECORDED)
        lab.delete_recording("siteA/run1", root=self.rec)
        self.assertNotIn(key, lab.RECORDED)

    def test_deletes_a_site_folder_and_refuses_missing(self):
        self.assertTrue(lab.delete_recording("siteB", root=self.rec)["deleted"])
        self.assertFalse((self.rec / "siteB").exists())
        with self.assertRaises(ValueError):
            lab.delete_recording("siteB", root=self.rec)

    def test_overview_items_carry_a_delete_path(self):
        items = {i["path"] for i in lab.recordings_overview(self.rec)}
        self.assertEqual(items, {"siteA/run1", "siteA/run2", "siteB"})

    def test_delete_route_validates_body(self):
        patch = mock.patch.object(lab, "RECORDINGS_DIR", self.rec)
        patch.start(); self.addCleanup(patch.stop)
        d = lab.dispatch("/api/recordings/delete", "POST",
                         json.dumps({"path": "nope/none"}).encode(), mount="/session-lab")
        self.assertEqual(d[0], 400)  # ValueError -> 400 (folder not found)
        d = lab.dispatch("/api/recordings/delete", "POST",
                         json.dumps({"evil": 1}).encode(), mount="/session-lab")
        self.assertEqual(d[0], 400)


class FinishAfterCloseTests(unittest.TestCase):
    def test_finish_tolerates_a_closed_page(self):
        from automatic_capture import Recorder
        from playwright.sync_api import Error as PlaywrightError
        import types as _types

        class ClosedPage:
            def on(self, *a):
                pass
            @property
            def url(self):
                raise PlaywrightError("Target page, context or browser has been closed")
            def evaluate(self, *a, **k):
                raise PlaywrightError("Target page, context or browser has been closed")
        recorder = Recorder(ClosedPage(), Path(tempfile.gettempdir()), 10)
        recorder.steps = [{"index": 0, "url": "https://x.test/"}]
        recorder.current_index = 0
        recorder.saved_signature = "sig"
        # Must not raise even though every page call fails.
        steps, transitions = recorder.finish()
        self.assertEqual(steps, [{"index": 0, "url": "https://x.test/"}])


class UsableScreenFilterTests(unittest.TestCase):
    def test_only_http_screens_count_as_usable(self):
        from urllib.parse import urlsplit
        steps = [{"url": "chrome-error://chromewebdata/"}, {"url": "about:blank"},
                 {"url": ""}, {"url": "https://real.test/login"}]
        usable = [s for s in steps if urlsplit(s.get("url") or "").scheme in {"http", "https"}]
        self.assertEqual(usable, [{"url": "https://real.test/login"}])
        error_only = steps[:3]
        self.assertFalse([s for s in error_only
                          if urlsplit(s.get("url") or "").scheme in {"http", "https"}])


class UrlNormalizationTests(unittest.TestCase):
    def test_dot_segments_and_spaces_match_captured_assets(self):
        from capture_replay import normalize_asset_url
        self.assertEqual(
            normalize_asset_url("https://cdn.test/app/js/../css/x.css"),
            "https://cdn.test/app/css/x.css")
        self.assertEqual(
            normalize_asset_url("https://cdn.test/fonts/Square Market/font.css"),
            "https://cdn.test/fonts/Square%20Market/font.css")
        # Already-encoded spaces are not double-encoded.
        self.assertEqual(
            normalize_asset_url("https://cdn.test/a%20b/x.css"),
            "https://cdn.test/a%20b/x.css")

    def test_stylesheet_with_dot_segments_is_rewritten_to_the_asset(self):
        import json as _json, tempfile as _tf
        from pathlib import Path as _P
        from capture_replay import CaptureReplay
        with _tf.TemporaryDirectory() as tmp:
            folder = _P(tmp) / "rec"; folder.mkdir()
            url = "https://s.test/"
            (folder / "bundle.json").write_text(_json.dumps({
                "startUrl": url, "steps": [{"url": url, "html": "step-000.html"}]}),
                encoding="utf-8")
            # HTML references the un-normalized path; the HAR has the resolved one.
            (folder / "step-000.html").write_text(
                '<html><head><link rel="stylesheet" '
                'href="https://cdn.test/a/js/../css/x.css"></head><body>hi</body></html>',
                encoding="utf-8")
            (folder / "trace.har").write_text(_json.dumps({"log": {"entries": [{
                "request": {"method": "GET", "url": "https://cdn.test/a/css/x.css"},
                "response": {"content": {"mimeType": "text/css", "text": "body{color:red}"}}}]}}),
                encoding="utf-8")
            capture = CaptureReplay(folder)
            _, page, _ = capture.respond("GET", "/"), None, None
            body = capture.respond("GET", "/")[1].decode()
            self.assertIn("/__mock_capture/assets/", body)   # link rewritten
            self.assertNotIn('href=""', body)                 # not an empty href


class RecorderStealthTests(unittest.TestCase):
    def test_stealth_masks_the_automation_fingerprint(self):
        import automatic_capture as ac
        # The masking script neutralises the signals cloaking kits check.
        self.assertIn("navigator, 'webdriver'", ac.STEALTH_SCRIPT)
        self.assertIn("chrome", ac.STEALTH_SCRIPT)

    def test_no_stealth_flag_exists(self):
        import automatic_capture as ac, inspect
        src = inspect.getsource(ac.main)
        self.assertIn("--no-stealth", src)
        self.assertIn("AutomationControlled", inspect.getsource(ac))


class DragGateFallbackTests(unittest.TestCase):
    def test_single_unresolvable_nav_edge_becomes_a_gate(self):
        import json as _json, tempfile as _tf
        from pathlib import Path as _P
        from capture_replay import CaptureReplay, SIM_JS
        with _tf.TemporaryDirectory() as tmp:
            folder = _P(tmp) / "rec"; folder.mkdir()
            a = "https://gate.test/x.html"
            b = "https://next.test/"
            (folder / "bundle.json").write_text(_json.dumps({
                "startUrl": a,
                "steps": [{"url": a, "html": "step-000.html"}, {"url": b, "html": "step-001.html"}],
                "transitions": [{"from": 0, "to": 1,
                                 "selector": "body > div:nth-of-type(9) > div > span",
                                 "kind": "click", "outcome": "changed", "observed": True}]}),
                encoding="utf-8")
            # The recorded selector does not resolve in this snapshot (a drag
            # challenge whose DOM changed), so the page becomes a single gate.
            (folder / "step-000.html").write_text(
                "<html><body><div class='slider'><div id='thumb'>drag</div></div></body></html>",
                encoding="utf-8")
            (folder / "step-001.html").write_text("<html><body>next</body></html>", encoding="utf-8")
            (folder / "trace.har").write_text(_json.dumps({"log": {"entries": []}}), encoding="utf-8")
            capture = CaptureReplay(folder, clean_urls=True)
            # The simulator computes a gate from a single nav edge; the shim is present.
            self.assertIn("gateEdge", SIM_JS)
            self.assertIn("pointerup", SIM_JS)
            page = capture.pages[0].decode()
            import html as _h
            self.assertIn('"to": 1', _h.unescape(page))  # the single nav edge is carried


class GateControlAndSubmitTests(unittest.TestCase):
    def test_gate_requires_a_control_not_bare_background(self):
        from capture_replay import SIM_JS
        # The gate only advances on a plausible control, never empty page.
        self.assertIn("gatePress", SIM_JS)
        self.assertIn("gatePress(target)", SIM_JS)
        # Custom drag handles (pointer/grab cursor, slider/thumb hints) count.
        self.assertIn("grab", SIM_JS)
        self.assertIn("slider", SIM_JS)

    def test_submit_press_marks_submitted_without_navigation(self):
        from capture_replay import SESSION_JS
        # A submit press sends "Submitted" independently of any transition, so a
        # terminal page whose POST is blocked still turns the step green.
        self.assertIn("isSubmitPress", SESSION_JS)
        self.assertIn('send("Submitted")', SESSION_JS)
        self.assertIn('addEventListener("submit"', SESSION_JS)

    def test_login_labels_count_as_submit_text(self):
        from capture_replay import SESSION_JS
        import re
        # A terminal login page's form-less "Log In" / "Sign in" button carries
        # no submit type and sits in no form, so only its label can mark the
        # step Submitted. SUBMIT_TEXT must recognise the common login verbs.
        m = re.search(r"const SUBMIT_TEXT = /([^/]+)/i;", SESSION_JS)
        self.assertIsNotNone(m)
        pattern = re.compile(m.group(1), re.I)
        for label in ("Log In", "Sign in", "login", "로그인"):
            self.assertRegex(label, pattern)


class SnapshotMaterializesInjectedCssTests(unittest.TestCase):
    def test_snapshot_reads_cssom_rules_into_style_text(self):
        from automatic_capture import SNAPSHOT_JS
        # styled-components / emotion inject their CSS with insertRule and leave
        # the <style> element empty, so a plain outerHTML snapshot loses every
        # rule and the saved page replays unstyled. The snapshot must read each
        # live sheet's cssRules and bake them into the matching <style>.
        self.assertIn("cssRules", SNAPSHOT_JS)
        self.assertIn("rule.cssText", SNAPSHOT_JS)
        self.assertIn('querySelectorAll("style")', SNAPSHOT_JS)
        # Cross-origin sheets throw on cssRules access and must be skipped, and
        # a <style> is only filled when the live rules exceed its current text.
        self.assertIn("catch", SNAPSHOT_JS)
        self.assertIn("node.textContent.length", SNAPSHOT_JS)


class AnchorNavMultiStatePageTests(unittest.TestCase):
    def test_every_anchor_to_a_multiframe_page_navigates(self):
        from capture_replay import CaptureReplay
        import html as _html, re
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            base = "https://w.test/form/"
            pick = base + "device.html"
            verify = base + "verify.html"
            # verify.html is captured as two same-URL frames (entry + dom-change),
            # so an anchor to it is ambiguous by path. Every device-option link
            # must still navigate there, not only the one that was clicked.
            steps = [{"url": pick, "html": "s0.html"},
                     {"url": verify, "html": "s1.html"},
                     {"url": verify, "html": "s2.html"}]
            (f / "bundle.json").write_text(json.dumps(
                {"startUrl": pick, "steps": steps,
                 "transitions": [{"from": 0, "to": 1, "selector": "#c3", "kind": "click",
                                  "outcome": "changed", "observed": True},
                                 {"from": 1, "to": 2, "selector": "", "kind": "dom_settle",
                                  "outcome": "changed"}]}), encoding="utf-8")
            (f / "s0.html").write_text(
                "<html><body>"
                "<a id='c1' href='./verify.html'>opt1</a>"
                "<a id='c2' href='./verify.html'>opt2</a>"
                "<a id='c3' href='./verify.html'>opt3</a>"
                "<a id='back' href='device.html'>back</a>"
                "</body></html>", encoding="utf-8")
            (f / "s1.html").write_text("<html><body>verify</body></html>", encoding="utf-8")
            (f / "s2.html").write_text("<html><body>security info</body></html>", encoding="utf-8")
            (f / "trace.har").write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")
            cap = CaptureReplay(f, clean_urls=True)
            page = cap.pages[0].decode()
            edges = json.loads(_html.unescape(
                re.search(r'data-transitions="([^"]*)"', page).group(1)))
            verify_edges = [e for e in edges if e["to_path"] == "/form/verify.html"]
            # All three option links resolve to verify.html's entry frame (1).
            self.assertGreaterEqual(len(verify_edges), 3)
            self.assertTrue(all(e["to"] == 1 for e in verify_edges))


class DeadEndForwardSettleTests(unittest.TestCase):
    def test_same_url_dead_end_forwards_to_actionable_duplicate(self):
        import json as _json, tempfile as _tf
        from pathlib import Path as _P
        from capture_replay import CaptureReplay
        with _tf.TemporaryDirectory() as tmp:
            f = _P(tmp) / "r"; f.mkdir()
            a = "https://gate.test/x.html"; d = "https://redir.test/"; z = "https://shop.test/checkout"
            steps = [{"url": a, "html": "s0.html"}, {"url": d, "html": "s1.html"},
                     {"url": d, "html": "s2.html"}, {"url": z, "html": "s3.html"}]
            # A redirector captured as two same-URL frames: only the second
            # (step 2) carries the outbound click. Step 1 is a dead end.
            trans = [{"from": 0, "to": 1, "selector": "body>div", "kind": "click",
                      "outcome": "changed", "observed": True},
                     {"from": 2, "to": 3, "selector": "body>a", "kind": "click",
                      "outcome": "changed", "observed": True}]
            (f / "bundle.json").write_text(_json.dumps(
                {"startUrl": a, "steps": steps, "transitions": trans}), encoding="utf-8")
            for i in range(4):
                (f / f"s{i}.html").write_text(
                    "<html><body><div>x</div><a href='#'>go</a></body></html>", encoding="utf-8")
            (f / "trace.har").write_text(_json.dumps({"log": {"entries": []}}), encoding="utf-8")
            cap = CaptureReplay(f, clean_urls=True)
            # Landing on the dead-end frame resolves forward to the actionable one.
            self.assertEqual(cap.settled(1), 2)
            # A frame that already has an outbound action is left untouched.
            self.assertEqual(cap.settled(2), 2)


class WaitPageAutoRedirectTests(IsolatedLab):
    def test_observed_browser_navigation_is_authorized_as_auto_navigation(self):
        import json as _json
        from pathlib import Path as _P
        from capture_replay import CaptureReplay
        folder = self.root / "rec"; folder.mkdir()
        base = "https://s.test"
        steps = [{"url": base + "/wait", "html": "step-000.html"},
                 {"url": base + "/card", "html": "step-001.html"}]
        (folder / "bundle.json").write_text(_json.dumps({
            "startUrl": base + "/wait", "steps": steps,
            "transitions": [{"from": 0, "to": 1, "selector": "", "kind": "browser_navigation",
                             "outcome": "changed", "observed": True}]}), encoding="utf-8")
        (folder / "step-000.html").write_text("<html><body>Please wait...</body></html>", encoding="utf-8")
        (folder / "step-001.html").write_text("<html><body><input id=cnum></body></html>", encoding="utf-8")
        (folder / "trace.har").write_text(_json.dumps({"log": {"entries": []}}), encoding="utf-8")
        capture = CaptureReplay(folder, clean_urls=True)
        # The wait page carries the auto-redirect edge for the simulator.
        wait_page = capture.pages[0].decode()
        self.assertIn('"kind": "browser_navigation"', __import__("html").unescape(wait_page))
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with contextlib.redirect_stdout(io.StringIO()):
                proxy = run_capture_proxy.RecordedMockProxy(folder)
            proxy.logfile = self.root / "proxy.jsonl"
            request = types.SimpleNamespace(
                scheme="https", host="s.test", port=443, method="POST",
                path="/__mock_capture/event",
                headers={"Origin": "https://s.test", "Content-Type": "application/json"},
                raw_content=_json.dumps({"kind": "auto_navigation", "step": 0, "to": 1,
                                        "selector": "", "filled_types": []}).encode(),
                pretty_url="/__mock_capture/event", get_text=lambda strict=False: "")
            flow = types.SimpleNamespace(request=request, response=None)
            proxy.handle(flow)
            self.assertEqual(json.loads(flow.response.content)["to"], 1)  # redirect authorized
        sys.modules.pop("run_capture_proxy", None)


class SanitizerBaseAndSvgTests(unittest.TestCase):
    def test_base_tag_does_not_strip_the_rest_of_the_page(self):
        from capture_replay import SnapshotSanitizer
        html_in = ('<!doctype html><html><head><base href="/x/">'
                   '<link rel="stylesheet" href="/x/a.css">'
                   '</head><body><h1>Hello</h1>'
                   '<img src="/x/logo.svg"><form><input id="e"></form></body></html>')
        urls = {"https://s.test/x/a.css": "/__mock_capture/assets/css1",
                "https://s.test/x/logo.svg": "/__mock_capture/assets/svg1"}
        parser = SnapshotSanitizer("https://s.test/x/", urls)
        parser.feed(html_in)
        parser.close()
        out = "".join(parser.result)
        self.assertNotIn("<base", out)          # base removed
        self.assertIn("Hello", out)             # body survives
        self.assertIn("/__mock_capture/assets/css1", out)  # stylesheet rewritten
        self.assertIn("/__mock_capture/assets/svg1", out)  # img rewritten
        self.assertIn('id="e"', out)            # form survives

    def test_svg_images_are_served_but_active_types_are_not(self):
        import json as _json, base64 as _b64, tempfile as _tf
        from pathlib import Path as _P
        from capture_replay import CaptureReplay
        with _tf.TemporaryDirectory() as tmp:
            folder = _P(tmp) / "rec"
            folder.mkdir()
            url = "https://s.test/"
            (folder / "bundle.json").write_text(_json.dumps({
                "startUrl": url, "steps": [{"url": url, "html": "step-000.html"}]}),
                encoding="utf-8")
            (folder / "step-000.html").write_text(
                "<html><body><img src='/logo.svg'></body></html>", encoding="utf-8")
            def entry(path, mime, text):
                return {"request": {"method": "GET", "url": "https://s.test" + path},
                        "response": {"content": {"mimeType": mime, "text": text}}}
            (folder / "trace.har").write_text(_json.dumps({"log": {"entries": [
                entry("/logo.svg", "image/svg+xml", "<svg xmlns='http://www.w3.org/2000/svg'></svg>"),
                entry("/data.xml", "application/xml", "<root/>"),
            ]}}), encoding="utf-8")
            capture = CaptureReplay(folder)
            svg = [t for u, t in capture.urls.items() if "logo.svg" in u]
            self.assertEqual(len(svg), 1)  # svg served
            self.assertFalse([u for u in capture.urls if "data.xml" in u])  # xml not served
            status, body, mime = capture.respond("GET", svg[0])
            self.assertEqual((status, mime), (200, "image/svg+xml"))


class DiscardFailedRecordingTests(unittest.TestCase):
    def test_discard_removes_folder_and_empty_site_but_nothing_outside(self):
        import automatic_capture
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(automatic_capture, "ROOT", root):
                rec = root / "recordings"
                (rec / "siteX" / "run1").mkdir(parents=True)
                (rec / "siteX" / "run1" / "capture_failure.json").write_text("x")
                (rec / "siteX" / "run2").mkdir(parents=True)
                (rec / "siteX" / "run2" / "bundle.json").write_text("{}")
                (root / "keep.txt").write_text("keep")
                outside = root / "outside"; outside.mkdir()
                # Removes the failed run but keeps the sibling run and the site.
                automatic_capture.discard_recording(rec / "siteX" / "run1")
                self.assertFalse((rec / "siteX" / "run1").exists())
                self.assertTrue((rec / "siteX" / "run2").exists())
                # Removing the last run cleans up the now-empty site folder.
                automatic_capture.discard_recording(rec / "siteX" / "run2")
                self.assertFalse((rec / "siteX").exists())
                # Never touches anything outside recordings/.
                automatic_capture.discard_recording(outside)
                self.assertTrue(outside.exists())
                self.assertTrue((root / "keep.txt").exists())


class DefaultAppIdTests(unittest.TestCase):
    def test_app_id_defaults_to_the_host_name(self):
        from automatic_capture import app_id_from_url
        self.assertEqual(app_id_from_url("https://www.Example-Login.com:8443/x"),
                         "example-login-com")
        self.assertEqual(app_id_from_url("https://legoohiring.vercel.app/"),
                         "legoohiring-vercel-app")
        self.assertEqual(app_id_from_url("https://\ub300\uc0c1.com/"),
                         "xn--vk1bw4x-com")
        for url in ("https://a.b/", "https://" + "x" * 80 + ".com/"):
            self.assertRegex(app_id_from_url(url), r"^[a-zA-Z0-9_-]{1,64}$")


if __name__ == "__main__":
    unittest.main()


class PositionalGateDriftTests(unittest.TestCase):
    """A same-URL screen whose single forward click selector drifted onto a
    non-interactive wrapper after sanitising (e.g. a Weebly submit recorded as a
    click that now resolves to a reCAPTCHA box). The real control sits elsewhere
    and the page also links back to an earlier frame."""

    def _recording(self, folder):
        from session_lab import lab
        base = "https://wb.test/"
        steps = [{"index": i, "url": base, "html": f"step-{i:03d}.html",
                  "screenshot": f"step-{i:03d}.png"} for i in range(3)]
        (folder / "bundle.json").write_text(json.dumps({
            "version": 2, "startUrl": base, "steps": steps,
            "transitions": [
                {"from": 0, "to": 1, "selector": "#em", "kind": "click",
                 "outcome": "changed", "observed": True},
                # Forward submit: the recorded positional selector resolves to a
                # reCAPTCHA wrapper, not the visible ODESLAT control.
                {"from": 1, "to": 2, "selector": ".recaptcha", "kind": "click",
                 "outcome": "changed", "observed": True},
            ]}), encoding="utf-8")
        bodies = [
            "<form><input type='email' id='em'></form>",
            # state 1: non-control forward target + the real (href-less) control
            # + a link back to the entry frame.
            "<form><input type='email' id='em'><input type='password' id='pw'>"
            "<div class='recaptcha' id='g-recaptcha-1'><div></div></div>"
            "<a class='wsite-button'>ODESLAT</a>"
            "<input type='submit' aria-label='ODESLAT'></form>"
            "<a href='/'>home</a>",
            "<h1>Thank you</h1>",
        ]
        for i, b in enumerate(bodies):
            (folder / f"step-{i:03d}.html").write_text(
                f"<!doctype html><html><body>{b}</body></html>", encoding="utf-8")
        (folder / "trace.har").write_text(json.dumps({"log": {"entries": []}}),
                                          encoding="utf-8")
        lab.save_labels(folder, {1: ["Email", "Password"]})
        return folder

    def test_advance_selectors_are_forward_only(self):
        from capture_replay import CaptureReplay
        import html as _h, re
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            self._recording(f)
            cap = CaptureReplay(f, clean_urls=True)
            page = _h.unescape(cap.pages[1].decode())
            m = re.search(r'data-advance-selectors="([^"]*)"', cap.pages[1].decode())
            self.assertIsNotNone(m)
            selectors = json.loads(_h.unescape(m.group(1)))
            # Only the forward submit selector; the back-link anchor is excluded.
            self.assertIn(".recaptcha", selectors)
            self.assertTrue(all("recaptcha" in s for s in selectors), selectors)

    def test_gate_activates_on_non_control_selector(self):
        from capture_replay import SIM_JS
        # The forward gate now fires when the single forward selector resolves to
        # a non-interactive element, not only when it fails to resolve.
        self.assertIn("isControl", SIM_JS)
        self.assertIn("e.to > step", SIM_JS)

    def test_session_has_gate_submit(self):
        from capture_replay import SESSION_JS
        # A control press on such a gated screen marks the step Submitted even
        # though the recorded selector never matches the clicked control.
        self.assertIn("isGateSubmit", SESSION_JS)

    def test_gate_targets_nearest_forward_state(self):
        from capture_replay import SIM_JS
        # A same-URL screen inherits its sibling frames' later transitions (to a
        # further state). The gate must target the nearest next state, not treat
        # the inherited further edge as a competing way forward.
        self.assertIn("nearestEdges", SIM_JS)

def make_shared_terminal_recording(directory, primary, run):
    """A phishing form on its own host that ends on a shared real host."""
    directory.mkdir(parents=True, exist_ok=True)
    a, b = f"https://{primary}", "https://www.shared-landing.test"
    steps = [{"url": a + "/", "html": "step-000.html"},
             {"url": a + "/", "html": "step-001.html"},
             {"url": b + "/", "html": "step-002.html"}]
    edges = [{"from": 0, "to": 1, "selector": "#email", "kind": "click",
              "outcome": "changed", "observed": True},
             {"from": 1, "to": 2, "selector": "#go", "kind": "click",
              "outcome": "changed", "observed": True}]
    (directory / "bundle.json").write_text(json.dumps({
        "app": "phish", "id": run, "startUrl": a + "/",
        "steps": steps, "transitions": edges}), encoding="utf-8")
    pages = ["<input type='email' id='email'><button id='go'>Next</button>",
             "<input type='email' id='email'><button id='go'>Next</button>",
             "<h1>Welcome back</h1>"]
    for i, body in enumerate(pages):
        (directory / f"step-{i:03d}.html").write_text(
            f"<!doctype html><html><body>{body}</body></html>", encoding="utf-8")
    (directory / "trace.har").write_text(json.dumps({"log": {"entries": []}}),
                                         encoding="utf-8")
    return directory


class SharedTerminalHostTests(IsolatedLab):
    """Two phishing recordings that both end on the same real landing host must
    both load: the shared secondary host is not a reason to drop either flow."""

    def setUp(self):
        super().setUp()
        for name in ("SERVED", "SKIPPED"):
            patch = mock.patch.dict(getattr(lab, name), clear=True)
            patch.start()
            self.addCleanup(patch.stop)
        rec = self.root / "recordings"
        self.a = make_shared_terminal_recording(rec / "aaa-test" / "run-1", "aaa.test", "run-1")
        self.b = make_shared_terminal_recording(rec / "bbb-test" / "run-1", "bbb.test", "run-1")

    def test_both_served_despite_shared_secondary_host(self):
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with contextlib.redirect_stdout(io.StringIO()):
                proxy = run_capture_proxy.ConfiguredMailboxProxy(
                    folders=[self.a, self.b], lenient=True)
            # Both primary hosts are served; the shared host resolves to one of
            # them (the first claimant), not dropped.
            self.assertIn("aaa.test", proxy.captures)
            self.assertIn("bbb.test", proxy.captures)
            self.assertIn("www.shared-landing.test", proxy.captures)
            # Neither recording was skipped over the shared host.
            self.assertNotIn(str(self.a.resolve()), lab.SKIPPED)
            self.assertNotIn(str(self.b.resolve()), lab.SKIPPED)
        sys.modules.pop("run_capture_proxy", None)

    def test_same_primary_host_still_skipped(self):
        # A genuine primary-host clash (two recordings claiming the same start
        # host) is still dropped in lenient mode.
        dup = make_shared_terminal_recording(
            self.root / "recordings" / "aaa-test" / "run-2", "aaa.test", "run-2")
        with mock.patch.dict(sys.modules, fake_mitmproxy()):
            sys.modules.pop("run_capture_proxy", None)
            import run_capture_proxy
            with contextlib.redirect_stdout(io.StringIO()):
                run_capture_proxy.ConfiguredMailboxProxy(
                    folders=[self.a, dup], lenient=True)
            self.assertIn(str(dup.resolve()), lab.SKIPPED)
        sys.modules.pop("run_capture_proxy", None)

class RedirectedAssetTests(unittest.TestCase):
    def test_link_to_pre_redirect_cdn_url_resolves_to_the_asset(self):
        from capture_replay import CaptureReplay
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "rec"; folder.mkdir()
            url = "https://s.test/"
            (folder / "bundle.json").write_text(json.dumps({
                "startUrl": url, "steps": [{"url": url, "html": "step-000.html"}]}),
                encoding="utf-8")
            # The page links the semver-range URL (literal ^); the CDN 302s it to
            # a resolved version, and only the resolved URL carries the CSS body.
            (folder / "step-000.html").write_text(
                '<html><head><link rel="stylesheet" '
                'href="https://cdn.test/tw@^2/x.css"></head><body>hi</body></html>',
                encoding="utf-8")
            (folder / "trace.har").write_text(json.dumps({"log": {"entries": [
                {"request": {"method": "GET", "url": "https://cdn.test/tw@%5E2/x.css"},
                 "response": {"status": 302,
                              "redirectURL": "https://cdn.test/tw@2.2.19/x.css",
                              "content": {"text": "", "mimeType": "text/plain"}}},
                {"request": {"method": "GET", "url": "https://cdn.test/tw@2.2.19/x.css"},
                 "response": {"status": 200, "content": {
                     "text": "body{color:red}", "mimeType": "text/css"}}},
            ]}}), encoding="utf-8")
            cap = CaptureReplay(folder, clean_urls=True)
            page = cap.pages[0].decode()
            # The <link> is rewritten to the local asset, not left pointing at
            # the blocked CDN URL.
            self.assertIn('href="/__mock_capture/assets/', page)
            self.assertNotIn("cdn.test", page)
            served = [m for _, m, u in cap.assets.values() if "css" in m.lower()]
            self.assertTrue(served)



class SubmitEdgeNotAdvanceSelectorTests(unittest.TestCase):
    """A submit-kind forward edge's selector is the <form>, which must not become
    an advance selector: isAdvanceClick matches by closest(), so it would mark
    the step Submitted on a press of any field inside the form, before the user
    reaches the submit control."""

    def test_form_submit_selector_is_not_an_advance_selector(self):
        from capture_replay import CaptureReplay
        from session_lab import lab
        import html as _html, re
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            a, b = "https://s.test/one", "https://s.test/two"
            (f / "bundle.json").write_text(json.dumps({
                "startUrl": a,
                "steps": [{"url": a, "html": "step-000.html"},
                          {"url": b, "html": "step-001.html"}],
                "transitions": [
                    {"from": 0, "to": 1, "kind": "submit", "selector": "form",
                     "outcome": "changed", "observed": True},
                    {"from": 0, "to": 1, "kind": "click", "selector": "#go",
                     "outcome": "changed", "observed": True},
                ]}), encoding="utf-8")
            (f / "step-000.html").write_text(
                '<html><body><form><input id="u"><button id="go">Go</button>'
                "</form></body></html>", encoding="utf-8")
            (f / "step-001.html").write_text(
                "<html><body><h1>Next</h1></body></html>", encoding="utf-8")
            (f / "trace.har").write_text(json.dumps({"log": {"entries": []}}),
                                         encoding="utf-8")
            lab.save_labels(f, {0: ["Email", "Password"]})
            cap = CaptureReplay(f, clean_urls=True)
            page = cap.pages[0].decode()
            m = re.search(r'data-advance-selectors="([^"]*)"', page)
            selectors = json.loads(_html.unescape(m.group(1)))
            # The button click selector stays; the bare "form" (submit) selector
            # is excluded so a field press inside the form can't mark Submitted.
            self.assertIn("#go", selectors)
            self.assertNotIn("form", selectors)


class MissingSnapshotTests(unittest.TestCase):
    """A frame the recorder could not snapshot (a chrome-error page, or a
    still-loading first frame) leaves a state with a screenshot but no HTML. The
    whole recording must still load, serving a placeholder for that one state."""

    def test_recording_loads_when_a_step_html_is_missing(self):
        from capture_replay import CaptureReplay
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            url = "https://hwy.test/x"
            (f / "bundle.json").write_text(json.dumps({
                "startUrl": url,
                "steps": [{"url": url, "html": "step-000.html"},
                          {"url": url, "html": "step-001.html"}],
                # The first frame settles into the real screen.
                "transitions": [{"from": 0, "to": 1, "kind": "dom_settle",
                                 "outcome": "changed"}]}), encoding="utf-8")
            # step-000.html is deliberately NOT written (unsnapshottable frame).
            (f / "step-001.html").write_text(
                '<html><body><form><input id="u">'
                '<button id="go" type="submit">Go</button></form></body></html>',
                encoding="utf-8")
            (f / "trace.har").write_text(json.dumps({"log": {"entries": []}}),
                                         encoding="utf-8")
            cap = CaptureReplay(f, clean_urls=True)
            # Both states build; the missing one is a placeholder, the real one
            # renders; the entry settles onto the real screen.
            self.assertIn(0, cap.pages)
            self.assertIn(1, cap.pages)
            self.assertIn("go", cap.pages[1].decode())
            self.assertEqual(cap.initial_step, 1)



class ProxyMissingSnapshotTests(IsolatedLab):
    """The all-recordings proxy scans each step's HTML to classify benign pages;
    a missing snapshot must not stop the whole recording from loading."""

    def test_mailbox_proxy_loads_recording_with_missing_snapshot(self):
        with mock.patch.dict(lab.SERVED, clear=True), \
             mock.patch.dict(lab.SKIPPED, clear=True):
            rec = self.root / "recordings" / "hwy-pages-dev" / "wf"
            rec.mkdir(parents=True)
            url = "https://hwy.pages.dev/x"
            (rec / "bundle.json").write_text(json.dumps({
                "startUrl": url,
                "steps": [{"url": url, "html": "step-000.html"},
                          {"url": url, "html": "step-001.html"}],
                "transitions": [{"from": 0, "to": 1, "kind": "dom_settle",
                                 "outcome": "changed"}]}), encoding="utf-8")
            # step-000.html is intentionally absent (unsnapshottable frame).
            (rec / "step-001.html").write_text(
                "<html><body><form><input id='u'>"
                "<button id='go' type='submit'>Go</button></form></body></html>",
                encoding="utf-8")
            (rec / "trace.har").write_text(json.dumps({"log": {"entries": []}}),
                                           encoding="utf-8")
            with mock.patch.dict(sys.modules, fake_mitmproxy()):
                sys.modules.pop("run_capture_proxy", None)
                import run_capture_proxy
                with contextlib.redirect_stdout(io.StringIO()):
                    proxy = run_capture_proxy.ConfiguredMailboxProxy(
                        folders=[rec], lenient=True)
                self.assertIn("hwy.pages.dev", proxy.captures)
                self.assertNotIn(str(rec.resolve()), lab.SKIPPED)
            sys.modules.pop("run_capture_proxy", None)



class LeadingSlashPathTests(unittest.TestCase):
    """A recorded URL whose path begins with // (e.g. hwy.pages.dev////%22http://
    ...) must still be served. urlsplit() of a bare origin-form path misreads the
    leading // as an authority and drops slashes, so the proxy derives the path
    by splitting the query off directly."""

    def test_origin_path_preserves_leading_slashes(self):
        import run_capture_proxy
        class Req:
            def __init__(self, path): self.path = path
        self.assertEqual(
            run_capture_proxy._origin_path(Req("////%22https://x//y?a=1")),
            "////%22https://x//y")
        self.assertEqual(run_capture_proxy._origin_path(Req("/foo?b=2")), "/foo")

    def test_recording_with_double_slash_path_is_served(self):
        from capture_replay import CaptureReplay
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "r"; f.mkdir()
            url = "https://hwy.test////%22https://tapestry.test//1?p=9"
            (f / "bundle.json").write_text(json.dumps({
                "startUrl": url,
                "steps": [{"url": url, "html": "step-000.html"}],
                "transitions": []}), encoding="utf-8")
            (f / "step-000.html").write_text(
                "<html><body><h1>Login</h1></body></html>", encoding="utf-8")
            (f / "trace.har").write_text(json.dumps({"log": {"entries": []}}),
                                         encoding="utf-8")
            cap = CaptureReplay(f, clean_urls=True)
            from urllib.parse import urlsplit
            saved = urlsplit(url)
            # The path the proxy now derives (query split off, slashes kept).
            path = saved.path
            status, body, _ = cap.respond("GET", path, saved.query, "hwy.test")
            self.assertEqual(status, 200)
            self.assertIn(b"Login", body)


class InlineDataUriTests(unittest.TestCase):
    """Inline data: URIs are self-contained (an inline image, font or SVG) and
    must survive sanitising. They were being looked up as external assets and,
    not found, replaced with an empty URL -- so every inline image broke."""

    def test_data_uri_img_and_css_are_kept(self):
        from capture_replay import SnapshotSanitizer, rewrite_css
        png = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1"
               "HAwCAAAAC0lEQVR42mNk+M8AAAMBAQBfF1CxAAAAAElFTkSuQmCC")
        raw = (f'<html><body><img src="{png}">'
               f'<div style="background:url({png})"></div></body></html>')
        s = SnapshotSanitizer("https://x.test/", {}, {})
        s.feed(raw); s.close()
        page = "".join(s.result)
        self.assertIn(png, page)          # the <img> keeps its inline image
        self.assertNotIn('src=""', page)  # not blanked out
        # CSS url() with a data URI is left intact, not replaced with url('').
        css = rewrite_css(f"background: url({png})", "https://x.test/", {})
        self.assertIn(png, css)
        self.assertNotIn("url('')", css)
