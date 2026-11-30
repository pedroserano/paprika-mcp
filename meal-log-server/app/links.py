"""Why is a dish not linked to a recipe?  python -m app.links
Reads the meal database and the backup's saved recipes (read-only, no network, no credentials).
Prints recipe-title facts and, for the most-planned unlinked dishes, whether a recipe with that title
exists and what the closest titles are. Dish and recipe titles are printed (they are your own data)."""
from __future__ import annotations

import difflib
import os
import sqlite3
import sys
from pathlib import Path

from . import backup as bk
from . import web
from .store import link_key


class _B:
    def __init__(self, root):
        self.root = root


def main() -> int:
    data = Path(os.environ.get("DATA_DIR", "/data"))
    root = Path(os.environ.get("BACKUP_DIR", str(data / "backup")))
    st = bk._read_state(root).get("recipes", {})
    names = web.recipe_names(_B(root))
    keys = {}
    for uid, r in st.items():
        k = link_key(r.get("name") or "")
        if k and r.get("remote", True):
            keys.setdefault(k, []).append(r.get("name"))
    print(f"recipes saved in the backup: {len(st)}; with a title: {sum(1 for r in st.values() if r.get('name'))}; "
          f"titles used by 2+ recipes: {sum(1 for v in keys.values() if len(v) > 1)}")
    con = sqlite3.connect(f"file:{data / 'meals.db'}?mode=ro", uri=True)
    rows = con.execute("SELECT dish, COUNT(DISTINCT date) n, MAX(recipe_uid), MAX(kind), MAX(source) FROM meals "
                       "WHERE COALESCE(kind,'') NOT IN ('note','drink') GROUP BY lower(trim(dish)) ORDER BY n DESC").fetchall()
    miss = [r for r in rows if not r[2] and link_key(r[0]) not in names]
    print(f"distinct dishes: {len(rows)}; linked by their own meal rows: {sum(1 for r in rows if r[2])}; "
          f"linked by title: {sum(1 for r in rows if not r[2] and link_key(r[0]) in names)}; still unlinked: {len(miss)}")
    for dish, n, _u, kind, src in miss[:15]:
        near = difflib.get_close_matches(link_key(dish), list(keys), n=2, cutoff=0.8)
        print(f"- {dish!r} ({n} nights, kind={kind}, source={src}): exact title in backup: no; closest: "
              + (", ".join(repr(keys[x][0]) for x in near) or "none"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
