"""Local, synthetic session lab. Run with Python 3.10+."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import sqlite3

ROOT = Path(__file__).resolve().parent
SITES = ROOT / "sites"
URLS = ROOT / "urls.json"
DATABASE = ROOT / "sessions.sqlite3"
NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
ROUTE = re.compile(r"(?:/[a-zA-Z0-9_-]+)+")
STATES = ("Not reached", "Entered", "Filled", "Submitted")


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
            if not ROUTE.fullmatch(path) or path in used or path.startswith("/api/"):
                raise ValueError(f"Duplicate or invalid local path: {path}")
            used.add(path)
            page["path"] = path
        sites[name] = pages
    return sites


def record(name):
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
            browser = playwright.chromium.launch(headless=False)
            tab = browser.new_page()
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
                    tab.set_content((ROOT / "preview.html").read_text(encoding="utf-8"))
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
            runs[token] = dict(site=site, number=number, labels=labels,
                               states=[STATES[0]] * len(labels), events=[])
        for token, step, state, time in db.execute("SELECT * FROM events ORDER BY rowid"):
            run = runs[token]
            run["events"].append([time, step, STATES[state]])
            current = STATES.index(run["states"][step])
            run["states"][step] = STATES[max(current, state)]
        return list(runs.values())


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, body, mime="application/json"):
        payload = (json.dumps(body) if mime == "application/json" else body).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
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
            return self.respond(403, "Use the local dashboard URL")
        try:
            sites = catalog()
            if post:
                if (self.path != "/api/events" or self.headers.get("Origin") != "http://" + host
                        or self.headers.get("Content-Type") != "application/json"):
                    return self.respond(403, "Invalid request")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 512:
                    return self.respond(400, "Invalid body")
                data = json.loads(self.rfile.read(length))
                return self.respond(200, track(data, sites))
            if self.path == "/api/catalog":
                return self.respond(200, sites)
            if self.path == "/api/history":
                return self.respond(200, history())
            if self.path in ("/lab.js", "/lab.css"):
                mime = "text/javascript" if self.path.endswith(".js") else "text/css"
                return self.respond(200, (ROOT / self.path[1:]).read_text(encoding="utf-8"), mime)
            if self.path == "/" or any(page["path"] == self.path for pages in sites.values() for page in pages):
                return self.respond(200, (ROOT / "index.html").read_text(encoding="utf-8"), "text/html")
            self.respond(404, "Unknown route")
        except (KeyError, TypeError, ValueError, sqlite3.ProgrammingError) as error:
            self.respond(400, str(error))

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", metavar="SITE")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    catalog()
    if args.record:
        lock = ROOT / ".record.lock"
        lock.touch(exist_ok=False)
        try:
            record(args.record)
        finally:
            lock.unlink()
    else:
        initialize()
        with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
            print(f"Session lab: http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()
