"""HTTP layer (stdlib http.server). Everything except GET / needs Bearer API_TOKEN."""
from __future__ import annotations

import hmac
import json
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .daytext import build_entry

DASH = (Path(__file__).parent / "dashboard.html").read_bytes()
DAY_RE = re.compile(r"^/api/day(?:/(\d{4}-\d{2}-\d{2}))?/?$")


def make_server(host, port, store, api_token, sync_fn, tz="America/New_York", backup=None):
    class H(BaseHTTPRequestHandler):
        server_version = "MealLog"

        def log_message(self, fmt, *a):  # no auth headers/paths with secrets are logged
            print("%s %s" % (self.address_string(), fmt % a), flush=True)

        def _send(self, code, obj=None, raw=None, ctype="application/json"):
            body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authed(self):
            got = self.headers.get("Authorization", "")
            ok = got.startswith("Bearer ") and hmac.compare_digest(got[7:].encode(), api_token.encode())
            if not ok:
                self._send(401, {"error": "missing or invalid bearer token"})
            return ok

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/":
                return self._send(200, raw=DASH, ctype="text/html")
            if not self._authed():
                return
            m = DAY_RE.match(path)
            if m:
                d = m.group(1) or datetime.now(ZoneInfo(tz)).date().isoformat()
                try:
                    datetime.fromisoformat(d)
                except ValueError:
                    return self._send(400, {"error": f"invalid date {d}"})
                meals = store.meals_for(d)
                if not meals:
                    return self._send(404, {"error": f"no meals recorded for {d}", "date": d})
                return self._send(200, build_entry(d, meals, tz))
            if path == "/api/stats":
                return self._send(200, store.stats())
            if path == "/api/backup/status":
                if backup is None:
                    return self._send(404, {"error": "backup is turned off"})
                return self._send(200, backup.status())
            self._send(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            if path == "/api/backup":
                if not self._authed():
                    return
                if backup is None:
                    return self._send(404, {"error": "backup is turned off"})
                started = backup.start("force=1" in (urlparse(self.path).query or "").split("&"))
                return self._send(202 if started else 409,
                                  {"started": started, "running": True} if started
                                  else {"started": False, "errors": ["a backup is already running"]})
            if path != "/api/sync":
                return self._send(404, {"error": "not found"})
            if not self._authed():
                return
            force = "force=1" in (urlparse(self.path).query or "").split("&")
            res = sync_fn(force=True) if force else sync_fn()
            code = 409 if res.get("busy") else (200 if res.get("ok") else 502)
            self._send(code, res)

    return ThreadingHTTPServer((host, port), H)
