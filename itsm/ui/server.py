"""`itsm watch`: the live view, served on this machine only (127.0.0.1) with the standard library.

The page polls `/api/state` about once a second. It reads the run's own files (`itsm.ui.feed`) and never writes to
ServiceNow or to `var/`. The instance address is used only to build record links; no credential is read.
"""
from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from itsm.ui import feed

PAGE = Path(__file__).with_name("page.html")
RUN_ID = re.compile(r"^\d{8}-\d{4,6}$")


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
            return self._send(404, b"not found", "text/plain")

        def log_message(self, *args):   # quiet: one line per poll would bury the terminal
            pass

    return Handler


def serve(port: int = 8765, var: Path = feed.VAR) -> None:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler(var, instance_url()))
    print(f"live view: http://127.0.0.1:{port}  (Ctrl+C to stop; reads var/, writes nothing)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
