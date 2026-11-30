"""SQLite store: schema, seeding from historical files, per-date upsert, stats."""
from __future__ import annotations

import collections
import csv
import json
import re
import unicodedata
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .daytext import SLOTS, normalize_slot

SCHEMA = """
CREATE TABLE IF NOT EXISTS meals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL, slot TEXT NOT NULL, dish TEXT NOT NULL,
  recipe_uid TEXT, kind TEXT, protein TEXT, cuisine TEXT,
  tags TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL DEFAULT 'seed',
  vegetarian TEXT, as_planned TEXT, raw_type INTEGER, sort_order INTEGER);
CREATE INDEX IF NOT EXISTS meals_date ON meals(date);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS dish_ignored (dish_key TEXT PRIMARY KEY, dish TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS dish_links (dish_key TEXT PRIMARY KEY, dish TEXT, recipe_uid TEXT NOT NULL, at TEXT);
CREATE TABLE IF NOT EXISTS sync_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, ok INTEGER, summary TEXT);
"""
_lock = threading.RLock()
UID_RE = re.compile(r"([0-9A-Fa-f]{8}-[0-9A-Fa-f-]{27,})")


def link_key(name: str) -> str:
    """Key for matching a dish to a recipe title: ignores case, spacing, non-breaking spaces and curly quotes."""
    s = unicodedata.normalize("NFKC", name or "")
    for a, b in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"')):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip().casefold()


# Paprika recipe ids are a UUID, optionally followed by a suffix the apps add, e.g. "...-613-0000004574939199".
_UUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}(?:-[0-9A-Fa-f]+)*")


def clean_uid(s):
    """The recipe id inside whatever was stored (a bare uid, a URL, stray characters), or None."""
    m = _UUID.search(s or "") if isinstance(s, str) else None
    return m.group(0) if m else None


def norm(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


class Store:
    def __init__(self, path):
        self.path = str(path)
        with self.conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def conn(self):
        with _lock:
            c = sqlite3.connect(self.path)
            c.row_factory = sqlite3.Row
            try:
                yield c
                c.commit()
            except Exception:
                c.rollback()
                raise
            finally:
                c.close()

    # ---- whole-database copy / restore (used by the backup page)
    def snapshot_bytes(self) -> bytes:
        import os, tempfile
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            with self.conn() as c:
                dst = sqlite3.connect(tmp)
                try:
                    c.backup(dst)
                finally:
                    dst.close()
            return Path(tmp).read_bytes()
        finally:
            os.unlink(tmp)

    def restore_bytes(self, data: bytes):
        import os, tempfile
        if not data.startswith(b"SQLite format 3\0"):
            raise ValueError("not an SQLite database")
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            Path(tmp).write_bytes(data)
            src = sqlite3.connect(tmp)
            try:
                if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("database copy failed its integrity check")
                if not src.execute("SELECT 1 FROM sqlite_master WHERE name='meals'").fetchone():
                    raise ValueError("database copy has no meals table")
                with self.conn() as c:
                    src.backup(c)
            finally:
                src.close()
        finally:
            os.unlink(tmp)
        with self.conn() as c:  # make sure newer tables/columns exist after restoring an older copy
            c.executescript(SCHEMA)

    # ---- reads
    def meals_for(self, date: str) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM meals WHERE date=? ORDER BY id", (date,)).fetchall()
        out = [dict(r) for r in rows]
        out.sort(key=lambda m: SLOTS.index(m["slot"]))  # stable: keeps id order within a slot
        return out

    def recipe_names(self) -> dict:
        with self.conn() as c:
            return {r[0]: r[1] for r in c.execute(
                "SELECT recipe_uid, dish FROM meals WHERE recipe_uid IS NOT NULL ORDER BY date")}

    def get_meta(self, key: str):
        with self.conn() as c:
            r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else None

    def set_meta(self, key: str, value):
        with self.conn() as c:
            c.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))

    def count(self) -> int:
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM meals").fetchone()[0]

    # ---- writes
    def insert_many(self, rows: list[dict], source: str = "seed"):
        with self.conn() as c:
            c.executemany(
                "INSERT INTO meals(date,slot,dish,recipe_uid,kind,protein,cuisine,tags,source,"
                "vegetarian,as_planned) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [(r["date"], r["slot"], r["dish"], r.get("recipe_uid"), r.get("kind"),
                  r.get("protein"), r.get("cuisine"), json.dumps(r.get("tags") or []), source,
                  r.get("vegetarian"), r.get("as_planned"))
                 for r in rows])

    def replace_dates(self, by_date: dict[str, list[dict]]) -> dict:
        """Sync step: for each date Paprika returned, compare it with what is stored and
        rewrite only the dates that differ (one transaction). Dates not returned are
        untouched. Enrichment (protein, cuisine, tags, kind) is inherited from earlier
        rows with the same dish. Repeat syncs of unchanged data write nothing."""
        replaced = inserted = changed = 0
        with self.conn() as c:
            known = {}
            for r in c.execute("SELECT dish,kind,protein,cuisine,tags,vegetarian FROM meals ORDER BY date,id"):
                known[norm(r["dish"])] = r  # later dates win
            changed_dates = []
            for date, rows in by_date.items():
                old_rows = c.execute("SELECT slot,dish,recipe_uid,source FROM meals WHERE date=?",
                                     (date,)).fetchall()
                if self._same_day(old_rows, rows):
                    continue
                changed += 1
                changed_dates.append(date)
                replaced += c.execute("DELETE FROM meals WHERE date=?", (date,)).rowcount
                for r in rows:
                    old = known.get(norm(r["dish"]))
                    c.execute(
                        "INSERT INTO meals(date,slot,dish,recipe_uid,kind,protein,cuisine,tags,source,"
                        "vegetarian,raw_type,sort_order) VALUES(?,?,?,?,?,?,?,?,'paprika',?,?,?)",
                        (date, r["slot"], r["dish"], r.get("recipe_uid"),
                         old["kind"] if old else ("recipe" if r.get("recipe_uid") else "other"),
                         old["protein"] if old else None, old["cuisine"] if old else None,
                         old["tags"] if old else "[]",
                         old["vegetarian"] if old else None, r.get("raw_type"), r.get("order_flag")))
                    inserted += 1
            # Back-fill missing recipe links on older rows with the same dish name.
            linked = 0
            for date in changed_dates:
                for r in by_date[date]:
                    if r.get("recipe_uid"):
                        linked += c.execute(
                            "UPDATE meals SET recipe_uid=? WHERE recipe_uid IS NULL AND "
                            "(lower(dish)=lower(?) OR lower(as_planned)=lower(?))",
                            (r["recipe_uid"], r["dish"], r["dish"])).rowcount
        return {"dates": len(by_date), "dates_changed": changed, "dates_unchanged": len(by_date) - changed,
                "rows_replaced": replaced, "rows_inserted": inserted, "links_backfilled": linked}

    @staticmethod
    def _same_day(old_rows, new_rows) -> bool:
        """True when the stored day already matches Paprika's (same slots and dishes, and the
        same recipe link wherever Paprika gives one). A link we back-filled on a free-text
        entry does not count as a difference."""
        if any(r["source"] != "paprika" for r in old_rows) or len(old_rows) != len(new_rows):
            return False
        old = collections.Counter((r["slot"], norm(r["dish"])) for r in old_rows)
        new = collections.Counter((r["slot"], norm(r["dish"])) for r in new_rows)
        if old != new:
            return False
        stored = {(r["slot"], norm(r["dish"]), r["recipe_uid"]) for r in old_rows}
        return all((r["slot"], norm(r["dish"]), r["recipe_uid"]) in stored
                   for r in new_rows if r.get("recipe_uid"))

    def log_sync(self, ok: bool, summary: dict):
        with self.conn() as c:
            c.execute("INSERT INTO sync_log(at,ok,summary) VALUES(?,?,?)",
                      (datetime.now(timezone.utc).isoformat(timespec="seconds"), int(ok),
                       json.dumps(summary)))

    def last_sync(self):
        with self.conn() as c:
            r = c.execute("SELECT * FROM sync_log ORDER BY id DESC LIMIT 1").fetchone()
        return {"at": r["at"], "ok": bool(r["ok"]), "summary": json.loads(r["summary"])} if r else None

    # ---- stats
    def stats(self) -> dict:
        with self.conn() as c:
            q = lambda sql: [dict(r) for r in c.execute(sql)]
            tot = c.execute("SELECT COUNT(*), MIN(date), MAX(date) FROM meals").fetchone()
            def by(col):
                return q(f"SELECT {col} AS name, COUNT(*) AS count FROM meals "
                         f"WHERE {col} IS NOT NULL AND {col}<>'' GROUP BY {col} ORDER BY count DESC, name")
            return {
                "total": tot[0], "first_date": tot[1], "last_date": tot[2],
                "by_month": q("SELECT substr(date,1,7) AS month, COUNT(*) AS count FROM meals GROUP BY month ORDER BY month"),
                "by_slot": by("slot"), "by_protein": by("protein"), "by_cuisine": by("cuisine"),
                "top_dishes": q("SELECT dish AS name, COUNT(*) AS count, MAX(recipe_uid) AS uid FROM meals GROUP BY lower(dish) "
                                "ORDER BY count DESC, name LIMIT 25"),
                "last_sync": self.last_sync(),
                **self._extra_stats(c),
            }

    @staticmethod
    def _extra_stats(c) -> dict:
        from datetime import date, timedelta
        days = sorted({date.fromisoformat(r[0]) for r in c.execute(
            "SELECT DISTINCT date FROM meals WHERE date<=?", (date.today().isoformat(),))})  # planned future days do not count
        longest = run = best_end = 0
        prev = None
        for d in days:
            run = run + 1 if prev and d - prev == timedelta(days=1) else 1
            if run > longest:
                longest, best_end = run, d
            prev = d
        cur = 0
        if days and (date.today() - days[-1]).days <= 1:
            cur, prev = 1, days[-1]
            for d in reversed(days[:-1]):
                if prev - d != timedelta(days=1):
                    break
                cur, prev = cur + 1, d
        wk = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        by_wd = [{"name": wk[i], "count": 0} for i in range(7)]
        for r in c.execute("SELECT date, COUNT(*) FROM meals GROUP BY date"):
            by_wd[date.fromisoformat(r[0]).weekday()]["count"] += r[1]
        cutoff = (date.today() - timedelta(days=90)).isoformat()
        lapsed = [dict(name=r[0], count=r[1], last=r[2], uid=r[3]) for r in c.execute(
            "SELECT dish, COUNT(*) n, MAX(date) l, MAX(recipe_uid) FROM meals GROUP BY lower(dish) "
            "HAVING n>=3 AND l<? ORDER BY n DESC, l LIMIT 15", (cutoff,))]
        today = date.today()
        recent = [dict(date=r[0], slot=r[1], name=r[2], uid=r[3]) for r in c.execute(
            "SELECT date, slot, dish, recipe_uid FROM meals WHERE date<=? ORDER BY date DESC, id DESC LIMIT 12",
            (today.isoformat(),))]
        tot, uniq = c.execute("SELECT COUNT(*), COUNT(DISTINCT lower(dish)) FROM meals").fetchone()
        c30 = (today - timedelta(days=30)).isoformat()
        fresh = [dict(name=r[0], first=r[1], uid=r[2]) for r in c.execute(
            "SELECT dish, MIN(date) f, MAX(recipe_uid) FROM meals GROUP BY lower(dish) "
            "HAVING f>=? AND f<=? ORDER BY f DESC LIMIT 10", (c30, today.isoformat()))]
        wk = []
        for i in range(11, -1, -1):  # last 12 weeks, oldest first, weeks end today
            end = today - timedelta(days=7 * i)
            n = c.execute("SELECT COUNT(*) FROM meals WHERE date>? AND date<=?",
                          ((end - timedelta(days=7)).isoformat(), end.isoformat())).fetchone()[0]
            wk.append({"week": end.isoformat(), "count": n})
        veg = c.execute("SELECT SUM(vegetarian='yes'), COUNT(NULLIF(vegetarian,'')) FROM meals").fetchone()
        return {"days_logged": len(days), "streak": {"current": cur, "longest": longest,
                "longest_ended": best_end.isoformat() if best_end else None},
                "by_weekday": by_wd, "lapsed": lapsed, "recent": recent, "new_dishes": fresh, "weekly": wk,
                "unique_dishes": uniq, "repeat_pct": round(100 * (tot - uniq) / tot) if tot else 0,
                "avg_per_week": round(sum(w["count"] for w in wk) / 12, 1),
                "vegetarian_pct": round(100 * (veg[0] or 0) / veg[1]) if veg[1] else None,
                "by_year": [dict(name=r[0], count=r[1]) for r in c.execute(
                    "SELECT substr(date,1,4), COUNT(*) FROM meals GROUP BY 1 ORDER BY 1 DESC")]}

    # ---- manual dish -> recipe links (kept across syncs and restores of the history)
    def links(self) -> dict:
        with self.conn() as c:
            return {r[0]: r[1] for r in c.execute("SELECT dish_key, recipe_uid FROM dish_links")}

    def set_link(self, dish: str, uid: str) -> int:
        key = link_key(dish)
        if not key:
            raise ValueError("empty dish name")
        with self.conn() as c:
            c.execute("INSERT INTO dish_links(dish_key,dish,recipe_uid,at) VALUES(?,?,?,?) "
                      "ON CONFLICT(dish_key) DO UPDATE SET recipe_uid=excluded.recipe_uid, dish=excluded.dish, at=excluded.at",
                      (key, dish.strip(), uid, datetime.now(timezone.utc).isoformat(timespec="seconds")))
        return self.apply_links()

    def remove_link(self, dish: str) -> bool:
        with self.conn() as c:
            return c.execute("DELETE FROM dish_links WHERE dish_key=?", (link_key(dish),)).rowcount > 0

    def set_ignored(self, dish: str, flag: bool = True) -> bool:
        """Mark a dish as 'not a recipe' (hidden from the Not linked list) or undo that."""
        key = link_key(dish)
        if not key:
            raise ValueError("empty dish name")
        with self.conn() as c:
            if flag:
                c.execute("INSERT OR REPLACE INTO dish_ignored(dish_key,dish,at) VALUES(?,?,?)",
                          (key, dish.strip(), datetime.now(timezone.utc).isoformat(timespec="seconds")))
                return True
            return c.execute("DELETE FROM dish_ignored WHERE dish_key=?", (key,)).rowcount > 0

    def apply_links(self) -> int:
        """Give every meal row that has no recipe link the manual link for its dish name. Returns rows changed."""
        links = self.links()
        if not links:
            return 0
        n = 0
        with self.conn() as c:
            for rid, dish in c.execute("SELECT id, dish FROM meals WHERE recipe_uid IS NULL").fetchall():
                uid = links.get(link_key(dish))
                if uid:
                    c.execute("UPDATE meals SET recipe_uid=? WHERE id=?", (uid, rid))
                    n += 1
        return n

    def insights(self, names=None) -> dict:
        from . import insights
        with self.conn() as c:
            ignored = {r[0] for r in c.execute("SELECT dish_key FROM dish_ignored")}
            return insights.compute(c, names, ignored)

    def search(self, q: str, limit: int = 60) -> dict:
        q = (q or "").strip()[:80]
        if not q:
            return {"q": q, "total": 0, "dishes": []}
        like = "%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self.conn() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT dish AS name, COUNT(*) AS count, MIN(date) AS first, MAX(date) AS last, "
                "MAX(slot) AS slot, MAX(recipe_uid) AS uid FROM meals WHERE lower(dish) LIKE ? ESCAPE '\\' "
                "GROUP BY lower(dish) ORDER BY last DESC LIMIT ?", (like, limit))]
            total = c.execute("SELECT COUNT(*) FROM meals WHERE lower(dish) LIKE ? ESCAPE '\\'", (like,)).fetchone()[0]
            for r in rows:
                r["dates"] = [x[0] for x in c.execute(
                    "SELECT date FROM meals WHERE lower(dish)=lower(?) ORDER BY date DESC LIMIT 5", (r["name"],))]
        return {"q": q, "total": total, "dishes": rows}


# ---- seeding -------------------------------------------------------------
def _read_uid(s: str):
    m = UID_RE.search(s or "")
    return m.group(1) if m else None


def load_links(seed_dir: Path):
    """Return (lookup, overrides, nolink) keyed by normalized recipe name.
    ASSUMED formats (the real files were not available): lookup CSV = name,uid
    with optional header; overrides.tsv = name<TAB>uid-or-paprika3-url;
    nolink.txt = one name per line."""
    lookup, overrides, nolink = {}, {}, set()
    p = seed_dir / "paprika_uid_lookup.csv"
    if p.exists():
        with p.open(newline="", encoding="utf-8") as f:
            for row in csv.reader(f):
                if len(row) >= 2 and _read_uid(row[1]):
                    lookup[norm(row[0])] = _read_uid(row[1])
    p = seed_dir / "overrides.tsv"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and _read_uid(parts[1]):
                overrides[norm(parts[0])] = _read_uid(parts[1])
    p = seed_dir / "nolink.txt"
    if p.exists():
        nolink = {norm(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")}
    return lookup, overrides, nolink


def resolve_uid(dish, lookup, overrides, nolink):
    """Priority: explicit override > nolink (force unlinked) > lookup."""
    k = norm(dish)
    if k in overrides:
        return overrides[k]
    if k in nolink:
        return None
    return lookup.get(k)


def seed_if_empty(store: Store, seed_dir) -> dict:
    seed_dir = Path(seed_dir)
    if store.count() > 0:
        return {"seeded": False, "reason": "store not empty"}
    src = seed_dir / "meals_enriched.json"
    if not src.exists():
        return {"seeded": False, "reason": f"{src} not found"}
    data = json.loads(src.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), [])
    lookup, overrides, nolink = load_links(seed_dir)
    rows, unlinked, bad = [], 0, 0
    for m in data:
        try:
            datetime.fromisoformat(m["date"])
            slot = normalize_slot(m["slot"])
        except (KeyError, ValueError):
            bad += 1
            continue
        uid = resolve_uid(m["dish"], lookup, overrides, nolink)
        unlinked += uid is None
        tags = m.get("themes") or []
        if isinstance(tags, str):
            tags = [t for t in tags.split("|") if t]
        rows.append({"date": m["date"], "slot": slot, "dish": m["dish"], "recipe_uid": uid,
                     "kind": m.get("kind"), "protein": m.get("protein") or None,
                     "cuisine": m.get("cuisine") or None,
                     "tags": tags if isinstance(tags, list) else [tags],
                     "vegetarian": m.get("vegetarian") or None, "as_planned": m.get("as_planned") or None})
    store.insert_many(rows, "seed")
    return {"seeded": True, "rows": len(rows), "unlinked": unlinked, "skipped_bad_rows": bad}
