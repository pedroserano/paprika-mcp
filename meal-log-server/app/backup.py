"""Restore points for everything the Paprika sync API exposes, so the data survives Paprika's
servers going away.

Layout under BACKUP_DIR:
  objects/ab/<sha256>        every distinct file once: recipe JSON, photos, collection lists, meal-log DB copy
  backups/<id>/manifest.json one restore point = a list of which objects make it up (id = UTC time)
  state.json                 working state: latest recipe hashes, change counters, last full check
  pre-restore/               automatic safety copies of the meal-log DB, taken just before a restore

A restore point is created after every complete run in which something changed (recipes, lists,
or the meal-log database). Unchanged files are shared between points, so 30 points cost little more
than one. Deleting a point removes only objects no other point (and not the working state) uses.

Paprika's status call gives a change counter per collection; a collection (or the recipe list) whose
counter has not moved since the last good backup is skipped, with a full re-check at least weekly.

Rules: calls to Paprika are one at a time (paprika.CALL_GATE) and paced; only recipes whose hash
changed are downloaded again; the working state never forgets a recipe, so one removed from Paprika
(or an empty/short answer from its servers) can never wipe what is stored. Credentials go only to
paprikaapp.com (photo downloads carry none) and are never logged. Nothing here writes to Paprika.

CLI (inside the container):
  python -m app.backup list
  python -m app.backup verify [id]
  python -m app.backup photos                 (why photos are or are not stored; counts only)
  python -m app.backup export-zip     <out.zip> [id]       (plain JSON + photos + lists + DB copy)
  python -m app.backup export-paprika <out.paprikarecipes> [id]   (import file for the Paprika app)
"""
from __future__ import annotations

import base64
import collections
import gzip
import http.client
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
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
ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{6}Z(?:-\d{1,3})?$")
PHOTO_MAX = 30 * 1024 * 1024
PHOTO_TIMEOUT = 30       # a photo that has not arrived in 30 s is given up on (and retried a week later)
HTTPS_PROBE_TIMEOUT = 10  # the https try for an http photo address must not stall the whole run
PHOTO_RETRY_DELAYS = (5, 15)
RETRY_DELAYS = (30, 60, 120, 240)
DEFAULT_KEEP = 30
_EXT = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp",
        "image/gif": ".gif", "image/heic": ".heic"}


class Cancelled(Exception):
    """The person pressed Stop: unwind, keep everything downloaded so far."""


class NotFound(Exception):
    pass


def _atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=1).encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _photo_urls(url: str, local: bool) -> list:
    """Addresses to try for a photo, best first: https if offered; for http, https then the original."""
    if url.startswith("https://"):
        return [url]
    if url.startswith("http://"):
        return [url] if local else ["https://" + url[len("http://"):], url]
    return []


def _public_host(host: str) -> bool:
    """False for localhost and private/link-local/reserved addresses (so a photo link cannot point inside the LAN)."""
    import ipaddress
    import socket
    if not host:
        return False
    try:
        addrs = {i[4][0] for i in socket.getaddrinfo(host, None)}
    except OSError:
        return True  # cannot resolve: the download itself will fail and be reported
    return bool(addrs) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs)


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


# ---- object store and manifests (no network) -----------------------------------------------
def _obj_path(root: Path, sha: str) -> Path:
    return root / "objects" / sha[:2] / sha


def put_object(root: Path, data: bytes) -> str:
    sha = _sha(data)
    p = _obj_path(root, sha)
    if not p.exists():
        _atomic(p, data)
    return sha


def read_object(root: Path, sha: str) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
        raise NotFound(f"bad object id {sha!r}")
    try:
        return _obj_path(root, sha).read_bytes()
    except OSError:
        raise NotFound(f"object {sha[:12]} is missing") from None


def manifest_ids(root) -> list:
    d = Path(root) / "backups"
    return sorted((p.name for p in d.iterdir() if ID_RE.match(p.name) and (p / "manifest.json").exists()),
                  reverse=True) if d.exists() else []


def load_manifest(root, bid) -> dict:
    if not ID_RE.match(bid or ""):
        raise NotFound("not a valid backup id")
    p = Path(root) / "backups" / bid / "manifest.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise NotFound(f"backup {bid} not found") from None


def manifest_objects(m: dict) -> set:
    out = set(m.get("collections", {}).values())
    for r in m.get("recipes", {}).values():
        out.add(r.get("obj"))
        if r.get("photo_obj"):
            out.add(r["photo_obj"])
    if m.get("db"):
        out.add(m["db"]["obj"])
    out.discard(None)
    return out


def _state_objects(st: dict) -> set:
    out = set(st.get("collections", {}).values())
    for r in st.get("recipes", {}).values():
        out.add(r.get("obj"))
        if r.get("photo_obj"):
            out.add(r["photo_obj"])
    out.discard(None)
    return out


def _size(root, sha) -> int:
    try:
        return _obj_path(Path(root), sha).stat().st_size
    except OSError:
        return 0


def list_backups(root) -> list:
    """Newest first. size = everything the point references; freed = what deleting it would free."""
    root = Path(root)
    ms = {i: load_manifest(root, i) for i in manifest_ids(root)}
    refs = collections.Counter()
    for m in ms.values():
        refs.update(manifest_objects(m))
    keep_state = _state_objects(_read_state(root))
    out = []
    for i, m in ms.items():
        objs = manifest_objects(m)
        out.append({"id": i, "created": m.get("created"), "source": m.get("source"),
                    "recipes": len(m.get("recipes", {})), "photos": sum(1 for r in m["recipes"].values() if r.get("photo_obj")),
                    "collections": len(m.get("collections", {})), "has_db": bool(m.get("db")),
                    "size": sum(_size(root, o) for o in objs),
                    "freed": sum(_size(root, o) for o in objs if refs[o] == 1 and o not in keep_state)})
    return out


def _read_state(root: Path) -> dict:
    p = Path(root) / "state.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"recipes": {}, "collections": {}}


def gc(root) -> int:
    """Remove objects used by no restore point and not by the working state. Returns bytes freed."""
    root = Path(root)
    live = _state_objects(_read_state(root))
    for i in manifest_ids(root):
        live |= manifest_objects(load_manifest(root, i))
    freed = 0
    for f in (root / "objects").glob("*/*") if (root / "objects").exists() else []:
        if f.name not in live and not f.name.endswith(".tmp"):
            freed += f.stat().st_size
            f.unlink()
    return freed


def verify(root, bid=None) -> dict:
    """Re-read every object of a restore point (default: newest) and check its checksum."""
    root = Path(root)
    bid = bid or (manifest_ids(root) or [None])[0]
    if not bid:
        return {"ok": False, "id": None, "errors": ["there are no backups yet"]}
    m = load_manifest(root, bid)
    errors, n, photo_missing = [], 0, 0
    any_photo = any(r.get("photo_obj") for r in m.get("recipes", {}).values())
    for sha in sorted(manifest_objects(m)):
        try:
            data = read_object(root, sha)
        except NotFound:
            errors.append(f"missing object {sha[:12]}")
            continue
        n += 1
        if _sha(data) != sha:
            errors.append(f"object {sha[:12]} is corrupt (checksum differs)")
    for uid, r in m.get("recipes", {}).items():
        try:
            rec = json.loads(read_object(root, r["obj"]))
            if not isinstance(rec, dict) or not rec.get("name"):
                errors.append(f"recipe {uid} has no name")
            elif any_photo and rec.get("photo_url") and not r.get("photo_obj"):
                photo_missing += 1
        except (NotFound, ValueError, KeyError):
            errors.append(f"recipe {uid} is unreadable")
    if m.get("db"):
        try:
            if not gzip.decompress(read_object(root, m["db"]["obj"])).startswith(b"SQLite format 3\0"):
                errors.append("meal-log database copy is not an SQLite file")
        except (NotFound, OSError, EOFError):
            errors.append("meal-log database copy is unreadable")
    warnings = ([f"{photo_missing} recipes list a photo that was not saved in this backup"]
                if photo_missing else [])
    return {"ok": not errors, "id": bid, "objects_checked": n, "recipes": len(m.get("recipes", {})),
            "errors": errors[:50], "warnings": warnings}


def photo_report(root) -> dict:
    """Why are photos (not) stored? Counts only: field names, never URLs or other values."""
    root = Path(root)
    st = _read_state(root)
    rep = {"recipes": 0, "with_photo_url": 0, "with_photo_hash_only": 0, "photo_stored": 0,
           "url_but_not_stored": 0, "unreadable": 0, "photo_fields": {}, "hosts": {}}
    for uid, r in st.get("recipes", {}).items():
        rep["recipes"] += 1
        try:
            rec = json.loads(read_object(root, r["obj"]))
        except (NotFound, ValueError, KeyError):
            rep["unreadable"] += 1
            continue
        for k, v in rec.items():
            if "photo" in k.lower():
                kind = "empty" if v in (None, "", [], {}) else type(v).__name__
                rep["photo_fields"].setdefault(k, {}).setdefault(kind, 0)
                rep["photo_fields"][k][kind] += 1
        url = rec.get("photo_url")
        if url:
            rep["with_photo_url"] += 1
            host = re.sub(r"^\w+://([^/]+).*$", r"\1", str(url))[:60]
            rep["hosts"][host] = rep["hosts"].get(host, 0) + 1
            if not r.get("photo_obj"):
                rep["url_but_not_stored"] += 1
        elif rec.get("photo_hash") or rec.get("photo"):
            rep["with_photo_hash_only"] += 1
        if r.get("photo_obj"):
            rep["photo_stored"] += 1
    return rep


def _safe(name: str) -> str:
    return re.sub(r"[^\w .,'&()-]+", "_", name or "recipe").strip()[:80] or "recipe"


def export_zip(root, bid, out) -> int:
    """Plain, tool-independent export of one restore point: recipes as JSON, photos, lists, DB copy."""
    root, n = Path(root), 0
    m = load_manifest(root, bid)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", _json_bytes(m))
        for uid, r in sorted(m.get("recipes", {}).items()):
            z.writestr(f"recipes/{uid}.json", read_object(root, r["obj"]))
            n += 1
            if r.get("photo_obj"):
                z.writestr(f"photos/{uid}{r.get('photo_ext', '.bin')}", read_object(root, r["photo_obj"]))
        for name, sha in sorted(m.get("collections", {}).items()):
            z.writestr(f"collections/{name}.json", read_object(root, sha))
        if m.get("db"):
            z.writestr("meal-log/meals.db.gz", read_object(root, m["db"]["obj"]))
    return n


def export_paprika(root, bid, out) -> int:
    """A .paprikarecipes archive: a zip with one gzipped-JSON .paprikarecipe per recipe, photo
    embedded as base64 `photo_data`. UNVERIFIED against the Paprika app: test an import of a
    small subset before relying on it. Contains recipes only (no meal plans, groceries, pantry)."""
    root = Path(root)
    m = load_manifest(root, bid)
    used, n = collections.Counter(), 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for uid, r in sorted(m.get("recipes", {}).items()):
            rec = json.loads(read_object(root, r["obj"]))
            if r.get("photo_obj"):
                rec["photo_data"] = base64.b64encode(read_object(root, r["photo_obj"])).decode()
            base = _safe(rec.get("name"))
            used[base] += 1
            name = base if used[base] == 1 else f"{base} ({used[base]})"
            z.writestr(f"{name}.paprikarecipe", gzip.compress(json.dumps(rec, ensure_ascii=False).encode()))
            n += 1
    return n


def _migrate(root: Path):
    """Move the first version's flat layout (recipes/, photos/, collections/, index.json) into the
    object store and record it as one restore point. Files are moved, never deleted."""
    old = root / "index.json"
    if (root / "state.json").exists() or not old.exists():
        return
    idx = json.loads(old.read_text(encoding="utf-8"))

    def move(p: Path):
        data = p.read_bytes()
        sha = _sha(data)
        dest = _obj_path(root, sha)
        if dest.exists():
            p.unlink()
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(p, dest)
        return sha

    st = {"recipes": {}, "collections": {}, "counters": idx.get("counters"), "last_full_at": idx.get("last_full_at", 0)}
    for uid, ent in idx.get("recipes", {}).items():
        f = root / "recipes" / f"{uid}.json"
        if not f.exists():
            continue
        e = {"hash": ent.get("hash"), "name": ent.get("name"), "obj": move(f), "photo_hash": ent.get("photo_hash"),
             "remote": ent.get("remote", True), "stored_at": ent.get("stored_at")}
        if ent.get("missing_since"):
            e["missing_since"] = ent["missing_since"]
        ph = root / (ent.get("photo") or "x/none")
        if ent.get("photo") and ph.exists():
            e["photo_ext"] = ph.suffix
            e["photo_obj"] = move(ph)
        st["recipes"][uid] = e
    for f in sorted((root / "collections").glob("*.json")) if (root / "collections").exists() else []:
        st["collections"][f.stem] = move(f)
    _atomic(root / "state.json", _json_bytes(st))
    _write_manifest(root, st, None, "migrated")
    os.replace(old, root / "index.json.migrated")
    for d in ("recipes", "photos", "collections"):
        try:
            (root / d).rmdir()
        except OSError:
            pass


def _write_manifest(root: Path, st: dict, db, source: str) -> str:
    now = datetime.now(timezone.utc)
    bid = f"{now:%Y-%m-%dT%H%M%SZ}"
    n = 1
    while (root / "backups" / bid).exists():
        bid = f"{now:%Y-%m-%dT%H%M%SZ}-{n}"
        n += 1
    rec = {u: {k: e[k] for k in ("name", "obj", "photo_obj", "photo_ext", "remote") if e.get(k) is not None}
           for u, e in st["recipes"].items()}
    m = {"id": bid, "created": now.isoformat(timespec="seconds"), "source": source, "recipes": rec,
         "collections": dict(st.get("collections", {})), "db": db}
    _atomic(root / "backups" / bid / "manifest.json", _json_bytes(m))
    return bid


def _signature(m: dict) -> tuple:
    """What makes two restore points 'the same': recipes, lists (not the daily counters), DB."""
    return (json.dumps({u: [r.get("obj"), r.get("photo_obj"), r.get("remote")] for u, r in m["recipes"].items()},
                       sort_keys=True),
            json.dumps({k: v for k, v in m["collections"].items() if k != "status"}, sort_keys=True),
            (m.get("db") or {}).get("obj"))


class Backup:
    def __init__(self, root, email, password, base_url=BASE_URL, pause=1.0, sleep=time.sleep,
                 keep=DEFAULT_KEEP, db_snapshot=None, db_restore=None, photos=False):
        self.root = Path(root)
        self.email, self.password, self.base = email, password, base_url
        self.pause, self.sleep, self.keep = pause, sleep, keep
        self.db_snapshot, self.db_restore = db_snapshot, db_restore
        self._basic = "Basic " + base64.b64encode(f"{email}:{password}".encode()).decode()
        self._lock = threading.Lock()
        self.photos = photos  # off: photo files are not downloaded (Paprika's photo_url is not a reliable source)
        self._cancel = threading.Event()
        self._https_ok = {}   # photo host -> True/False: does it answer on https? (asked once per run of the app)
        self._public = {}     # photo host -> is it a public address?
        self._real_sleep = sleep is time.sleep
        self.running = False
        self.progress = {}
        self.last = None
        self.root.mkdir(parents=True, exist_ok=True)
        _migrate(self.root)

    # ---- stopping ----------------------------------------------------------
    def cancel(self) -> bool:
        """Ask a running backup to stop after the current request. Returns False if none is running."""
        if not self.running:
            return False
        self._cancel.set()
        return True

    def _wait(self, sec):
        """Pause between requests (and during retry back-off), but give up at once when Stop is pressed."""
        if self._cancel.is_set():
            raise Cancelled()
        if self._real_sleep:
            self._cancel.wait(sec)
        else:
            self.sleep(sec)
        if self._cancel.is_set():
            raise Cancelled()

    # ---- Paprika calls ---------------------------------------------------
    def _get(self, path: str, what: str):
        def once():
            req = urllib.request.Request(f"{self.base}{path}",
                                         headers={"Authorization": self._basic, "Accept-Encoding": "gzip"})
            body = paprika._call(req, what)
            return body["result"] if isinstance(body, dict) and "result" in body else body
        out = _retry(once, what, self._wait)
        self._wait(self.pause)
        return out

    def _photo(self, url: str):
        """Download a photo (no credentials are sent). Returns (bytes, ext) or raises PaprikaError.
        Paprika serves photos over plain http as well as https: an http address is tried as https first
        and falls back to the original. Addresses that are not on the public internet are refused."""
        local = self.base.startswith("http://")  # only a local test server uses a plain-http base
        urls = _photo_urls(url, local)
        if not urls:
            raise PaprikaError("photo url has an unsupported scheme")
        host = urllib.parse.urlsplit(url).hostname or ""
        if not local:
            if host not in self._public:
                self._public[host] = _public_host(host)
            if not self._public[host]:
                raise PaprikaError("photo host is not a public address; skipped")
            if len(urls) == 2 and self._https_ok.get(host) is False:
                urls = urls[1:]  # this host did not answer on https earlier: do not wait for it again

        def once(u, timeout):
            try:
                with CALL_GATE, urllib.request.urlopen(u, timeout=timeout) as r:
                    data = r.read(PHOTO_MAX + 1)
                    ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            except urllib.error.HTTPError as e:
                raise PaprikaHTTP("photo", e.code) from None
            except urllib.error.URLError as e:
                raise PaprikaNetwork(f"photo: network error ({e.reason})") from None
            except (OSError, http.client.HTTPException) as e:
                raise PaprikaNetwork(f"photo: network error ({type(e).__name__})") from None
            if len(data) > PHOTO_MAX:
                raise PaprikaError("photo is larger than 30 MB")
            if ctype and not (ctype.startswith("image/") or ctype == "application/octet-stream"):
                raise PaprikaError(f"photo is not an image ({ctype})")
            return data, _EXT.get(ctype, ".bin")

        out = None
        for i, u in enumerate(urls):
            last = i == len(urls) - 1
            try:
                out = (_retry(lambda: once(u, PHOTO_TIMEOUT), "photo", self._wait, PHOTO_RETRY_DELAYS) if last
                       else once(u, HTTPS_PROBE_TIMEOUT))
                if not last:
                    self._https_ok[host] = True
                break
            except (PaprikaHTTP, PaprikaNetwork):
                if not last:
                    self._https_ok[host] = False
                else:
                    raise
        self._wait(self.pause)
        return out

    # ---- working state ---------------------------------------------------
    def _state(self) -> dict:
        st = _read_state(self.root)
        st.setdefault("recipes", {})
        st.setdefault("collections", {})
        return st

    def _save_state(self, st: dict):
        _atomic(self.root / "state.json", _json_bytes(st))

    def _save_collection(self, st: dict, name: str, data, warnings: list):
        new = _json_bytes(data)
        old_sha = st["collections"].get(name)
        if name != "status" and old_sha and isinstance(data, list) and not data:
            try:
                old = json.loads(read_object(self.root, old_sha))
            except (NotFound, ValueError):
                old = None
            if isinstance(old, list) and old:
                warnings.append(f"{name}: Paprika returned an empty list; kept the stored copy")
                return "kept"
        sha = put_object(self.root, new)
        st["collections"][name] = sha
        return "unchanged" if sha == old_sha else "updated"

    # ---- the run -----------------------------------------------------------
    def run(self, force: bool = False, source: str = "nightly") -> dict:
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "errors": ["a backup is already running"]}
        self._cancel.clear()
        self.running, started = True, time.time()
        res = {"ok": False, "errors": [], "warnings": [], "recipes_total": 0, "recipes_new": 0,
               "recipes_updated": 0, "recipes_unchanged": 0, "recipes_removed_remote": 0,
               "photos_new": 0, "collections": {}, "point": None}
        try:
            if not self.email or not self.password:
                raise PaprikaError("PAPRIKA_EMAIL / PAPRIKA_PASSWORD not set")
            self._run(res, force, source)
        except Cancelled:
            res["cancelled"] = True
            res["note"] = "stopped by you: everything downloaded so far is kept and the next run continues; no restore point was created"
        except PaprikaError as e:
            res["errors"].append(str(e))
        except Exception as e:  # loud, no secrets: only type and message
            res["errors"].append(f"unexpected {type(e).__name__}: {e}")
        finally:
            res["ok"] = not res["errors"] and not res.get("cancelled")
            res["seconds"] = round(time.time() - started)
            res["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.last, self.running, self.progress = res, False, {}
            self._lock.release()
        (log.info if res["ok"] or res.get("cancelled") else log.error)("backup %s: %s", "ok" if res["ok"] else ("stopped" if res.get("cancelled") else "FAILED"),
                                               json.dumps(res)[:2000])
        return res

    def _run(self, res: dict, force: bool, source: str):
        st = self._state()
        recipes = st["recipes"]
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
        prev = st.get("counters") or {}
        full = (force or not counters or not prev
                or time.time() - st.get("last_full_at", 0) > paprika.FULL_CHECK_SECONDS)
        res["full_check"] = full

        def unchanged(*keys):
            return not full and all(counters.get(k) is not None and counters.get(k) == prev.get(k) for k in keys)

        try:
            if unchanged("recipes", "photos") and recipes and not self._photo_backlog(st) and all(_obj_path(self.root, e["obj"]).exists() for e in recipes.values()):
                res["recipes_total"] = res["recipes_unchanged"] = len(recipes)
                res["recipes_list"] = "skipped (no change)"
            else:
                self._recipes(res, st)
            self._collections(res, st, counters, status, unchanged)
        except Cancelled:
            self._save_state(st)  # keep what was downloaded; counters are not advanced, so the next run continues
            raise
        if not res["errors"] and counters:  # only a clean run lets the next one skip things
            st["counters"] = counters
            if full:
                st["last_full_at"] = time.time()
        self._save_state(st)
        if res["errors"]:
            res["note"] = "incomplete run: downloads are kept, but no restore point was created"
            return
        self._make_point(res, st, source)

    def _photo_backlog(self, st: dict) -> list:
        """Recipes whose saved copy lists a photo but no photo was stored (e.g. saved before photos
        were handled). Re-fetched so the photo can be downloaded; a failed one waits a week."""
        out = []
        if not self.photos:
            return out
        if st.get("photo_fix") != 2:  # one-time: earlier versions marked photos failed for a bug (http urls were refused)
            for r in st["recipes"].values():
                r.pop("photo_failed_at", None)
            st["photo_fix"] = 2
        for uid, r in st["recipes"].items():
            if r.get("photo_obj") or time.time() - r.get("photo_failed_at", 0) < 7 * 86400:
                continue
            try:
                if json.loads(read_object(self.root, r["obj"])).get("photo_url"):
                    out.append(uid)
            except (NotFound, ValueError, KeyError, AttributeError):
                pass
        return out

    def _recipes(self, res: dict, st: dict):
        recipes = st["recipes"]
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
        backlog = set(self._photo_backlog(st))
        todo = [u for u, h in remote_map.items()
                if u not in recipes or recipes[u].get("hash") != h or not _obj_path(self.root, recipes[u]["obj"]).exists()
                or u in backlog]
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
                obj = put_object(self.root, _json_bytes(rec))
                photo = self._store_photo(uid, rec, entry, res)
                new = {"hash": remote_map[uid], "name": rec.get("name"), "obj": obj, "remote": True,
                       "photo_hash": rec.get("photo_hash"),
                       "stored_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                if photo:
                    new["photo_obj"], new["photo_ext"] = photo
                elif self.photos and rec.get("photo_url"):
                    new["photo_failed_at"] = time.time()  # retried after a week, not every night
                recipes[uid] = new
                res["recipes_new" if is_new else "recipes_updated"] += 1
            except PaprikaHTTP as e:
                if e.code in (401, 403):
                    self._save_state(st)
                    raise PaprikaError(f"{e}; stopping (credentials rejected)") from None
                res["errors"].append(str(e))
            except PaprikaError as e:
                res["errors"].append(str(e))
            self.progress["done"] = n
            if n % 20 == 0:
                self._save_state(st)  # resumable: a restart only repeats the last few
        for uid, ent in recipes.items():  # keep removed recipes, just mark them
            gone = uid not in remote_map
            if gone and ent.get("remote", True):
                res["recipes_removed_remote"] += 1
                ent["missing_since"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            ent["remote"] = not gone

    def _collections(self, res, st, counters, status, unchanged):
        self.progress = {"phase": "lists", "done": 0, "todo": len(COLLECTIONS)}
        for name in COLLECTIONS:
            try:
                if name == "status":
                    if status is not None:
                        res["collections"][name] = self._save_collection(st, name, status, res["warnings"])
                    continue
                if unchanged(name) and st["collections"].get(name) and _obj_path(self.root, st["collections"][name]).exists():
                    res["collections"][name] = "skipped (no change)"
                    continue
                data = self._get(f"/api/v1/sync/{name}/", name)
                res["collections"][name] = self._save_collection(st, name, data, res["warnings"])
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

    def _store_photo(self, uid: str, rec: dict, entry: dict, res: dict):
        url = rec.get("photo_url")
        have = entry.get("photo_obj")
        if not self.photos:  # photos are not backed up; keep any file stored by an earlier run
            return (have, entry.get("photo_ext", ".bin")) if have and _obj_path(self.root, have).exists() else None
        if not url:
            return None
        if have and entry.get("photo_hash") == rec.get("photo_hash") and _obj_path(self.root, have).exists():
            return have, entry.get("photo_ext", ".bin")
        try:
            data, ext = self._photo(url)
        except PaprikaError as e:
            res["warnings"].append(f"photo for {uid}: {e}")
            return (have, entry.get("photo_ext", ".bin")) if have and _obj_path(self.root, have).exists() else None
        res["photos_new"] += 1
        return put_object(self.root, data), ext

    def _make_point(self, res: dict, st: dict, source: str):
        db = None
        if self.db_snapshot:
            try:
                raw = gzip.compress(self.db_snapshot(), mtime=0)
                db = {"obj": put_object(self.root, raw), "bytes": len(raw)}
            except Exception as e:
                res["warnings"].append(f"meal-log database copy failed: {type(e).__name__}: {e}")
        ids = manifest_ids(self.root)
        if ids:
            last = load_manifest(self.root, ids[0])
            now = {"recipes": {u: {"obj": e["obj"], "photo_obj": e.get("photo_obj"), "remote": e.get("remote", True)}
                               for u, e in st["recipes"].items()},
                   "collections": st["collections"], "db": db}
            if _signature(now) == _signature(last):
                res["note"] = f"nothing changed since restore point {ids[0]}; no new one needed"
                return
        res["point"] = _write_manifest(self.root, st, db, source)
        if self.keep and self.keep > 0:
            for old in manifest_ids(self.root)[self.keep:]:
                self._remove(old)
            gc(self.root)

    def _remove(self, bid: str):
        d = self.root / "backups" / bid
        for f in d.glob("*"):
            f.unlink()
        d.rmdir()

    # ---- user actions ----------------------------------------------------
    def start(self, force: bool = False) -> bool:
        """Run in the background (a first backup takes a while). False if one is running."""
        if self.running:
            return False
        threading.Thread(target=self.run, args=(force, "manual"), daemon=True).start()
        return True

    def delete(self, bid: str) -> dict:
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("a backup is running; try again when it has finished")
        try:
            before = {b["id"]: b["freed"] for b in list_backups(self.root)}
            if bid not in before:
                raise NotFound(f"backup {bid} not found")
            self._remove(bid)
            gc(self.root)
            return {"deleted": bid, "freed": before[bid]}
        finally:
            self._lock.release()

    def restore_db(self, bid: str) -> dict:
        """Put the meal-log database from a restore point back. A safety copy of the current one is
        kept in pre-restore/ first. Never touches Paprika."""
        if not (self.db_snapshot and self.db_restore):
            raise RuntimeError("the meal-log database is not part of this backup setup")
        m = load_manifest(self.root, bid)
        if not m.get("db"):
            raise NotFound("this restore point has no meal-log database copy")
        data = gzip.decompress(read_object(self.root, m["db"]["obj"]))
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("a backup is running; try again when it has finished")
        try:
            safety = self.root / "pre-restore" / f"meals-{datetime.now(timezone.utc):%Y-%m-%dT%H%M%SZ}.db.gz"
            _atomic(safety, gzip.compress(self.db_snapshot(), mtime=0))
            for extra in sorted((self.root / "pre-restore").glob("meals-*.db.gz"))[:-5]:
                extra.unlink()
            self.db_restore(data)
            return {"restored": bid, "safety_copy": safety.name}
        finally:
            self._lock.release()

    def status(self) -> dict:
        st = _read_state(self.root)
        rec = st.get("recipes", {})
        return {"photos_enabled": self.photos, "running": self.running, "cancelling": bool(self.running and self._cancel.is_set()), "progress": self.progress, "last": self.last, "keep": self.keep,
                "can_restore_db": bool(self.db_restore),
                "photo_warnings": [w for w in ((self.last or {}).get("warnings") or []) if w.startswith("photo")][:5],
                "stored": {"recipes": len(rec), "photos": sum(1 for r in rec.values() if r.get("photo_obj")),
                           "removed_from_paprika": sum(1 for r in rec.values() if not r.get("remote", True))},
                "backups": list_backups(self.root)}


def _cli(argv):
    root = Path(os.environ.get("BACKUP_DIR", "/data/backup"))
    cmd = argv[1] if len(argv) > 1 else ""
    ids = manifest_ids(root)
    if cmd == "list":
        for b in list_backups(root):
            print(f"{b['id']}  {b['source']:9} {b['recipes']} recipes  {b['size'] // 1024} KiB")
        return 0
    if cmd == "verify":
        r = verify(root, argv[2] if len(argv) > 2 else None)
        print(json.dumps(r, indent=1))
        return 0 if r["ok"] else 1
    if cmd == "photos":
        print(json.dumps(photo_report(root), indent=1))
        return 0
    if cmd in ("export-zip", "export-paprika") and len(argv) > 2:
        bid = argv[3] if len(argv) > 3 else (ids[0] if ids else "")
        n = (export_zip if cmd == "export-zip" else export_paprika)(root, bid, argv[2])
        print(f"wrote {argv[2]} ({n} recipes from {bid})")
        return 0
    print(__doc__.split("CLI", 1)[1])
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
