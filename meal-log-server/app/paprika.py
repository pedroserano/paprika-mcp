"""Paprika pull. The API is undocumented/reverse-engineered: every assumption is
checked and a mismatch raises PaprikaError. Credentials are never logged. Calls
are strictly sequential, one request at a time."""
from __future__ import annotations

import base64
import gzip
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request

from .daytext import slot_from_type
from .store import Store
from datetime import date as _date

log = logging.getLogger("paprika")
BASE_URL = "https://www.paprikaapp.com"
TIMEOUT = 60
_sync_lock = threading.Lock()
CALL_GATE = threading.Lock()  # every request to Paprika holds this: never two at once


class PaprikaError(RuntimeError):
    pass


class PaprikaHTTP(PaprikaError):
    def __init__(self, what, code, retry_after=None):
        super().__init__(f"{what}: HTTP {code}")
        self.code = code
        self.retry_after = retry_after


class PaprikaNetwork(PaprikaError):
    pass


def _decode(raw: bytes):
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    try:
        return json.loads(raw)
    except ValueError as e:
        raise PaprikaError("Paprika returned a non-JSON body") from e


def _call(req: urllib.request.Request, what: str):
    try:
        with CALL_GATE, urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return _decode(r.read())
    except urllib.error.HTTPError as e:  # message deliberately excludes headers/body
        try:
            ra = float(e.headers.get("Retry-After", ""))
        except (TypeError, ValueError):
            ra = None
        raise PaprikaHTTP(what, e.code, ra) from None
    except urllib.error.URLError as e:
        raise PaprikaNetwork(f"{what}: network error ({e.reason})") from None


def login(email: str, password: str, base_url: str = BASE_URL) -> str:
    basic = base64.b64encode(f"{email}:{password}".encode()).decode()
    req = urllib.request.Request(
        f"{base_url}/api/v1/account/login/",
        data=urllib.parse.urlencode({"email": email, "password": password}).encode(),
        headers={"Authorization": f"Basic {basic}", "Accept-Encoding": "gzip"}, method="POST")
    body = _call(req, "login")
    token = body.get("result", {}).get("token") if isinstance(body, dict) else None
    if not token or not isinstance(token, str):
        raise PaprikaError("login: response had no result.token (API shape changed?)")
    return token


def _meals_request(path: str, auth: str, base_url: str) -> list:
    req = urllib.request.Request(f"{base_url}{path}",
                                 headers={"Authorization": auth, "Accept-Encoding": "gzip"})
    body = _call(req, "meals")
    if isinstance(body, dict) and "result" in body:
        body = body["result"]
    if not isinstance(body, list):
        raise PaprikaError(f"meals: expected a list, got {type(body).__name__} (API shape changed?)")
    return body


def get_meals(email: str, password: str, base_url: str = BASE_URL) -> tuple[list, str]:
    """Try the documented ways to authenticate the meals call, one request at a time:
    1) v1 with HTTP Basic (what pyprika does), 2) v1 with a login token, 3) v2 with a login
    token (Kappari). Only auth failures (401/403/404) move on; anything else stops loudly."""
    basic = "Basic " + base64.b64encode(f"{email}:{password}".encode()).decode()
    tried, token = [], None
    steps = [("v1 basic", "/api/v1/sync/meals/", None), ("v1 token", "/api/v1/sync/meals/", "token"),
             ("v2 token", "/api/v2/sync/meals/", "token")]
    for name, path, kind in steps:
        try:
            if kind == "token":
                if token is None:
                    token = login(email, password, base_url)
                auth = f"Bearer {token}"
            else:
                auth = basic
            return _meals_request(path, auth, base_url), name
        except PaprikaHTTP as e:
            if e.code not in (401, 403, 404):
                raise
            tried.append(f"{name}: HTTP {e.code}")
    raise PaprikaError("meals: every auth method was rejected (" + "; ".join(tried) + ")")


def parse_meals(entries: list, names: dict | None = None) -> tuple[dict, dict]:
    """-> ({date: [row,...]}, report). Skips deleted; bad entries become errors."""
    by_date, errors, warnings, deleted = {}, [], [], 0
    names = names or {}
    for i, e in enumerate(entries):
        try:
            if not isinstance(e, dict):
                raise ValueError("entry is not an object")
            if e.get("deleted"):
                deleted += 1
                continue
            d = str(e["date"])[:10]
            _date.fromisoformat(d)
            slot = slot_from_type(e["type"])
            name = (e.get("name") or "").strip()
            if not name and e.get("recipe_uid"):  # recipe entry with no stored name
                name = names.get(e["recipe_uid"]) or "(unnamed recipe)"
                warnings.append(f"entry {i} ({e.get('uid')}): empty name, used {name!r}")
            if not name:
                raise ValueError("empty name and no recipe")
            by_date.setdefault(d, []).append(
                {"date": d, "slot": slot, "dish": name, "recipe_uid": e.get("recipe_uid") or None,
                 "raw_type": int(e["type"]), "order_flag": e.get("order_flag")})
        except (KeyError, ValueError) as ex:
            errors.append(f"entry {i} ({e.get('uid') if isinstance(e, dict) else '?'}): {ex}")
    return by_date, {"entries": len(entries), "deleted_skipped": deleted, "errors": errors,
                     "warnings": warnings}


def apply_pull(store: Store, entries: list) -> dict:
    by_date, rep = parse_meals(entries, store.recipe_names())
    result = {"entries": rep["entries"], "deleted_skipped": rep["deleted_skipped"],
              "errors": rep["errors"], "warnings": rep["warnings"],
              "dates": 0, "dates_changed": 0, "dates_unchanged": 0,
              "rows_replaced": 0, "rows_inserted": 0}
    if not by_date:
        # Never wipe anything because of an empty/odd response.
        result["errors"].append("pull contained no usable meals; store left unchanged")
        return result
    result.update(store.replace_dates(by_date))
    return result


def run_sync(store: Store, email: str, password: str, base_url: str = BASE_URL) -> dict:
    """One full sync. Returns {ok, ...counts, errors}. Never raises for expected failures."""
    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "errors": ["a sync is already running"]}
    try:
        if not email or not password:
            raise PaprikaError("PAPRIKA_EMAIL / PAPRIKA_PASSWORD not set")
        entries, method = get_meals(email, password, base_url)
        res = apply_pull(store, entries)
        res["auth"] = method
        res["ok"] = not res["errors"]
    except PaprikaError as e:
        res = {"ok": False, "errors": [str(e)]}
    except Exception as e:  # loud, but still no secrets: only the type and message
        res = {"ok": False, "errors": [f"unexpected {type(e).__name__}: {e}"]}
    finally:
        _sync_lock.release()
    store.log_sync(res["ok"], {k: v for k, v in res.items() if k != "ok"})
    (log.info if res["ok"] else log.error)("sync %s: %s", "ok" if res["ok"] else "FAILED",
                                           json.dumps(res)[:2000])
    return res
