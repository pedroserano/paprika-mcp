"""Incremental backup of everything the Paprika sync API exposes, so the data survives
Paprika's servers going away.

Layout under BACKUP_DIR:
  recipes/<uid>.json      one file per recipe, exactly as Paprika returned it
  photos/<uid>.<ext>      the recipe photo, if any
  collections/<name>.json categories, groceries, grocery lists/aisles/ingredients, pantry, bookmarks,
                          menus, menu items, meals, meal types, cookbooks, status
  snapshots/              dated gzip copies of a collection whenever it changes (last 60 kept)
  index.json              uid -> {hash, name, photo, remote, ...}

Paprika's status call gives a change counter per collection; a collection (or the recipe list) whose
counter has not moved since the last good backup is skipped, with a full re-check at least weekly.

Rules: calls to Paprika are one at a time (paprika.CALL_GATE) and paced; only recipes whose
hash changed are downloaded again; nothing is ever deleted from the backup, so a recipe removed
from Paprika (or an empty/short answer from its servers) can never wipe what is stored.
Credentials go only to paprikaapp.com (photo downloads carry none) and are never logged.

CLI (inside the container):
  python -m app.backup verify
  python -m app.backup export-zip   /data/backup/export.zip          (plain JSON + photos)
  python -m app.backup export-paprika /data/backup/all.paprikarecipes (import file for the Paprika app)
"""
from __future__ import annotations

import base64
import collections
import gzip
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import paprika
from .paprika import BASE_URL, CALL_GATE, PaprikaError, PaprikaHTTP, PaprikaNetwork

log = logging.getLogger("backup")
# Names come from Paprika's own status call. "status" is saved from that same call.
COLLECTIONS = ["categories", "groceries", "grocerylists", "groceryaisles", "groceryingredients", "pantry",
               "pantrylocations", "bookmarks", "menus", "menuitems", "meals", "mealtypes", "cookbooks", "status"]
UID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{5,120}$")
PHOTO_MAX = 30 * 1024 * 1024
KEEP_SNAPSHOTS = 60
RETRY_DELAYS = (30, 60, 120, 240)
_EXT = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp",
        "image/gif": ".gif", "image/heic": ".heic"}


def _atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=1).encode()


def _retry(fn, what, sleep, delays=RETRY_DELAYS):
    """Rate limits (429), server errors and network blips are retried with backoff."""
    for i in range(len(delays) + 1):
        try:
            return fn()
        except (PaprikaHTTP, PaprikaNetwork) as e:
            code = getattr(e, "code", None)
            transient = isinstance(e, PaprikaNetwork) or code in (429, 500, 502, 503, 504)
            if not transient or i == len(delays):
                raise
            wait = getattr(e, "retry_after", None) or delays[i]
            log.warning("%s; waiting %ss before retry %d", e, int(wait), i + 1)
            sleep(wait)


class Backup:
    def __init__(self, root, email, password, base_url=BASE_URL, pause=1.0, sleep=time.sleep):
        self.root = Path(root)
        self.email, self.password, self.base = email, password, base_url
        self.pause, self.sleep = pause, sleep
        self._basic = "Basic " + base64.b64encode(f"{email}:{password}".encode()).decode()
        self._lock = threading.Lock()
        self.running = False
        self.progress = {}
        self.last = None

    # ---- Paprika calls ---------------------------------------------------
    def _get(self, path: str, what: str):
        def once():
            req = urllib.request.Request(f"{self.base}{path}",
                                         headers={"Authorization": self._basic, "Accept-Encoding": "gzip"})
            body = paprika._call(req, what)
            return body["result"] if isinstance(body, dict) and "result" in body else body
        out = _retry(once, what, self.sleep)
        self.sleep(self.pause)
        return out

    def _photo(self, url: str):
        """Download a photo (no credentials). Returns (bytes, ext) or raises PaprikaError."""
        if not (url.startswith("https://") or (self.base.startswith("http://") and url.startswith("http://"))):
            raise PaprikaError("photo url is not https")  # plain http only against a local test server

        def once():
            try:
                with CALL_GATE, urllib.request.urlopen(url, timeout=paprika.TIMEOUT) as r:
                    data = r.read(PHOTO_MAX + 1)
                    ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            except urllib.error.HTTPError as e:
                raise PaprikaHTTP("photo", e.code) from None
            except urllib.error.URLError as e:
                raise PaprikaNetwork(f"photo: network error ({e.reason})") from None
            if len(data) > PHOTO_MAX:
                raise PaprikaError("photo is larger than 30 MB")
            return data, _EXT.get(ctype, ".bin")
        out = _retry(once, "photo", self.sleep)
        self.sleep(self.pause)
        return out

    # ---- storage -----------------------------------------------------------
    def _index(self) -> dict:
        p = self.root / "index.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
        return {"recipes": {}}

    def _save_index(self, idx: dict):
        _atomic(self.root / "index.json", _json_bytes(idx))

    def _save_collection(self, name: str, data, warnings: list):
        path = self.root / "collections" / f"{name}.json"
        new = _json_bytes(data)
        if name == "status":  # counters change daily; no snapshots of them
            _atomic(path, new)
            return "updated"
        if path.exists():
            old_bytes = path.read_bytes()
            if old_bytes == new:
                return "unchanged"
            old = json.loads(old_bytes)
            if isinstance(data, list) and not data and isinstance(old, list) and old:
                warnings.append(f"{name}: Paprika returned an empty list; kept the stored copy")
                return "kept"
            snap = self.root / "snapshots" / f"{name}-{datetime.now(timezone.utc):%Y-%m-%dT%H%M%S}.json.gz"
            _atomic(snap, gzip.compress(old_bytes))
            olds = sorted((self.root / "snapshots").glob(f"{name}-*.json.gz"))
            for extra in olds[:-KEEP_SNAPSHOTS]:
                extra.unlink()
        _atomic(path, new)
        return "updated"

    # ---- the run -----------------------------------------------------------
    def run(self, force: bool = False) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "errors": ["a backup is already running"]}
        self.running, started = True, time.time()
        res = {"ok": False, "errors": [], "warnings": [], "recipes_total": 0, "recipes_new": 0,
               "recipes_updated": 0, "recipes_unchanged": 0, "recipes_removed_remote": 0,
               "photos_new": 0, "collections": {}}
        try:
            if not self.email or not self.password:
                raise PaprikaError("PAPRIKA_EMAIL / PAPRIKA_PASSWORD not set")
            self._run(res, force)
        except PaprikaError as e:
            res["errors"].append(str(e))
        except Exception as e:  # loud, no secrets: only type and message
            res["errors"].append(f"unexpected {type(e).__name__}: {e}")
        finally:
            res["ok"] = not res["errors"]
            res["seconds"] = round(time.time() - started)
            res["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.last, self.running = res, False
            self._lock.release()
        (log.info if res["ok"] else log.error)("backup %s: %s", "ok" if res["ok"] else "FAILED",
                                               json.dumps(res)[:2000])
        return res

    def _run(self, res: dict, force: bool = False):
        idx = self._index()
        recipes = idx.setdefault("recipes", {})
        counters = None
        try:
            status = self._get("/api/v1/sync/status/", "status")
            if isinstance(status, dict):
                counters = {k: v for k, v in status.items() if isinstance(v, int)}
            else:
                res["warnings"].append("status: unexpected shape; backing up everything")
        except PaprikaHTTP as e:
            if e.code in (401, 403):
                raise PaprikaError(f"{e}; stopping (credentials rejected)") from None
            res["warnings"].append(f"status unavailable ({e}); backing up everything")
            status = None
        prev = idx.get("counters", {})
        full = (force or not counters or not prev
                or time.time() - idx.get("last_full_at", 0) > paprika.FULL_CHECK_SECONDS)
        res["full_check"] = full

        def unchanged(*keys):
            return not full and all(counters.get(k) is not None and counters.get(k) == prev.get(k) for k in keys)

        if unchanged("recipes", "photos") and recipes:
            res["recipes_total"] = res["recipes_unchanged"] = len(recipes)
            res["recipes_list"] = "skipped (no change)"
            return self._finish(idx, res, counters, full, status)
        remote = self._get("/api/v1/sync/recipes/", "recipes list")
        if not isinstance(remote, list):
            raise PaprikaError(f"recipes list: expected a list, got {type(remote).__name__} (API shape changed?)")
        if not remote and recipes:
            raise PaprikaError("recipes list came back empty but the backup holds "
                               f"{len(recipes)} recipes; refusing to mark them removed")
        remote_map = {}
        for item in remote:
            uid = item.get("uid") if isinstance(item, dict) else None
            if not isinstance(uid, str) or not UID_RE.match(uid):
                res["errors"].append(f"recipes list: skipped an entry with an unusable uid ({uid!r})")
                continue
            remote_map[uid] = item.get("hash")
        todo = [u for u, h in remote_map.items()
                if u not in recipes or recipes[u].get("hash") != h
                or not (self.root / "recipes" / f"{u}.json").exists()]
        res["recipes_total"] = len(remote_map)
        res["recipes_unchanged"] = len(remote_map) - len(todo)
        self.progress = {"phase": "recipes", "done": 0, "todo": len(todo)}
        for n, uid in enumerate(todo, 1):
            try:
                rec = self._get(f"/api/v1/sync/recipe/{uid}/", f"recipe {uid}")
                if not isinstance(rec, dict) or rec.get("uid") not in (None, uid):
                    raise PaprikaError(f"recipe {uid}: unexpected response shape")
                is_new = uid not in recipes
                entry = recipes.get(uid, {})
                _atomic(self.root / "recipes" / f"{uid}.json", _json_bytes(rec))
                photo = self._store_photo(uid, rec, entry, res)
                recipes[uid] = {"hash": remote_map[uid], "name": rec.get("name"), "photo": photo,
                                "photo_hash": rec.get("photo_hash"), "remote": True,
                                "stored_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                res["recipes_new" if is_new else "recipes_updated"] += 1
            except PaprikaHTTP as e:
                if e.code in (401, 403):
                    self._save_index(idx)
                    raise PaprikaError(f"{e}; stopping (credentials rejected)") from None
                res["errors"].append(str(e))
            except PaprikaError as e:
                res["errors"].append(str(e))
            self.progress["done"] = n
            if n % 20 == 0:
                self._save_index(idx)  # resumable: a restart only repeats the last few
        for uid, ent in recipes.items():  # keep removed recipes, just mark them
            gone = uid not in remote_map
            if gone and ent.get("remote", True):
                res["recipes_removed_remote"] += 1
                ent["missing_since"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            ent["remote"] = not gone
        self._save_index(idx)
        self._finish(idx, res, counters, full, status, unchanged)

    def _finish(self, idx, res, counters, full, status, unchanged=None):
        """Collections, then record the counters so the next run can skip what has not changed."""
        if unchanged is None:
            def unchanged(*keys):
                prev = idx.get("counters", {})
                return not full and all(counters.get(k) is not None and counters.get(k) == prev.get(k) for k in keys)
        self.progress = {"phase": "collections", "done": 0, "todo": len(COLLECTIONS)}
        for name in COLLECTIONS:
            try:
                if name == "status":
                    if status is not None:
                        res["collections"][name] = self._save_collection(name, status, res["warnings"])
                    continue
                if unchanged(name):
                    res["collections"][name] = "skipped (no change)"
                    continue
                data = self._get(f"/api/v1/sync/{name}/", name)
                res["collections"][name] = self._save_collection(name, data, res["warnings"])
            except PaprikaHTTP as e:
                if e.code == 404:
                    res["warnings"].append(f"{name}: not available (HTTP 404)")
                elif e.code in (401, 403):
                    raise PaprikaError(f"{e}; stopping (credentials rejected)") from None
                else:
                    res["errors"].append(str(e))
            except PaprikaError as e:
                res["errors"].append(str(e))
            self.progress["done"] += 1
        self.progress = {}
        if not res["errors"] and counters:  # only a clean run lets the next one skip things
            idx["counters"] = counters
            if full:
                idx["last_full_at"] = time.time()
        self._save_index(idx)

    def _store_photo(self, uid: str, rec: dict, entry: dict, res: dict):
        url = rec.get("photo_url")
        if not url:
            return None
        have = entry.get("photo")
        if have and entry.get("photo_hash") == rec.get("photo_hash") and (self.root / have).exists():
            return have
        try:
            data, ext = self._photo(url)
        except PaprikaError as e:
            res["warnings"].append(f"photo for {uid}: {e}")
            return have if have and (self.root / have).exists() else None
        rel = f"photos/{uid}{ext}"
        _atomic(self.root / rel, data)
        res["photos_new"] += 1
        return rel

    # ---- status ----------------------------------------------------------
    def start(self, force: bool = False) -> bool:
        """Run in the background (a first backup takes a while). False if one is running."""
        if self.running:
            return False
        threading.Thread(target=self.run, args=(force,), daemon=True).start()
        return True

    def status(self) -> dict:
        idx = self._index()
        rec = idx.get("recipes", {})
        return {"running": self.running, "progress": self.progress, "last": self.last,
                "stored": {"recipes": len(rec), "photos": sum(1 for r in rec.values() if r.get("photo")),
                           "removed_from_paprika": sum(1 for r in rec.values() if not r.get("remote", True))}}


# ---- verification and export (work from the stored files only, no network) ---------------
def verify(root) -> dict:
    root = Path(root)
    idx = json.loads((root / "index.json").read_text(encoding="utf-8")) if (root / "index.json").exists() else {"recipes": {}}
    bad, missing_photo = [], []
    for uid, ent in idx["recipes"].items():
        f = root / "recipes" / f"{uid}.json"
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(rec, dict) or not rec.get("name"):
                bad.append(uid)
        except (OSError, ValueError):
            bad.append(uid)
        if ent.get("photo") and not (root / ent["photo"]).exists():
            missing_photo.append(uid)
    colls = sorted(p.stem for p in (root / "collections").glob("*.json")) if (root / "collections").exists() else []
    return {"ok": not bad and not missing_photo, "recipes": len(idx["recipes"]), "unreadable_recipes": bad,
            "missing_photos": missing_photo, "collections": colls}


def _safe(name: str) -> str:
    return re.sub(r"[^\w .,'&()-]+", "_", name or "recipe").strip()[:80] or "recipe"


def export_zip(root, out) -> int:
    """Plain, tool-independent export: recipes as JSON, photos, collections, index."""
    root, n = Path(root), 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for sub in ("recipes", "photos", "collections"):
            for f in sorted((root / sub).glob("*")) if (root / sub).exists() else []:
                z.write(f, f"{sub}/{f.name}")
                n += sub == "recipes"
        if (root / "index.json").exists():
            z.write(root / "index.json", "index.json")
    return n


def export_paprika(root, out) -> int:
    """A .paprikarecipes archive: a zip with one gzipped-JSON .paprikarecipe per recipe, photo
    embedded as base64 `photo_data`. UNVERIFIED against the Paprika app: test an import of a
    small subset before relying on it."""
    root = Path(root)
    idx = json.loads((root / "index.json").read_text(encoding="utf-8"))
    used, n = collections.Counter(), 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for uid, ent in sorted(idx["recipes"].items()):
            f = root / "recipes" / f"{uid}.json"
            if not f.exists():
                continue
            rec = json.loads(f.read_text(encoding="utf-8"))
            if ent.get("photo") and (root / ent["photo"]).exists():
                rec["photo_data"] = base64.b64encode((root / ent["photo"]).read_bytes()).decode()
            base = _safe(rec.get("name"))
            used[base] += 1
            name = base if used[base] == 1 else f"{base} ({used[base]})"
            z.writestr(f"{name}.paprikarecipe", gzip.compress(json.dumps(rec, ensure_ascii=False).encode()))
            n += 1
    return n


def _cli(argv):
    root = Path(os.environ.get("BACKUP_DIR", "/data/backup"))
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "verify":
        r = verify(root)
        print(json.dumps(r, indent=1))
        return 0 if r["ok"] else 1
    if cmd in ("export-zip", "export-paprika") and len(argv) > 2:
        n = (export_zip if cmd == "export-zip" else export_paprika)(root, argv[2])
        print(f"wrote {argv[2]} ({n} recipes)")
        return 0
    print(__doc__.split("CLI", 1)[1])
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
