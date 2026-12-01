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
from . import restore as restmod
from .daytext import build_entry
from .store import clean_uid, link_key

DASH = (Path(__file__).parent / "dashboard.html").read_bytes()
BK_RE = re.compile(r"^/api/backups/([^/]+)(?:/(export|verify|restore-db|restore-paprika))?/?$")
DAY_RE = re.compile(r"^/api/day(?:/(\d{4}-\d{2}-\d{2}))?/?$")


_NAMES = {}


def recipe_names(backup) -> dict:
    """link_key(recipe title) -> uid, from the backup's saved recipes (current ones only). When several
    recipes share a title the best one wins: not in the trash, then rated highest, then with a photo,
    then newest. Cached until state.json changes."""
    if backup is None:
        return {}
    p = Path(backup.root) / "state.json"
    try:
        stamp = p.stat().st_mtime_ns
    except OSError:
        return {}
    if _NAMES.get("stamp") != stamp:
        groups = {}
        for uid, r in (bkmod._read_state(backup.root).get("recipes") or {}).items():
            n = link_key(r.get("name") or "")
            if n and r.get("remote", True):
                groups.setdefault(n, []).append((uid, r))
        out = {}
        for n, g in groups.items():
            if len(g) == 1:
                out[n] = g[0][0]
                continue

            def rank(item):
                uid, r = item
                try:
                    rec = json.loads(bkmod.read_object(backup.root, r["obj"]))
                except (bkmod.NotFound, ValueError, KeyError):
                    rec = {}
                return (not rec.get("in_trash"), rec.get("rating") or 0, bool(r.get("photo_obj")),
                        str(rec.get("created") or ""), uid)
            out[n] = max(g, key=rank)[0]
        _NAMES.update(stamp=stamp, map=out)
    return _NAMES["map"]


def _skey(name: str) -> str:
    """Looser than link_key, for searching: punctuation (apostrophes, quotes, slashes) is ignored."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", link_key(name))).strip()


def recipe_search(backup, q: str, limit: int = 20) -> list:
    """Recipes in the backup matching q (current recipes only), best first: titles containing every word,
    else the closest titles that share at least half the words."""
    import difflib
    qk = _skey(q)
    words = qk.split(" ") if qk else []
    if not words or backup is None:
        return []
    cands = []
    for uid, r in (bkmod._read_state(backup.root).get("recipes") or {}).items():
        t = _skey(r.get("name") or "")
        if r.get("remote", True) and t:
            cands.append((t, r.get("name"), uid))
    full = [(0 if t == qk else 1, len(t), n, u) for t, n, u in cands if all(w in t for w in words)]
    if full:
        full.sort()
        return [{"uid": u, "name": n} for _, _, n, u in full[:limit]]
    part = []
    for t, n, u in cands:
        share = sum(1 for w in words if w in t) / len(words)
        if share >= 0.5:
            part.append((-(share + difflib.SequenceMatcher(None, qk, t).ratio()), n, u))
    part.sort()
    return [{"uid": u, "name": n} for _, n, u in part[:limit]]


def fill_uids(items, names, key="name"):
    for it in items or []:
        if isinstance(it, dict) and key in it:
            it["uid"] = clean_uid(it.get("uid")) or names.get(link_key(it[key] or ""))
    return items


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
            if path == "/api/recipes":
                return self._send(200, {"recipes": recipe_search(backup, parse_qs(urlparse(self.path).query).get("q", [""])[0])})
            if path == "/api/insights":
                return self._send(200, store.insights({**recipe_names(backup), **store.links()}))
            if path == "/api/search":
                res = store.search(parse_qs(urlparse(self.path).query).get("q", [""])[0])
                fill_uids(res.get("dishes"), {**recipe_names(backup), **store.links()})
                return self._send(200, res)
            if path == "/api/stats":
                st, nmap = store.stats(), {**recipe_names(backup), **store.links()}
                for k in ("top_dishes", "lapsed", "recent", "new_dishes"):
                    fill_uids(st.get(k), nmap)
                return self._send(200, st)
            if path == "/api/restore/status":
                return self._send(200, restmod.status())
            if path == "/api/backup/status":
                if backup is None:
                    return self._send(404, {"error": "backup is turned off"})
                return self._send(200, backup.status())
            m = BK_RE.match(path)
            if m and m.group(2) == "restore-paprika":
                return self._restore_paprika(m.group(1), False)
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

        def _restore_paprika(self, bid, apply):
            if backup is None:
                return self._send(404, {"error": "backup is turned off"})
            q = parse_qs(urlparse(self.path).query)
            inc = q.get("include_deleted", ["0"])[0] == "1"
            only = None
            if "only" in q:
                only = {x for x in q["only"][0].split(",") if x in restmod.ORDER}
            try:
                if apply:
                    conf = int(q["confirm"][0]) if "confirm" in q else None
                    res = restmod.start(backup, bid, conf, inc, only, after=lambda: sync_fn(force=True))
                    return self._send(202, res)
                return self._send(200, restmod.preview(backup, bid, inc, only))
            except bkmod.NotFound as e:
                return self._send(404, {"error": str(e)})
            except (RuntimeError, ValueError) as e:
                return self._send(409, {"error": str(e)})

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
            if path == "/api/ignore":
                if not self._authed():
                    return
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
                    dish, flag = str(body.get("dish") or "").strip()[:200], body.get("ignore", True) is not False
                    if not dish:
                        raise ValueError
                except (ValueError, TypeError):
                    return self._send(400, {"error": "send JSON {dish, ignore}"})
                return self._send(200, {"dish": dish, "ignored": flag, "changed": store.set_ignored(dish, flag)})
            if path == "/api/links":
                if not self._authed():
                    return
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
                    dish, uid = str(body.get("dish") or "").strip()[:200], str(body.get("uid") or "")
                except (ValueError, TypeError):
                    return self._send(400, {"error": "send JSON {dish, uid}"})
                known = (bkmod._read_state(backup.root).get("recipes") or {}) if backup is not None else {}
                if not dish or uid not in known:
                    return self._send(400, {"error": "unknown dish or recipe"})
                return self._send(200, {"linked": True, "rows_updated": store.set_link(dish, uid)})
            if path == "/api/backup/cancel":
                if not self._authed():
                    return
                if backup is None:
                    return self._send(404, {"error": "backup is turned off"})
                if backup.cancel():
                    return self._send(200, {"stopping": True})
                return self._send(409, {"error": "no backup is running"})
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
            if m and m.group(2) == "restore-paprika":
                if not self._authed():
                    return
                return self._restore_paprika(m.group(1), True)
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
