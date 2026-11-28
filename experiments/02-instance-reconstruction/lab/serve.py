"""The experiment on a screen: two lanes, Camunda 8.8 above and Camunda 8.9 below, one step at a time.

    scripts/ui.sh            (starts the port-forwards, then this server)   or, with the LAB_* variables already set:
    python3 lab/serve.py [--port 8099]

The server listens on 127.0.0.1 unless LAB_BIND says otherwise (inside a container). It runs fixed operations only (lab/flow.py):
no generic engine proxy, keys are digits, variable names are identifiers, and every write needs the header X-Lab (a form or a
script on another site cannot set it without a preflight). It carries the same guards as the rest of the lab: no default
engine address (loopback, or a host named in LAB_ALLOW_HOSTS) and no default database command. One write runs at a time.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import auto  # noqa: E402
import flow  # noqa: E402
import labcommon as c  # noqa: E402

WRITE_LOCK = threading.Lock()
MAX_BODY = 64 * 1024
NAV_ADDRESS = re.compile(r"^((https://[A-Za-z0-9.-]+)|(http://(127\.0\.0\.1|localhost)(:[0-9]{2,5})?))?/[A-Za-z0-9/_.-]*$")


def nav_item(href: str, label: str, note: str, current: bool) -> str:
    text = f"{label}<span>{note}</span>"
    if not href:
        return f'<span class="off" title="address not configured">{text}</span>'
    if not NAV_ADDRESS.match(href):
        c.die("navigation address must be https://host/path or /path")
    return f'<a href="{href}"' + (' aria-current="page"' if current else "") + f">{text}</a>"


def page() -> str:
    """The page with the shared research-lab navigation. Addresses come from the environment: this page names no host."""
    nav = ('<nav class="rl-nav" aria-label="Research lab"><b>Research lab</b>'
           + nav_item(os.environ.get("LAB_NAV_LIFECYCLE", ""), "Role lifecycle", "experiment 01", False)
           + nav_item(os.environ.get("LAB_NAV_RECONSTRUCTION", "/"), "Instance reconstruction", "experiment 02", True) + "</nav>")
    return open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8").read().replace("<!--NAV-->", nav)


ACTIONS = {  # path -> function of the JSON body
    "/api/start": lambda b: flow.start(),
    "/api/move": lambda b: flow.move(str(b.get("v")), str(b.get("key")), str(b.get("element")), str(b.get("dir"))),
    "/api/vars": lambda b: flow.set_variables(str(b.get("v")), str(b.get("key")), b.get("changes")),
    "/api/migrate": lambda b: flow.migrate(str(b.get("key"))),
    "/api/cancel": lambda b: flow.cancel_workflow(str(b.get("v")), str(b.get("key"))),
    "/api/auto/scan": lambda b: auto.prepare(),
    "/api/auto/samples": lambda b: auto.samples(str(b.get("template") or "")),
}


def pair_for(path: str, body: dict):
    """The 8.8 root key the action belongs to, found before it runs (None for start: its pair is the new instance)."""
    try:
        key = str(body.get("key"))
        if path in ("/api/move", "/api/vars"):
            return flow.pair_of(str(body.get("v")), flow.check_key(key))
        if path == "/api/migrate":
            return flow.pair_of("8.8", flow.check_key(key))
        if path == "/api/cancel":
            return flow.pair_of(str(body.get("v")), flow.check_key(key))
    except BaseException:  # noqa: BLE001  (the action itself reports a bad key)
        return None
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj).encode(), "application/json")

    def failure(self, error: BaseException):
        if isinstance(error, c.LabError):
            return self.json({"error": error.message}, 400)
        if isinstance(error, OSError):
            return self.json({"error": f"an engine or the database is not reachable: {error}"}, 502)
        return self.json({"error": f"{type(error).__name__}: {error}"}, 500)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html"):
                self.send(200, page().encode(), "text/html; charset=utf-8")
            elif url.path == "/api/auto":
                self.json(auto.state())
            elif url.path == "/api/templates":
                self.json([{"id": t["id"], "title": t["title"], "positions": len(t["positions"])} for t in auto.TEMPLATES])
            elif url.path == "/api/models":
                self.json(flow.MODELS)
            elif url.path == "/api/health":
                self.json(flow.health(q.get("v", "")))
            elif url.path == "/api/instances":
                self.json(flow.instances(q.get("v", ""), q.get("which", "top")))
            elif url.path == "/api/detail":
                self.json(flow.detail(q.get("v", ""), q.get("key", "")))
            elif url.path == "/api/calls":
                after, since = q.get("after", "0"), q.get("since", "0")
                self.json(c.calls_after(int(after) if after.isdigit() else 0, int(since) if since.isdigit() else 0))
            else:
                self.send(404, b"not found", "text/plain")
        except (c.LabError, Exception) as error:  # noqa: BLE001  (LabError is a SystemExit)
            self.failure(error)

    def do_POST(self):
        if self.path not in ACTIONS and self.path not in ("/api/auto/start", "/api/auto/stop"):
            return self.send(404, b"not found", "text/plain")
        if self.headers.get("X-Lab") != "1":
            return self.send(403, b"missing X-Lab header", "text/plain")
        size = int(self.headers.get("Content-Length") or 0)
        if size > MAX_BODY:
            return self.json({"error": "request too large"}, 413)
        try:
            body = json.loads(self.rfile.read(size) or b"{}")
        except ValueError:
            return self.json({"error": "body is not JSON"}, 400)
        if not isinstance(body, dict):
            return self.json({"error": "body must be an object"}, 400)
        if self.path == "/api/auto/stop":
            return self.json(auto.stop())
        if not WRITE_LOCK.acquire(blocking=False):
            return self.json({"error": "auto migration is running" if auto.running() else "another step is still running"}, 409)
        if self.path == "/api/auto/start":  # the run keeps the write lock until it ends
            try:
                auto.start(done=WRITE_LOCK.release)
            except (c.LabError, Exception) as error:  # noqa: BLE001
                WRITE_LOCK.release()
                return self.failure(error)
            return self.json(auto.state())
        try:
            pair = pair_for(self.path, body)
            with c.collect() as seqs:
                try:
                    result = ACTIONS[self.path](body)
                finally:
                    c.tag(seqs, pair)
            if self.path == "/api/start":
                c.tag(seqs, result.get("key"))
            self.json(result)
        except (c.LabError, Exception) as error:  # noqa: BLE001  (LabError is a SystemExit)
            self.failure(error)
        finally:
            WRITE_LOCK.release()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8099)
    args = ap.parse_args()
    c.engine("8.8")
    c.engine("8.9")
    if not (os.environ.get("LAB_PG_EXEC") or os.environ.get("LAB_PG_HOST")):
        c.die("neither LAB_PG_HOST nor LAB_PG_EXEC is set (no default on purpose)")
    bind = os.environ.get("LAB_BIND", "127.0.0.1")  # loopback unless the container's own port is meant to be reached by a Service
    print(f"experiment 02 page on http://{bind}:{args.port}/  (Ctrl-C to stop)", flush=True)
    ThreadingHTTPServer((bind, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
