"""Why is a dish not linked to a recipe?
  python -m app.links                      overview + the most-planned unlinked dishes
  python -m app.links "Homemade Dino Nuggets" ["Another dish" ...]    one dish in detail
Read-only: no network, no credentials. Prints dish and recipe titles and recipe ids (your own data, no secrets)."""
from __future__ import annotations

import collections
import difflib
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import backup as bk
from . import web
from .store import clean_uid, link_key


class _B:
    def __init__(self, root):
        self.root = root


def _raw_meals(root):
    """Paprika's own meal list as saved in the newest restore point (or None)."""
    ids = bk.manifest_ids(root)
    if not ids:
        return None, None
    sha = (bk.load_manifest(root, ids[0]).get("collections") or {}).get("meals")
    if not sha:
        return None, ids[0]
    try:
        data = json.loads(bk.read_object(root, sha))
    except (bk.NotFound, ValueError):
        return None, ids[0]
    return (data if isinstance(data, list) else None), ids[0]


def one(con, root, st, raw, dish):
    print(f"\n== {dish!r}")
    rows = con.execute("SELECT date, source, kind, recipe_uid FROM meals WHERE lower(trim(dish))=lower(trim(?)) ORDER BY date", (dish,)).fetchall()
    if not rows:
        print("  not in the meal database under that exact name (case ignored)")
    else:
        print(f"  meal database: {len(rows)} rows, {rows[0][0]} to {rows[-1][0]}; sources "
              f"{dict(collections.Counter(r[1] for r in rows))}; kinds {dict(collections.Counter(r[2] for r in rows))}")
        ids = collections.Counter(r[3] for r in rows)
        print("  recipe ids stored on those rows:", {(k if k is None else k[:40]): v for k, v in ids.items()},
              "| a usable id among them:", any(clean_uid(k) for k in ids))
        for u in {clean_uid(k) for k in ids if clean_uid(k)}:
            print(f"  id {u} is {'IN' if u in st else 'NOT in'} the backup's recipes" + (f": {st[u].get('name')!r}" if u in st else ""))
    if raw is not None:
        k = link_key(dish)
        hits = [e for e in raw if isinstance(e, dict) and link_key(e.get("name") or "") == k]
        print(f"  Paprika's own meal list (latest backup): {len(hits)} entries with that name; "
              f"{sum(1 for e in hits if e.get('recipe_uid'))} carry a recipe_uid; {sum(1 for e in hits if e.get('deleted'))} deleted")
        for e in hits[:3]:
            print("   e.g.", {f: (e.get(f) if f in ("date", "type", "recipe_uid") else ("(set)" if e.get(f) else e.get(f))) for f in sorted(e)})
    cands = web.recipe_search(_B(root), dish, 6)
    print("  recipes in the backup that match:", [(c["name"], c["uid"]) for c in cands] or "none")


def main(argv) -> int:
    data = Path(os.environ.get("DATA_DIR", "/data"))
    root = Path(os.environ.get("BACKUP_DIR", str(data / "backup")))
    st = bk._read_state(root).get("recipes", {})
    con = sqlite3.connect(f"file:{data / 'meals.db'}?mode=ro", uri=True)
    raw, bid = _raw_meals(root)
    if len(argv) > 1:
        for d in argv[1:]:
            one(con, root, st, raw, d)
        return 0
    names = web.recipe_names(_B(root))
    keys = {}
    for uid, r in st.items():
        k = link_key(r.get("name") or "")
        if k and r.get("remote", True):
            keys.setdefault(k, []).append(r.get("name"))
    print(f"recipes saved in the backup: {len(st)}; titles used by 2+ recipes: {sum(1 for v in keys.values() if len(v) > 1)}")
    by = con.execute("SELECT source, COUNT(*), SUM(recipe_uid IS NOT NULL) FROM meals GROUP BY source").fetchall()
    print("meal rows by source (total, with a recipe id):", {r[0]: (r[1], r[2]) for r in by})
    if raw is None:
        print("Paprika's own meal list: not in the newest restore point" + ("" if bid else " (no restore points)"))
    else:
        live = [e for e in raw if isinstance(e, dict) and not e.get("deleted")]
        print(f"Paprika's own meal list ({bid}): {len(live)} entries; {sum(1 for e in live if e.get('recipe_uid'))} carry a recipe_uid; "
              f"fields seen: {sorted({f for e in live for f in e})}")
    rows = con.execute("SELECT dish, COUNT(DISTINCT date) n, MAX(recipe_uid), MAX(kind), MAX(source) FROM meals "
                       "WHERE COALESCE(kind,'') NOT IN ('note','drink') GROUP BY lower(trim(dish)) ORDER BY n DESC").fetchall()
    miss = [r for r in rows if not clean_uid(r[2]) and link_key(r[0]) not in names]
    print(f"distinct dishes: {len(rows)}; linked by their own rows: {sum(1 for r in rows if clean_uid(r[2]))}; "
          f"linked by exact title: {sum(1 for r in rows if not clean_uid(r[2]) and link_key(r[0]) in names)}; still unlinked: {len(miss)}")
    for dish, n, _u, kind, src in miss[:15]:
        near = difflib.get_close_matches(link_key(dish), list(keys), n=2, cutoff=0.8)
        print(f"- {dish!r} ({n} nights, kind={kind}, source={src}); closest titles: " + (", ".join(repr(keys[x][0]) for x in near) or "none"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
