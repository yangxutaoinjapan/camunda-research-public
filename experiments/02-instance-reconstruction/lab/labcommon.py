"""Shared helpers of experiment 02. Standard library only.

Two guards live here, on purpose:
  * There is NO default engine address. `LAB_ENGINE_88` and `LAB_ENGINE_89` must be set, and only loopback hosts are
    accepted (the lab is reached through `kubectl port-forward`), so a forgotten variable or a pasted production
    address stops the run instead of reaching a real cluster.
  * PostgreSQL is reached either through a command the caller names in `LAB_PG_EXEC` (for example
    `kubectl -n <lab namespace> exec -i deploy/<postgres deployment> --`, which needs psql there) or directly at the
    address in `LAB_PG_HOST` (host:port, trust authentication, no tools needed); there is no default either.
  * Inside a cluster the engines are Services, not loopback: `LAB_ALLOW_HOSTS` then names the exact host names that may be
    used (comma separated). A host that is neither loopback nor named there is refused.
"""
from __future__ import annotations

import collections
import contextlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


class LabError(SystemExit):
    """A guard or a failed call. A script exits with the message (code 2); the page server shows the message."""

    def __init__(self, message: str):
        super().__init__(2)
        self.message = message


def die(message: str) -> "NoReturn":  # noqa: F821
    print(f"lab: {message}", file=sys.stderr)
    raise LabError(message)


# Every call to an engine or to the snapshot database is written to this list (newest last) so the page can show the calls
# as they happen. Reads that only keep the page up to date, and the polling inside waits, are run quiet and stay out.
CALLS: collections.deque = collections.deque(maxlen=600)
_CALL_LOCK = threading.Lock()
_CALL_SEQ = [0]
_TAG_REV = [0]
_QUIET = threading.local()
_SCOPE = threading.local()
_READ_ONLY = threading.local()


@contextlib.contextmanager
def collect():
    """Calls made inside the block are remembered (by number) so they can be tied to one instance pair afterwards."""
    seqs: list = []
    before = getattr(_SCOPE, "seqs", None)
    _SCOPE.seqs = seqs
    try:
        yield seqs
    finally:
        _SCOPE.seqs = before


def tag(seqs, pair) -> None:
    """Tie calls to a pair (the key of the 8.8 root instance). The page shows only the calls of the pair it displays."""
    if not pair:
        return
    wanted = set(seqs)
    with _CALL_LOCK:
        _TAG_REV[0] += 1
        for call in CALLS:
            if call["seq"] in wanted:
                call["pair"], call["rev"] = pair, _TAG_REV[0]


@contextlib.contextmanager
def quiet():
    before = getattr(_QUIET, "on", False)
    _QUIET.on = True
    try:
        yield
    finally:
        _QUIET.on = before


@contextlib.contextmanager
def read_only():
    """Inside the block this thread may only read Camunda 8.8: a GET, or a POST to a search endpoint. Anything else stops here,
    before it is sent."""
    before = getattr(_READ_ONLY, "on", False)
    _READ_ONLY.on = True
    try:
        yield
    finally:
        _READ_ONLY.on = before


def _lane(url: str) -> str:
    for version, name in (("8.8", "LAB_ENGINE_88"), ("8.9", "LAB_ENGINE_89")):
        base = os.environ.get(name, "").rstrip("/")
        if base and url.startswith(base):
            return version
    return "?"


def record(lane: str, method: str, path: str, status, ms: int, request=None, response=None) -> None:
    if getattr(_QUIET, "on", False):
        return
    def cut(value):
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
        return text if len(text) <= 1500 else text[:1500] + f"... ({len(text)} characters)"
    with _CALL_LOCK:
        _CALL_SEQ[0] += 1
        if getattr(_SCOPE, "seqs", None) is not None:
            _SCOPE.seqs.append(_CALL_SEQ[0])
        CALLS.append({"seq": _CALL_SEQ[0], "pair": None, "rev": 0, "t": time.strftime("%H:%M:%S"), "lane": lane, "method": method, "path": path,
                      "status": status, "ms": ms, "request": None if request is None else cut(request),
                      "response": None if response is None else cut(response)})


def calls_after(seq: int, rev: int = 0) -> list:
    """New calls, and older ones whose pair was set after the page last asked."""
    with _CALL_LOCK:
        return [dict(x) for x in CALLS if x["seq"] > seq or x["rev"] > rev]


def engine(version: str) -> str:
    name = {"8.8": "LAB_ENGINE_88", "8.9": "LAB_ENGINE_89"}[version]
    base = os.environ.get(name, "").rstrip("/")
    if not base:
        die(f"{name} is not set (no default on purpose): export it as http://127.0.0.1:<port> of a port-forward")
    host = urllib.parse.urlparse(base).hostname or ""
    named = {h.strip() for h in os.environ.get("LAB_ALLOW_HOSTS", "").split(",") if h.strip()}
    if host not in {"127.0.0.1", "localhost", "::1"} | named:
        die(f"{name} must point at a loopback port-forward or at a host named in LAB_ALLOW_HOSTS, got host {host!r}")
    return base


def http(method: str, url: str, body=None, *, raw: bytes | None = None, headers: dict | None = None, timeout: int = 60):
    """JSON in, (status, parsed JSON or text) out. Never raises on an HTTP error status: the caller decides."""
    if getattr(_READ_ONLY, "on", False) and _lane(url) != "8.9":  # fail closed: an address that is not clearly 8.9 is treated as 8.8
        if not (method == "GET" or (method == "POST" and urllib.parse.urlparse(url).path.endswith("/search"))):
            die(f"refused: {method} {urllib.parse.urlparse(url).path} on {_lane(url)} during a read-only run")
    data =raw if raw is not None else (None if body is None else json.dumps(body).encode())
    head = {"Accept": "application/json"}
    if raw is None and body is not None:
        head["Content-Type"] = "application/json"
    head.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=head)
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status, text = response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        status, text = error.code, error.read().decode()
    except (urllib.error.URLError, OSError) as error:
        record(_lane(url), method, urllib.parse.urlparse(url).path, "error", int((time.time() - started) * 1000), body, str(error))
        raise
    try:
        parsed = json.loads(text) if text else None
    except json.JSONDecodeError:
        parsed = text
    record(_lane(url), method, urllib.parse.urlparse(url).path, status, int((time.time() - started) * 1000),
           body if raw is None else f"<{len(raw)} bytes of resources>", parsed if not isinstance(parsed, str) or len(parsed) < 400 else f"<{len(parsed)} characters>")
    return status, parsed


def deploy(base: str, files: dict[str, bytes]) -> dict:
    """POST /v2/deployments (multipart, field `resources`)."""
    boundary = uuid.uuid4().hex
    parts = []
    for name, content in files.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="resources"; filename="{name}"\r\n'
                     f"Content-Type: application/octet-stream\r\n\r\n".encode() + content + b"\r\n")
    raw = b"".join(parts) + f"--{boundary}--\r\n".encode()
    status, out = http("POST", base + "/v2/deployments", raw=raw,
                       headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    if status != 200:
        die(f"deployment to {base} failed: HTTP {status} {out}")
    return out


def search(base: str, path: str, filt: dict | None = None, *, page: int = 100) -> list[dict]:
    """Every item of a v2 search endpoint (cursor paging)."""
    items, after = [], None
    while True:
        body = {"filter": filt or {}, "page": {"limit": page}}
        if after:
            body["page"]["after"] = after
        status, out = http("POST", base + path, body)
        if status != 200:
            die(f"{path} answered HTTP {status}: {out}")
        items += out.get("items", [])
        after = (out.get("page") or {}).get("endCursor")
        if not after or len(out.get("items", [])) < page:
            return items


def wait_until(label: str, predicate, *, seconds: int = 90, every: float = 1.5, log_calls: bool = False):
    """Elasticsearch trails the engine: poll until `predicate()` is truthy, or stop with the last value."""
    deadline = time.time() + seconds
    with (contextlib.nullcontext() if log_calls else quiet()):
        value = predicate()
        while not value and time.time() < deadline:
            time.sleep(every)
            value = predicate()
    if not value:
        die(f"gave up waiting for {label} after {seconds} s")
    return value


def pg(sql: str, *, role: str, database: str = "snapshot", expect_rows: bool = False) -> str:
    """Run SQL as `role` in `database` through the command named in LAB_PG_EXEC; the SQL goes over stdin."""
    direct = os.environ.get("LAB_PG_HOST", "")
    if direct:
        import pgwire
        host, _, port = direct.partition(":")
        started = time.time()
        shown = " ".join(sql.split())[:110]
        try:
            out = pgwire.query(host, int(port or 5432), role, database, sql)
        except (pgwire.PgError, OSError) as error:
            record("PG", "SQL", f"[{role}] {shown}", "error", int((time.time() - started) * 1000), None, str(error)[:300])
            die(f"postgres as {role} failed: {str(error)[:600]}")
        record("PG", "SQL", f"[{role}] {shown}", "ok", int((time.time() - started) * 1000), f"{len(sql)} characters of SQL", f"{len(out.splitlines())} row(s)")
        return out
    prefix = os.environ.get("LAB_PG_EXEC", "")
    if not prefix:
        die("neither LAB_PG_HOST nor LAB_PG_EXEC is set (no default on purpose)")
    cmd = shlex.split(prefix) + ["psql", "-U", role, "-d", database, "-v", "ON_ERROR_STOP=1", "-X", "-q", "-At"]
    started = time.time()
    done = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=180)
    shown = f"[{role}] " + " ".join(sql.split())[:110]
    if done.returncode != 0:
        record("PG", "SQL", shown, "error", int((time.time() - started) * 1000), None, done.stderr.strip()[:300])
        die(f"psql as {role} failed: {done.stderr.strip()[:600]}")
    record("PG", "SQL", shown, "ok", int((time.time() - started) * 1000), f"{len(sql)} characters of SQL", f"{len(done.stdout.splitlines())} row(s)")
    return done.stdout


def lit(value) -> str:
    """A PostgreSQL literal: text via dollar quoting with a random tag, JSON via the same, NULL for None."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True)
    tag = "q" + uuid.uuid4().hex[:8]
    return f"${tag}${value}${tag}$"
