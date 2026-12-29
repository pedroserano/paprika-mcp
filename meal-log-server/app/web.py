"""HTTP layer (stdlib http.server). Everything except GET / needs Bearer API_TOKEN."""
from __future__ import annotations

import hmac
import json
import re
import tempfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from . import backup as bkmod
from .daytext import build_entry
from .paprika import PaprikaError

DASH = (Path(__file__).parent / "dashboard.html").read_bytes()
BK_RE = re.compile(r"^/api/backups/([^/]+)(?:/(export|verify|restore-db))?/?$")
DAY_RE = re.compile(r"^/api/day(?:/(\d{4}-\d{2}-\d{2}))?/?$")


def make_server(host, port, store, api_token, sync_fn, tz="America/New_York", backup=None, garden=None):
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
            if path in ("/api/garden", "/api/garden/pantry"):
                return self._garden(path, {})
            if path == "/api/stats":
                return self._send(200, store.stats())
            if path == "/api/backup/status":
                if backup is None:
                    return self._send(404, {"error": "backup is turned off"})
                return self._send(200, backup.status())
            m = BK_RE.match(path)
            if m and m.group(2) in ("export", "verify"):
                if backup is None:
                    return self._send(404, {"error": "backup is turned off"})
                try:
                    if m.group(2) == "verify":
                        bkmod.load_manifest(backup.root, m.group(1))
                        return self._send(200, bkmod.verify(backup.root, m.group(1)))
                    return self._export(m.group(1), parse_qs(urlparse(self.path).query).get("format", ["paprika"])[0])
                except bkmod.NotFound as e:
                    return self._send(404, {"error": str(e)})
            self._send(404, {"error": "not found"})

        def _garden(self, path, body):
            if garden is None:
                return self._send(404, {"error": "garden is turned off"})
            def pantry_args():
                return {k: body.get(k) for k in ("crop", "qty", "unit", "on", "item", "expires")}
            routes = {
                "/api/garden": garden.overview,
                "/api/garden/pantry": garden.pantry,
                "/api/garden/plant": lambda: garden.plant(body.get("slot"), body.get("crop"), body.get("on"), body.get("notes")),
                "/api/garden/clear": lambda: garden.clear(body.get("slot"), body.get("on")),
                "/api/garden/harvest": lambda: garden.add_harvest(body.get("crop"), body.get("qty"), body.get("unit"),
                                                                   body.get("on"), body.get("slot")),
                "/api/garden/harvest/delete": lambda: garden.delete_harvest(body.get("id")),
                "/api/garden/pantry/preview": lambda: garden.pantry_change(**pantry_args())[0],
                "/api/garden/pantry/add": lambda: garden.pantry_add(**pantry_args()),
                "/api/garden/pantry/used": lambda: garden.pantry_used(body.get("uid")),
                "/api/garden/ping-test": lambda: (garden.send("Test ping from your garden page."), {"ok": True})[1],
            }
            if path not in routes:
                return self._send(404, {"error": "not found"})
            try:
                if path == "/api/garden/ping-test" and not garden.ntfy_url:
                    raise ValueError("set NTFY_URL first")
                return self._send(200, routes[path]())
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            except PaprikaError as e:
                return self._send(502, {"error": str(e)})
            except OSError as e:
                return self._send(502, {"error": f"network error ({type(e).__name__})"})

        def _export(self, bid, fmt):
            if fmt not in ("paprika", "zip"):
                return self._send(400, {"error": "format must be paprika or zip"})
            bkmod.load_manifest(backup.root, bid)
            with tempfile.NamedTemporaryFile(suffix=".zip") as tmp:
                n = (bkmod.export_paprika if fmt == "paprika" else bkmod.export_zip)(backup.root, bid, tmp.name)
                size = Path(tmp.name).stat().st_size
                fname = f"paprika-{bid}.paprikarecipes" if fmt == "paprika" else f"paprika-backup-{bid}.zip"
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("X-Recipe-Count", str(n))
                self.end_headers()
                with open(tmp.name, "rb") as f:
                    while chunk := f.read(1 << 20):
                        self.wfile.write(chunk)

        def do_DELETE(self):
            m = BK_RE.match(urlparse(self.path).path)
            if not self._authed():
                return
            if not m or m.group(2):
                return self._send(404, {"error": "not found"})
            if backup is None:
                return self._send(404, {"error": "backup is turned off"})
            try:
                self._send(200, backup.delete(m.group(1)))
            except bkmod.NotFound as e:
                self._send(404, {"error": str(e)})
            except RuntimeError as e:
                self._send(409, {"error": str(e)})

        def do_POST(self):
            path = urlparse(self.path).path
            if path.startswith("/api/garden/"):
                if not self._authed():
                    return
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if not 0 <= n <= 10000:
                        raise ValueError
                    body = json.loads(self.rfile.read(n) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError
                except ValueError:
                    return self._send(400, {"error": "expected a small JSON object"})
                return self._garden(path, body)
            if path == "/api/backup":
                if not self._authed():
                    return
                if backup is None:
                    return self._send(404, {"error": "backup is turned off"})
                started = backup.start("force=1" in (urlparse(self.path).query or "").split("&"))
                return self._send(202 if started else 409,
                                  {"started": started, "running": True} if started
                                  else {"started": False, "errors": ["a backup is already running"]})
            m = BK_RE.match(path)
            if m and m.group(2) == "restore-db":
                if not self._authed():
                    return
                if backup is None:
                    return self._send(404, {"error": "backup is turned off"})
                try:
                    return self._send(200, backup.restore_db(m.group(1)))
                except bkmod.NotFound as e:
                    return self._send(404, {"error": str(e)})
                except (RuntimeError, ValueError) as e:
                    return self._send(409, {"error": str(e)})
            if path != "/api/sync":
                return self._send(404, {"error": "not found"})
            if not self._authed():
                return
            force = "force=1" in (urlparse(self.path).query or "").split("&")
            res = sync_fn(force=True) if force else sync_fn()
            code = 409 if res.get("busy") else (200 if res.get("ok") else 502)
            self._send(code, res)

    return ThreadingHTTPServer((host, port), H)
