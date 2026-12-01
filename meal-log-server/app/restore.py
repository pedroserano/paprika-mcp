"""Put a restore point's data back into Paprika (add-only).

THE WRITE CALLS ARE UNVERIFIED. What is known: recipes are saved with POST /api/v1/sync/recipe/<uid>/
(multipart field "data" = gzipped JSON; two independent sources). Meals: one community comment says
POST /api/v1/sync/meals/ with the same encoding and a JSON list. For every other list (groceries,
pantry, categories, menus, ...) the same bulk form is a GUESS by analogy. So it is built to fail safe:
  * preview first; nothing is sent until a person confirms the exact number of items;
  * add-only: items whose uid is absent from Paprika are added. Items that exist (even if different)
    are never changed, and items deleted in Paprika come back only if asked for;
  * per list: write ONE item, re-read Paprika, and only continue if it really appeared; otherwise that
    list is skipped and reported, and the run moves on to the next list;
  * strictly one request at a time, paced; auth/rate-limit/network errors stop the whole run;
  * a final re-read per list reports what is confirmed. Runs in the background with progress.
Credentials go only to the Paprika base URL and are never logged or returned.
"""
from __future__ import annotations

import base64
import gzip
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.request

from . import backup as bk
from . import paprika
from .paprika import CALL_GATE, PaprikaError, PaprikaHTTP, PaprikaNetwork

log = logging.getLogger("restore")
MAX_ITEMS = 5000
# Parents before children (recipes use categories; groceries use lists/aisles; menu items use menus).
ORDER = ["categories", "mealtypes", "cookbooks", "groceryaisles", "grocerylists", "pantrylocations",
         "groceryingredients", "groceries", "pantry", "bookmarks", "menus", "menuitems", "recipes", "meals"]
LABEL = {"recipes": "Recipes", "meals": "Meal plan", "categories": "Categories", "groceries": "Grocery items",
         "grocerylists": "Grocery lists", "groceryaisles": "Grocery aisles", "groceryingredients": "Grocery ingredients",
         "pantry": "Pantry", "pantrylocations": "Pantry locations", "bookmarks": "Bookmarks", "menus": "Menus",
         "menuitems": "Menu items", "mealtypes": "Meal types", "cookbooks": "Cookbooks"}
_lock = threading.Lock()
STATE = {"running": False, "progress": {}, "last": None}


# ---- reading what the restore point holds, and what Paprika holds now ------------------------------
def saved_items(root, bid) -> dict:
    """{collection: [item, ...]} from one restore point (recipes include a 'photo' file ref)."""
    m = bk.load_manifest(root, bid)
    out = {}
    recs = []
    for uid, r in (m.get("recipes") or {}).items():
        try:
            rec = json.loads(bk.read_object(root, r["obj"]))
        except (bk.NotFound, ValueError, KeyError):
            continue
        if isinstance(rec, dict) and not rec.get("deleted"):
            rec.setdefault("uid", uid)
            rec["_photo_obj"] = r.get("photo_obj")
            recs.append(rec)
    out["recipes"] = recs
    for name, sha in (m.get("collections") or {}).items():
        if name not in ORDER:
            continue
        try:
            data = json.loads(bk.read_object(root, sha))
        except (bk.NotFound, ValueError):
            continue
        if isinstance(data, list):
            out[name] = [e for e in data if isinstance(e, dict) and not e.get("deleted")]
    if not any(out.values()):
        raise bk.NotFound("this restore point holds nothing to restore")
    return out


def _unwrap(body):
    return body["result"] if isinstance(body, dict) and "result" in body else body


def _read_live(base, basic, name):
    if name == "meals":
        entries, _ = paprika.get_meals_with(base, basic)
        return entries
    body = _unwrap(paprika._call(urllib.request.Request(
        f"{base}/api/v1/sync/{name}/", headers={"Authorization": basic, "Accept-Encoding": "gzip"}), name))
    if not isinstance(body, list):
        raise PaprikaError(f"{name}: expected a list from Paprika")
    return body


def _ok_item(name, e) -> bool:
    if not (isinstance(e.get("uid"), str) and bk.UID_RE.match(e["uid"])):
        return False
    if name == "meals":
        return (isinstance(e.get("date"), str) and len(e["date"]) >= 10 and isinstance(e.get("type"), int)
                and 0 <= e["type"] <= 3 and bool(e.get("name") or e.get("recipe_uid")))
    if name == "recipes":
        return bool(e.get("name"))
    return True


def _same(name, a, b) -> bool:
    if name == "meals":
        k = lambda e: (str(e.get("date"))[:10], e.get("type"), (e.get("name") or "").strip().lower(),
                       e.get("recipe_uid") or None)
        return k(a) == k(b)
    if name == "recipes":
        return a.get("hash") == b.get("hash")
    return (a.get("name"), a.get("order_flag")) == (b.get("name"), b.get("order_flag"))


def make_plan(saved: dict, live: dict, include_deleted=False, only=None) -> dict:
    rows, todo = [], {}
    for name in ORDER:
        if name not in saved:
            continue
        lv = {e.get("uid"): e for e in live.get(name, []) if isinstance(e, dict)}
        c = {"name": name, "label": LABEL[name], "saved": len(saved[name]), "same": 0, "add": 0,
             "deleted": 0, "changed": 0, "invalid": 0}
        add = []
        for e in saved[name]:
            if not _ok_item(name, e):
                c["invalid"] += 1
            elif e["uid"] not in lv:
                add.append(e)
            elif lv[e["uid"]].get("deleted"):
                c["deleted"] += 1
                if include_deleted:
                    add.append(e)
            elif name == "recipes" or _same(name, lv[e["uid"]], e):
                c["same"] += 1
            else:
                c["changed"] += 1
        c["add"] = len(add)
        c["selected"] = only is None or name in only
        if not c["selected"]:
            add = []
        if name == "meals":
            add.sort(key=lambda e: (str(e["date"]), e["type"]))
        todo[name] = add
        c["sample"] = [(e.get("name") or e.get("title") or e.get("uid"))[:60] if isinstance(
            e.get("name") or e.get("title") or e.get("uid"), str) else str(e.get("uid")) for e in add[:8]]
        rows.append(c)
    return {"collections": rows, "will_add": sum(len(v) for v in todo.values()),
            "include_deleted": include_deleted, "_todo": todo}


# ---- writing -------------------------------------------------------------------------------------
def _multipart(obj):
    payload = gzip.compress(json.dumps(obj, ensure_ascii=False).encode("utf-8"), mtime=0)
    b = "----meallog" + secrets.token_hex(10)
    head = (f'--{b}\r\nContent-Disposition: form-data; name="data"; filename="data"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n').encode()
    return head + payload + f"\r\n--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


def _post(base, auth, path, obj, what):
    body, ctype = _multipart(obj)
    req = urllib.request.Request(f"{base}{path}", data=body, method="POST",
                                 headers={"Authorization": auth, "Content-Type": ctype, "Accept-Encoding": "gzip"})
    try:
        with CALL_GATE, urllib.request.urlopen(req, timeout=paprika.TIMEOUT) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise PaprikaHTTP(what, e.code) from None
    except urllib.error.URLError as e:
        raise PaprikaNetwork(f"{what}: network error ({e.reason})") from None
    except OSError as e:
        raise PaprikaNetwork(f"{what}: network error ({type(e).__name__})") from None
    try:
        res = paprika._decode(raw) if raw else {}
    except PaprikaError:
        res = {}
    if isinstance(res, dict) and (res.get("error") or res.get("result") is False):
        raise PaprikaError(f"{what}: Paprika answered with an error")


def _payload(root, name, e):
    if name != "recipes":
        return f"/api/v1/sync/{name}/", [e]
    rec = {k: v for k, v in e.items() if k != "_photo_obj"}
    if e.get("_photo_obj"):
        try:
            rec["photo_data"] = base64.b64encode(bk.read_object(root, e["_photo_obj"])).decode()
            rec.pop("photo_url", None)
        except bk.NotFound:
            pass
    return f"/api/v1/sync/recipe/{e['uid']}/", rec


def _present(base, auth, name, items):
    live = _read_live(base, auth, name)
    have = {e.get("uid") for e in live if isinstance(e, dict) and not e.get("deleted")}
    return {e["uid"] for e in items} & have


def run_restore(root, todo, email, password, base, pause, sleep, progress=None) -> dict:
    """Write everything in `todo` ({collection: [items]}) in ORDER. Returns a per-collection report."""
    progress = progress if progress is not None else {}
    names = [n for n in ORDER if todo.get(n)]
    total = sum(len(todo[n]) for n in names)
    if total > MAX_ITEMS:
        raise RuntimeError(f"{total} items is more than the safety limit of {MAX_ITEMS}")
    basic = "Basic " + base64.b64encode(f"{email}:{password}".encode()).decode()
    report, auth, done = [], None, 0
    progress.update(phase="writing", done=0, todo=total)
    for name in names:
        items = todo[name]
        rep = {"name": name, "label": LABEL[name], "planned": len(items), "written": 0, "confirmed": 0, "note": ""}
        report.append(rep)
        try:
            for i, e in enumerate(items):
                path, obj = _payload(root, name, e)
                progress["phase"] = f"{LABEL[name]}: {i + 1} of {len(items)}"
                if auth is None:  # first write ever: find the auth style that Paprika accepts
                    for style in ("basic", "token"):
                        try:
                            a = basic if style == "basic" else "Bearer " + paprika.login(email, password, base)
                            _post(base, a, path, obj, f"write {name}")
                            auth = a
                            break
                        except PaprikaHTTP as ex:
                            if ex.code not in (401, 403):
                                raise
                    if auth is None:
                        raise PaprikaError("Paprika rejected the credentials for writing")
                else:
                    _post(base, auth, path, obj, f"write {name}")
                rep["written"] += 1
                done += 1
                progress["done"] = done
                sleep(pause)
                if i == 0 and e["uid"] not in _present(base, auth, name, items[:1]):
                    rep["note"] = ("Paprika accepted the request but the item did not appear, so this list "
                                   "cannot be written this way. Skipped.")
                    done += len(items) - 1
                    break
        except PaprikaHTTP as ex:
            if ex.code in (400, 404, 405, 415, 422):  # this list's write form is not accepted: skip it
                rep["note"] = f"Paprika does not accept writes to this list (HTTP {ex.code}). Skipped."
                done += len(items) - rep["written"]
                continue
            rep["note"] = str(ex)
            report[-1]["stopped"] = True
            break
        except PaprikaError as ex:
            rep["note"] = str(ex)
            rep["stopped"] = True
            break
        sleep(pause)
        try:
            rep["confirmed"] = len(_present(base, auth, name, items[:rep["written"]]))
        except PaprikaError as ex:
            rep["note"] = f"written, but re-reading Paprika failed: {ex}"
        if rep["confirmed"] < rep["written"] and not rep["note"]:
            rep["note"] = f"{rep['written'] - rep['confirmed']} written items were not visible afterwards"
    return {"report": report, "written": sum(r["written"] for r in report),
            "confirmed": sum(r["confirmed"] for r in report), "stopped": any(r.get("stopped") for r in report)}


# ---- entry points used by the web layer ------------------------------------------------------------
def _preflight(backup):
    if backup.running:
        raise RuntimeError("a backup is running; try again when it has finished")
    if STATE["running"]:
        raise RuntimeError("a restore to Paprika is already running")
    if not (backup.email and backup.password):
        raise RuntimeError("PAPRIKA_EMAIL / PAPRIKA_PASSWORD are not set")


def _live(backup, names):
    live = {}
    for n in names:
        try:
            live[n] = _read_live(backup.base, backup._basic, n) if n != "recipes" else _unwrap(
                backup._get("/api/v1/sync/recipes/", "recipes list"))
        except PaprikaHTTP as e:
            if e.code != 404:
                raise RuntimeError(f"could not read {n} from Paprika: {e}") from None
            live[n] = []  # a list Paprika does not offer: treated as empty (and will be skipped on write)
        except PaprikaError as e:
            raise RuntimeError(f"could not read {n} from Paprika: {e}") from None
        backup.sleep(backup.pause)
    return live


def preview(backup, bid, include_deleted=False, only=None) -> dict:
    _preflight(backup)
    saved = saved_items(backup.root, bid)
    with _lock:
        live = _live(backup, [n for n in ORDER if n in saved])
    plan = make_plan(saved, live, include_deleted, only)
    plan.pop("_todo")
    return plan


def start(backup, bid, confirm, include_deleted, only=None, after=None) -> dict:
    _preflight(backup)
    saved = saved_items(backup.root, bid)
    if not _lock.acquire(blocking=False):
        raise RuntimeError("a restore to Paprika is already running")
    try:
        live = _live(backup, [n for n in ORDER if n in saved])
        plan = make_plan(saved, live, include_deleted, only)
        todo = plan.pop("_todo")
        if confirm != plan["will_add"]:
            raise ValueError(f"the plan changed: it would now add {plan['will_add']} items, not {confirm}. Preview again.")
        if not plan["will_add"]:
            raise ValueError("nothing to add: Paprika already has everything you selected")
        STATE.update(running=True, progress={"phase": "starting", "done": 0, "todo": plan["will_add"]}, last=None)
    except BaseException:
        _lock.release()
        raise

    def work():
        try:
            if not paprika._sync_lock.acquire(timeout=120):
                raise RuntimeError("a sync was running for too long")
            try:
                res = run_restore(backup.root, todo, backup.email, backup.password, backup.base,
                                  backup.pause, backup.sleep, STATE["progress"])
            finally:
                paprika._sync_lock.release()
            res["ok"] = res["written"] > 0 and not res["stopped"]
            if after and res["written"]:
                res["resync"] = bool(after().get("ok"))
        except Exception as e:  # reported, never raised into the thread machinery
            res = {"ok": False, "report": [], "written": 0, "confirmed": 0, "stopped": True,
                   "error": f"{type(e).__name__}: {e}"}
        res["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        log.info("restore to paprika: %s", json.dumps({k: v for k, v in res.items() if k != "report"}))
        STATE.update(running=False, last=res)
        _lock.release()

    threading.Thread(target=work, daemon=True).start()
    return {"started": True, "will_add": plan["will_add"]}


def status() -> dict:
    return {"running": STATE["running"], "progress": STATE["progress"], "last": STATE["last"]}
