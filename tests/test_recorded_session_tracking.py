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


class LabelAndFlowTests(IsolatedLab):
    def test_labels_round_trip_without_touching_bundle(self):
        folder = make_recording(self.root / "rec")
        before = (folder / "bundle.json").read_bytes()
        lab.save_labels(folder, {4: "Password", 1: "Email"})
        self.assertEqual(lab.load_labels(folder), {1: "Email", 4: "Password"})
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
        self.assertEqual(lab.load_labels(folder), {1: "Email", 4: "Password"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            label_recording.main([str(folder), "--set", "4=-", "--list"])
        # --list only displays; it does not apply --set.
        self.assertEqual(lab.load_labels(folder), {1: "Email", 4: "Password"})
        with contextlib.redirect_stdout(io.StringIO()):
            label_recording.main([str(folder), "--set", "4=-"])
        self.assertEqual(lab.load_labels(folder), {1: "Email"})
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
            self.assertEqual(recorder.labels, {0: "Email"})
            recorder.state = lambda: ("https://x.test/", "<p>changed</p>")
            self.assertIsNone(recorder.label("Password"))
            self.assertEqual(recorder.labels, {0: "Email"})
            recorder.state = lambda: ("https://x.test/", "<p>a</p>")
            recorder.pending = {"from": 0}
            self.assertIsNone(recorder.label("Password"))
            recorder.pending = None
            self.assertEqual(recorder.label(None), 0)
        self.assertEqual(recorder.labels, {})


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
