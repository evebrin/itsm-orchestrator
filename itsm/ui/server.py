"""`itsm watch`: the live view, served on this machine only (127.0.0.1) with the standard library.

The page polls `/api/state` about once a second. It reads the run's own files (`itsm.ui.feed`). Its only writes
are two operator actions, each started as `python -m itsm operator ...` (`itsm.operator`: logged as a human request,
the agents decide), accepted only from the page itself (same origin, JSON). The server reads no credential; the
instance address is used only to build record links.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from itsm.ui import feed

PAGE = Path(__file__).with_name("page.html")
RUN_ID = re.compile(r"^\d{8}-\d{4,6}$")
CASES = ("planted-a", "planted-b", "planted-c", "planted-d", "decoy")
LIMITS = {"by": 80, "plan": 4000, "reason": 500}


def start_action(var: Path, body: dict) -> tuple[int, dict]:
    """Start `python -m itsm operator ...` for a request from the page. Validation of the case is the command's;
    here only the shape. Output goes to var/operator_<run>.log, which the page shows."""
    action, run, case = body.get("action"), str(body.get("run", "")), body.get("case")
    if action not in ("resubmit", "rollback") or not RUN_ID.match(run) or case not in CASES:
        return 400, {"error": "unknown action, run or case"}
    by, text = str(body.get("by", "")).strip(), str(body.get("plan" if action == "resubmit" else "reason", "")).strip()
    if not by or not text:
        return 400, {"error": "enter your name and the " + ("backout plan" if action == "resubmit" else "reason")}
    if len(by) > LIMITS["by"] or len(text) > LIMITS["plan" if action == "resubmit" else "reason"]:
        return 400, {"error": "too long"}
    cmd = [sys.executable, "-m", "itsm", "operator", action, "--run-id", run, "--case", case, "--by", by]
    if action == "rollback":
        cmd += ["--reason", text]
    log = (var / f"operator_{run}.log").open("a")
    log.write(f"\n--- {action} requested by {by}\n")
    log.flush()
    proc = subprocess.Popen(cmd, cwd=var.parent, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, text=True)
    proc.stdin.write(text if action == "resubmit" else "")
    proc.stdin.close()
    return 202, {"started": action, "log": f"operator_{run}.log"}


def instance_url() -> str:
    """SN_INSTANCE_URL for record links, or "" (links are then left out)."""
    try:
        from itsm.platform import settings

        return settings.load(required=("SN_INSTANCE_URL",)).instance
    except Exception:
        return ""


def handler(var: Path, links: str):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj) -> None:
            self._send(200, json.dumps(obj, default=str).encode(), "application/json")

        def do_GET(self):  # noqa: N802 (http.server's name)
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/runs":
                return self._json({"runs": feed.runs(var), "links": links})
            if u.path == "/api/state":
                rid = q.get("run", "")
                if not RUN_ID.match(rid):
                    return self._send(400, b'{"error": "bad run id"}', "application/json")
                at = float(q["at"]) if q.get("at") else None
                return self._json(feed.state(rid, at, var))
            if u.path == "/api/oplog":
                rid = q.get("run", "")
                p = var / f"operator_{rid}.log"
                tail = p.read_text().splitlines()[-12:] if RUN_ID.match(rid) and p.exists() else []
                return self._json({"lines": tail})
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):  # noqa: N802
            # only this page may ask: same origin, JSON body (a cross-site form cannot send either)
            origin = self.headers.get("Origin", "")
            own = {f"http://127.0.0.1:{self.server.server_address[1]}", f"http://localhost:{self.server.server_address[1]}"}
            if urlparse(self.path).path != "/api/action":
                return self._send(404, b"not found", "text/plain")
            if origin not in own or not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._send(403, b'{"error": "forbidden"}', "application/json")
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 20000)) or b"{}")
            except ValueError:
                return self._send(400, b'{"error": "bad json"}', "application/json")
            status, out = start_action(var, body)
            return self._send(status, json.dumps(out).encode(), "application/json")

        def log_message(self, *args):   # quiet: one line per poll would bury the terminal
            pass

    return Handler


def serve(port: int = 8765, var: Path = feed.VAR) -> None:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler(var, instance_url()))
    print(f"live view: http://127.0.0.1:{port}  (Ctrl+C to stop; reads var/; its two operator actions start "
          "`itsm operator`, logged as human requests)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
