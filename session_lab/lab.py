"""Local, synthetic session lab. Run with Python 3.10+."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent
MOUNT = "/session-lab"
POLICY = "default-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'; object-src 'none'"
SITES = ROOT / "sites"
URLS = ROOT / "urls.json"
DATABASE = ROOT / "sessions.sqlite3"
NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
ROUTE = re.compile(r"(?:/[a-zA-Z0-9_-]+)+")
STATES = ("Not reached", "Entered", "Filled", "Submitted")
# Dashboard views served from index.html; no site page may use these paths.
RESERVED = {"/results"}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def catalog():
    routes = read(URLS)
    sites = {}
    used = set()
    for file in sorted(SITES.glob("*/metadata.json")):
        name = file.parent.name
        pages = read(file)["pages"]
        if not NAME.fullmatch(name) or not pages:
            raise ValueError(f"Check site name and pages for {name}")
        for page in pages:
            path = routes.get(page["original"], page["original"])
            if (not ROUTE.fullmatch(path) or path in used or path.startswith("/api/")
                    or path in RESERVED):
                raise ValueError(f"Duplicate or invalid local path: {path}")
            used.add(path)
            page["path"] = path
        sites[name] = pages
    return sites


LABELS_FILE = "session-labels.json"
RECORDINGS_DIR = ROOT.parent / "recordings"
# Recording folders the running proxy serves (folder -> open URL and hosts)
# and folders it could not load (folder -> reason), for the dashboard.
SERVED = {}
SKIPPED = {}
_BUNDLE_CACHE = {}
# Domain overrides: the running proxy registers its {original_host: served_host}
# map here, and the dashboard toggle flips whether it is applied. When on, each
# recording is shown and launched under its served domain; when off, under the
# original captured domain. Shared in-process with the proxy, so the toggle and
# the request routing always agree.
DOMAIN_MAP = {}
_OVERRIDES_ON = True


def register_domain_map(mapping):
    """The proxy calls this with {original_host: served_host} at startup."""
    global DOMAIN_MAP
    DOMAIN_MAP = dict(mapping or {})


def domain_overrides_on():
    """True when overrides exist and the toggle is on."""
    return bool(_OVERRIDES_ON and DOMAIN_MAP)


def set_domain_overrides(enabled):
    global _OVERRIDES_ON
    _OVERRIDES_ON = bool(enabled)
    return domain_overrides_state()


def domain_overrides_state():
    return {"enabled": bool(_OVERRIDES_ON), "has_overrides": bool(DOMAIN_MAP),
            "count": len(DOMAIN_MAP)}


def served_host(host):
    """Map an original host to its served host when overrides are on."""
    host = (host or "").lower()
    return DOMAIN_MAP.get(host, host) if domain_overrides_on() else host


def _override_url(url):
    """Rewrite a URL's host to the served host when overrides are on."""
    if not domain_overrides_on() or not url:
        return url
    parts = urlsplit(url)
    served = DOMAIN_MAP.get((parts.hostname or "").lower())
    if not served:
        return url
    netloc = served + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
# Flows of offline recordings loaded by the running proxy, keyed by
# "<app>/<recording id>". Synthetic site names cannot contain "/".
RECORDED = {}


def categories():
    return read(ROOT / "categories.json")


def resolve_category(value):
    """Accept a category number from categories.json or its exact label."""
    table = categories()
    value = str(value).strip()
    if value in table:
        return table[value]
    for label in table.values():
        if value.lower() == label.lower():
            return label
    raise ValueError(f"Unknown category: {value}")


def normalize_labels(value):
    """Return a list of resolved categories from a string or list value."""
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list):
        raise ValueError("Label must be a category or a list of categories")
    result = []
    for item in values:
        category = resolve_category(item)
        if category not in result:
            result.append(category)
    return result


def load_labels(directory):
    """Return {state index: [categories]} saved beside a recording, or {}.

    A screen may carry several categories. Labels live in their own file so
    the recorded evidence in bundle.json is never rewritten when a screen is
    labelled after the fact. An older single-string value still loads.
    """
    path = Path(directory) / LABELS_FILE
    if not path.exists():
        return {}
    raw = read(path).get("labels", {})
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid labels in {path}")
    labels = {}
    for key, value in raw.items():
        if not str(key).isdecimal():
            raise ValueError(f"Invalid label entry in {path}: {key}")
        categories = normalize_labels(value)
        if categories:
            labels[int(key)] = categories
    return labels


def save_labels(directory, labels):
    """Persist {index: [categories]} (a plain string per index is also accepted)."""
    path = Path(directory) / LABELS_FILE
    cleaned = {}
    for key in sorted(labels):
        categories = normalize_labels(labels[key])
        if categories:
            cleaned[str(key)] = categories
    if cleaned:
        write(path, {"version": 1, "labels": cleaned})
    elif path.exists():
        path.unlink()


def recorded_flow(bundle, steps, labels, step_url):
    """Build a session flow from labelled recorded states.

    Each category is one flow step, ordered by the first recorded state that
    carries it; several states (an error variant, say) may share a step.
    Unlabelled states, such as loading screens, are not steps.
    Returns (site key, pages, {state index: flow step}) or None.
    """
    labels = {i: ([c] if isinstance(c, str) else list(c))
              for i, c in labels.items() if 0 <= i < len(steps) and c}
    if not labels:
        return None
    # A step is a screen, identified by its ordered set of categories, so a
    # screen tagged with several categories is one step; screens with the same
    # set (e.g. an error variant) collapse into one step.
    order = []
    for index in sorted(labels):
        key = tuple(labels[index])
        if key not in order:
            order.append(key)
    pages = [{"category": ", ".join(key), "categories": list(key),
              "states": [], "url": "", "recorded": True} for key in order]
    state_steps = {}
    for index in sorted(labels):
        flow_step = order.index(tuple(labels[index]))
        state_steps[index] = flow_step
        pages[flow_step]["states"].append(index)
        if not pages[flow_step]["url"]:
            pages[flow_step]["url"] = step_url(index)
    key = f"{bundle.get('app') or 'recording'}/{bundle.get('id') or 'unnamed'}"
    return key, pages, state_steps


def register_recorded(key, pages):
    RECORDED[key] = pages


def register_served(folder, start_url, hosts):
    folder = str(Path(folder).resolve())
    SKIPPED.pop(folder, None)
    SERVED[folder] = {"open_url": start_url, "hosts": list(hosts)}


def register_skipped(folder, reason):
    SKIPPED[str(Path(folder).resolve())] = str(reason)[:200]


def _bundle_summary(folder):
    """Small, cached summary of one recording's bundle.json."""
    path = folder / "bundle.json"
    stamp = path.stat().st_mtime_ns
    cached = _BUNDLE_CACHE.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    bundle = read(path)
    steps = bundle.get("steps") or []
    hosts = []
    for step in steps:
        host = urlsplit(step.get("url") or "").hostname
        if host and host not in hosts:
            hosts.append(host)
    summary = {"start_url": bundle.get("startUrl", ""), "screens": len(steps), "hosts": hosts}
    _BUNDLE_CACHE[path] = (stamp, summary)
    return summary


def recordings_overview(root=None):
    """Every recording under recordings/, newest run first within each site.

    A site folder may hold bundle.json itself or one folder per recording
    run. Each entry says whether the running proxy serves it and, if not,
    why. Nothing here reads snapshots, HAR files or recorded input.
    """
    root = Path(root or RECORDINGS_DIR)
    if not root.is_dir():
        return []
    result = []
    for app in sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink()):
        runs = [app] if (app / "bundle.json").is_file() else [
            run for run in app.iterdir()
            if run.is_dir() and not run.is_symlink() and (run / "bundle.json").is_file()]
        runs.sort(key=lambda run: ((run / "bundle.json").stat().st_mtime, run.name), reverse=True)
        for position, run in enumerate(runs):
            try:
                summary = _bundle_summary(run)
                labels = load_labels(run)
            except (OSError, ValueError) as error:
                summary, labels = {"start_url": "", "screens": 0, "hosts": []}, {}
                reason = f"Unreadable: {error}"
            else:
                reason = None
            flow = []
            seen = set()
            for index in sorted(labels):
                key = tuple(labels[index])
                if key not in seen:
                    seen.add(key)
                    flow.append(", ".join(key))
            key = str(run.resolve())
            served = SERVED.get(key)
            rel = run.resolve().relative_to(root.resolve()).as_posix()
            result.append({
                "site": app.name,
                "run": run.name if run != app else "",
                "path": rel,
                "latest": position == 0,
                "start_url": summary["start_url"],
                "hosts": [served_host(h) for h in summary["hosts"]],
                "screens": summary["screens"],
                "flow": flow,
                "served": bool(served),
                "open_url": _override_url(served["open_url"]) if served else "",
                "note": reason or SKIPPED.get(key, ""),
            })
    return result


def all_sites():
    return {**catalog(), **RECORDED}


# A session continues across recorded screens, including screens on another
# domain, by handing its token over through the proxy: the leaving screen
# posts Handoff with the destination state, the next screen claims it.
HANDOFFS = {}
HANDOFF_SECONDS = 30


def track_recorded(key, body, now=None):
    """Record a tracker event from a replayed recording page.

    The proxy decides the site key from the request host, so a page can only
    log events for its own recording. Only step numbers, the event type, the
    recorded state number and the session token are accepted; input values
    are never part of the event.
    """
    if not body or len(body) > 512:
        raise ValueError("Invalid event request")
    data = json.loads(body)
    if not isinstance(data, dict) or data.get("site", key) != key:
        raise ValueError("Invalid event")
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    pending = HANDOFFS.setdefault(key, {})
    action = data.get("action")
    state = data.pop("state", None)
    if state is not None and (type(state) is not int or state < 0):
        raise ValueError("Invalid state")
    if action == "Handoff":
        token, target = data.get("token"), data.get("to")
        if (data.keys() - {"site", "action", "token", "to"} or not isinstance(token, str)
                or type(target) is not int or target < 0):
            raise ValueError("Invalid handoff")
        initialize()
        with closing(sqlite3.connect(DATABASE, timeout=10)) as db:
            if not db.execute("SELECT 1 FROM runs WHERE token=? AND site=?",
                              (token, key)).fetchone():
                raise ValueError("Unknown session")
        pending[target] = (token, now + HANDOFF_SECONDS)
        return {}
    claimed = None
    if state is not None:
        entry = pending.pop(state, None)
        if entry and entry[1] >= now:
            claimed = entry[0]
    if action == "Claim":
        if data.keys() - {"site", "action"}:
            raise ValueError("Invalid claim")
        return {"token": claimed} if claimed else {}
    if claimed and not data.get("token"):
        data["token"] = claimed
    data["site"] = key
    initialize()
    return track(data, {key: RECORDED[key]})


def record(name, manager=False):
    if not NAME.fullmatch(name):
        raise ValueError("Use letters, numbers, underscores or hyphens for the site name")
    from playwright.sync_api import sync_playwright

    categories = read(ROOT / "categories.json")
    folder = SITES / name
    if any(path.startswith(f"/{name}/") for path in read(URLS)):
        raise ValueError("That site name already has configured URLs")
    folder.mkdir(exist_ok=False)
    pages = []
    try:
        with sync_playwright() as playwright:
            options = {"headless": False}
            if manager:
                options["proxy"] = {"server": "http://127.0.0.1:8080"}
            browser = playwright.chromium.launch(**options)
            tab = browser.new_page()
            preview = (ROOT / "preview.html").as_uri()
            if manager:
                manager_url = "http://mock.test" + MOUNT
                preview = manager_url + "/preview.html"
                allowed = {preview, manager_url + "/preview.js", manager_url + "/lab.css"}

                def allow_preview(route):
                    if route.request.url in allowed:
                        route.continue_()
                    else:
                        route.abort()

                tab.route("**/*", allow_preview)
            print(" | ".join(f"{key} {value}" for key, value in categories.items()))
            print("Select a number, save with n, then click Next in the preview. q ends the flow.")
            selected = None
            button = None
            while True:
                command = input("Category / n / q > ").strip().lower()
                if command in ("q", "quit"):
                    break
                if pages and not button:
                    button = tab.evaluate("document.body.dataset.clicked")
                    if not button:
                        print("Click Next or Continue in the preview first.")
                        continue

                if command in categories:
                    selected = categories[command]
                    response = tab.goto(preview)
                    if manager and (not response or not response.ok
                                    or response.headers.get("x-mock-proxy") != "local-only"):
                        raise RuntimeError("Start the updated project proxy on port 8080")
                    tab.locator("h1").evaluate("(el, text) => el.textContent = text", selected)
                elif command in ("n", "next") and selected:
                    path = f"/{name}/{len(pages) + 1}"
                    routes = read(URLS)
                    if any(page["path"] == path for flow in catalog().values() for page in flow):
                        print(f"Path already in use: {path}")
                        continue
                    if pages:
                        pages[-1]["button"] = button
                    button = None
                    pages.append(dict(category=selected, original=path, button="Finish"))
                    routes[path] = path
                    write(URLS, routes)
                    write(folder / "metadata.json", {"pages": pages})
                    print(f"Saved {path}. Click a navigation button or enter q to finish.")
                    tab.locator("button").evaluate_all("buttons => buttons.forEach(b => b.disabled = false)")
                    selected = None
                else:
                    print("Select a category number before saving.")
            browser.close()
    finally:
        if not pages:
            folder.rmdir()


def initialize():
    with closing(sqlite3.connect(DATABASE)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(
                token TEXT PRIMARY KEY, site TEXT, number INTEGER, pages TEXT,
                UNIQUE(site, number)
            );
            CREATE TABLE IF NOT EXISTS events(
                token TEXT REFERENCES runs, step INTEGER, state INTEGER, time TEXT,
                PRIMARY KEY(token, step, state)
            );
        """)


def track(data, sites):
    if not isinstance(data, dict) or data.keys() - {"site", "step", "action", "token"}:
        raise ValueError("Invalid event")
    site = data["site"]
    step = data["step"]
    action = data["action"]
    token = data.get("token")
    if type(step) is not int or step < 0 or action not in STATES[1:]:
        raise ValueError("Unknown step or action")
    with closing(sqlite3.connect(DATABASE, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if token is None:
            if step or action != "Entered":
                raise ValueError("Start on the first page")
            token = secrets.token_hex(16)
            pages = sites[site]
            db.execute("""INSERT INTO runs SELECT ?, ?, COALESCE(MAX(number),0)+1, ?
                          FROM runs WHERE site=?""", (token, site, json.dumps(pages), site))
        else:
            row = db.execute("SELECT pages FROM runs WHERE token=? AND site=?", (token, site)).fetchone()
            if not row:
                raise ValueError("Unknown session")
            pages = json.loads(row[0])
        if step >= len(pages):
            raise ValueError("Invalid page")
        if step or action != "Entered":
            required = (step - 1, 3) if action == "Entered" else (step, 1)
            if not db.execute("SELECT 1 FROM events WHERE token=? AND step=? AND state=?",
                              (token, *required)).fetchone():
                raise ValueError("Invalid event sequence")
        db.execute("INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?)",
                   (token, step, STATES.index(action), datetime.now(timezone.utc).isoformat()))
        return {"token": token}


def history():
    with closing(sqlite3.connect(DATABASE)) as db:
        db.execute("BEGIN")
        runs = {}
        for token, site, number, pages in db.execute("SELECT * FROM runs ORDER BY rowid DESC"):
            labels = [page["category"] for page in json.loads(pages)]
            runs[token] = dict(token=token, site=site, number=number, labels=labels,
                               states=[STATES[0]] * len(labels), events=[])
        for token, step, state, time in db.execute("SELECT * FROM events ORDER BY rowid"):
            run = runs[token]
            run["events"].append([time, step, STATES[state]])
            current = STATES.index(run["states"][step])
            run["states"][step] = STATES[max(current, state)]
        return list(runs.values())


def delete_recording(rel, root=None):
    """Delete one recording folder under recordings/, from disk.

    The path is validated to resolve strictly inside recordings/, is not a
    symlink, and is either a run (has bundle.json) or a site folder directly
    under recordings/. Nothing outside recordings/ can ever be removed.
    """
    root = Path(root or RECORDINGS_DIR).resolve()
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError("Invalid recording path")
    parts = rel.replace("\\", "/").strip("/").split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        raise ValueError("Invalid recording path")
    target = root.joinpath(*parts)
    if target.is_symlink():
        raise ValueError("Refusing to delete a symlink")
    resolved = target.resolve()
    if resolved == root or root not in resolved.parents:
        raise ValueError("Path is outside recordings/")
    if not target.is_dir():
        raise ValueError("Recording folder not found")
    # Only a real recording run, or a site folder that holds runs.
    is_run = (target / "bundle.json").is_file()
    is_site = target.parent.resolve() == root
    if not (is_run or is_site):
        raise ValueError("Not a recording folder")
    shutil.rmtree(target)
    SERVED.pop(str(resolved), None)
    SKIPPED.pop(str(resolved), None)
    # Drop the deleted recording's session flow(s) so it stops appearing in
    # the dashboard's flow list until the proxy restarts. A recording's flow
    # key is "<site>/<run>", i.e. its recordings-relative path.
    rel = resolved.relative_to(root).as_posix()
    for flow_key in [k for k in RECORDED if k == rel or k.startswith(rel + "/")]:
        RECORDED.pop(flow_key, None)
    # Remove an emptied site folder so it stops showing as a bare entry.
    parent = target.parent
    if parent.resolve() != root and parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()
    return {"deleted": True, "path": resolved.relative_to(root).as_posix()}


def clear_sessions(data):
    """Delete session records: one run (token), one site, or all of them.

    Only local research records in sessions.sqlite3 are removed; recordings,
    labels and site definitions are untouched.
    """
    if not isinstance(data, dict) or data.keys() - {"site", "token"}:
        raise ValueError("Invalid clear request")
    with closing(sqlite3.connect(DATABASE, timeout=10)) as db, db:
        if data.get("token"):
            params = (data["token"],)
            db.execute("DELETE FROM events WHERE token=?", params)
            removed = db.execute("DELETE FROM runs WHERE token=?", params).rowcount
        elif data.get("site"):
            params = (data["site"],)
            db.execute("DELETE FROM events WHERE token IN "
                       "(SELECT token FROM runs WHERE site=?)", params)
            removed = db.execute("DELETE FROM runs WHERE site=?", params).rowcount
        else:
            db.execute("DELETE FROM events")
            removed = db.execute("DELETE FROM runs").rowcount
    return {"cleared": True, "removed": removed}


def json_response(status, data):
    return status, json.dumps(data).encode(), "application/json"


def dispatch(path, method, body=None, mount=""):
    """Serve the same local fixtures in the manager and the standalone lab."""
    try:
        if method == "POST":
            if not body or len(body) > 512:
                return json_response(400, "Invalid event request")
            if path == "/api/events":
                initialize()
                return json_response(200, track(json.loads(body), catalog()))
            if path == "/api/clear":
                initialize()
                return json_response(200, clear_sessions(json.loads(body)))
            if path == "/api/recordings/delete":
                data = json.loads(body)
                if not isinstance(data, dict) or data.keys() - {"path"}:
                    return json_response(400, "Invalid delete request")
                return json_response(200, delete_recording(data.get("path")))
            if path == "/api/domain-overrides":
                data = json.loads(body)
                if not isinstance(data, dict) or "enabled" not in data:
                    return json_response(400, "Invalid toggle request")
                return json_response(200, set_domain_overrides(data.get("enabled")))
            return json_response(400, "Unknown route")
        if path == "/api/domain-overrides":
            return json_response(200, domain_overrides_state())
        if path == "/api/recordings":
            return json_response(200, recordings_overview())
        if path == "/api/catalog":
            return json_response(200, all_sites())
        if path == "/api/history":
            initialize()
            return json_response(200, history())
        assets = {"/lab.js": "text/javascript", "/lab.css": "text/css",
                  "/preview.html": "text/html", "/preview.js": "text/javascript"}
        if path in assets:
            return 200, (ROOT / path[1:]).read_bytes(), assets[path]
        if (path == "/" or path in RESERVED
                or any(page["path"] == path for pages in catalog().values() for page in pages)):
            html = (ROOT / "index.html").read_text(encoding="utf-8")
            html = html.replace('href="/', f'href="{mount}/').replace('src="/', f'src="{mount}/')
            return 200, html.encode(), "text/html"
        return json_response(404, "Unknown route")
    except (KeyError, TypeError, ValueError, sqlite3.ProgrammingError) as error:
        return json_response(400, str(error))


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, payload, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", POLICY)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.handle_request(False)

    def do_POST(self):
        self.handle_request(True)

    def handle_request(self, post):
        host = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get("Host") != host:
            return self.respond(*json_response(403, "Use the local dashboard URL"))
        body = None
        if post:
            if (self.headers.get("Origin") != "http://" + host
                    or self.headers.get("Content-Type") != "application/json"):
                return self.respond(*json_response(403, "Invalid request"))
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if not 0 < length <= 512:
                return self.respond(*json_response(400, "Invalid body"))
            body = self.rfile.read(length)
        self.respond(*dispatch(self.path, self.command, body))

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", metavar="SITE")
    parser.add_argument("--manager", action="store_true", help="Load the recording preview from mock.test")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.manager and not args.record:
        parser.error("--manager requires --record SITE")
    catalog()
    if args.record:
        lock = ROOT / ".record.lock"
        lock.touch(exist_ok=False)
        try:
            record(args.record, manager=args.manager)
        finally:
            lock.unlink()
    else:
        initialize()
        with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
            print(f"Session lab: http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()
