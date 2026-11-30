"""The "Our Kitchen" statistics, computed live from the meal database so they change as syncs add meals.
Ported from the hand-made Our Kitchen dashboard: dinner nights, regulars, weekly rhythm, seasons,
year by year, main ingredient, comebacks, favourites that went quiet, new favourites, biggest spreads."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, timedelta

from .store import clean_uid, link_key

WEEK = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
RHYTHM = ["Tacos", "Pizza", "Pasta", "Quiche", "Hot Chicken Salad", "Grill & burgers", "Soup, stew & chili"]
SEASON = ["Soup, stew & chili", "Squash & pumpkin", "Duck", "Fondue", "Cookies & bars", "Grill & burgers", "Corn",
          "Fresh tomato", "Indian", "Tacos", "Pizza", "Pasta"]
NOT_DISH = {"note", "drink"}


def _d(s):
    return date.fromisoformat(s)


def _themes(raw):
    try:
        v = json.loads(raw) if isinstance(raw, str) else (raw or [])
        return v if isinstance(v, list) else []
    except ValueError:
        return []


def compute(conn, names=None, ignored=None) -> dict:
    ignored = ignored or set()  # link_keys of dishes the user marked "not a recipe"
    names = names or {}  # normalised recipe title -> uid, for dishes whose meal rows carry no recipe link
    rows = [dict(r) for r in conn.execute(
        "SELECT date, slot, dish, kind, protein, tags, vegetarian, recipe_uid FROM meals ORDER BY date, id")]
    if not rows:
        return {"empty": True}
    for r in rows:
        r["themes"] = _themes(r["tags"])
        r["dish_row"] = (r["kind"] or "") not in NOT_DISH
        r["key"] = (r["dish"] or "").strip().lower()
    dish_rows = [r for r in rows if r["dish_row"]]
    dinner_dates = {r["date"] for r in rows if r["slot"] == "Dinner"}
    last = rows[-1]["date"]
    by_dish, dish_name, uids = defaultdict(set), {}, {}
    for r in dish_rows:
        by_dish[r["key"]].add(r["date"])
        dish_name.setdefault(r["key"], r["dish"])
        if clean_uid(r["recipe_uid"]):
            uids[r["key"]] = clean_uid(r["recipe_uid"])
    info = {}
    for k, s in by_dish.items():
        ds = sorted(s)
        info[k] = {"dish": dish_name[k], "uid": uids.get(k) or names.get(link_key(dish_name[k])), "inferred": k not in uids and link_key(dish_name[k]) in names, "nights": len(s), "years": len({x[:4] for x in ds}),
                   "first": ds[0], "last": ds[-1], "dates": ds}

    def dates_with(theme, dinner_only=False):
        return {r["date"] for r in dish_rows if theme in r["themes"] and (not dinner_only or r["slot"] == "Dinner")}

    counts = [v["nights"] for v in info.values()]
    taco = dates_with("Tacos")
    tue = sum(1 for x in taco if _d(x).weekday() == 1)
    top = sorted(info.values(), key=lambda v: (-v["nights"], v["dish"]))
    summary = {"first_date": rows[0]["date"], "last_date": last, "dinner_nights": len(dinner_dates),
               "dishes": len(info), "made_once_pct": round(100 * sum(1 for n in counts if n == 1) / max(1, len(counts))),
               "repeat5": sum(1 for n in counts if n >= 5), "taco_nights": len(taco),
               "taco_tuesday_pct": round(100 * tue / len(taco)) if taco else None,
               "drinks": len({r["key"] for r in rows if r["kind"] == "drink"}),
               "top_dish": top[0]["dish"] if top else None, "top_nights": top[0]["nights"] if top else 0}

    # dinners per month (gaps filled with zero)
    per_month = defaultdict(int)
    for x in dinner_dates:
        per_month[x[:7]] += 1
    by_month = []
    if per_month:
        y, m = map(int, min(per_month).split("-"))
        ly, lm = map(int, max(per_month).split("-"))
        while (y, m) <= (ly, lm):
            k = f"{y}-{m:02d}"
            by_month.append({"month": k, "dinners": per_month.get(k, 0)})
            m += 1
            if m > 12:
                y, m = y + 1, 1
    busiest = None
    for i in range(0, max(0, len(by_month) - 11)):
        s = sum(x["dinners"] for x in by_month[i:i + 12])
        if not busiest or s > busiest["dinners"]:
            busiest = {"from": by_month[i]["month"], "to": by_month[i + 11]["month"], "dinners": s}

    def grid(themes, keyf, cols, dinner_only):
        out = []
        for t in themes:
            o = {"theme": t, **{c: 0 for c in cols}}
            for x in dates_with(t, dinner_only):
                o[keyf(x)] += 1
            out.append(o)
        return out

    weekday = [{"theme": "All dinners", **{c: 0 for c in WEEK}}]
    for x in dinner_dates:
        weekday[0][WEEK[_d(x).weekday()]] += 1
    weekday += grid(RHYTHM, lambda x: WEEK[_d(x).weekday()], WEEK, True)
    season = grid(SEASON, lambda x: MONTHS[int(x[5:7]) - 1], MONTHS, False)
    for o in season:
        peak = max(MONTHS, key=lambda c: o[c])
        o["peak"] = peak if o[peak] else None

    # year by year
    seen, Y = set(), {}
    for r in dish_rows:
        y = r["date"][:4]
        o = Y.setdefault(y, {"dates": set(), "nw": 0, "din": 0, "dinnew": 0, "tacos": set(), "pizza": set(), "veg": 0, "vegk": 0})
        isnew = r["key"] not in seen
        if isnew:
            seen.add(r["key"])
            o["nw"] += 1
        if "Tacos" in r["themes"]:
            o["tacos"].add(r["date"])
        if "Pizza" in r["themes"]:
            o["pizza"].add(r["date"])
        if r["slot"] == "Dinner":
            o["din"] += 1
            o["dinnew"] += isnew
            if r["vegetarian"]:
                o["vegk"] += 1
                o["veg"] += r["vegetarian"] == "yes"
    for x in dinner_dates:
        Y.setdefault(x[:4], {"dates": set(), "nw": 0, "din": 0, "dinnew": 0, "tacos": set(), "pizza": set(), "veg": 0, "vegk": 0})["dates"].add(x)
    first_d, last_d = _d(rows[0]["date"]), _d(last)
    years = []
    for y in sorted(Y):
        o = Y[y]
        s, e = max(date(int(y), 1, 1), first_d), min(date(int(y), 12, 31), last_d)
        weeks = ((e - s).days + 1) / 7
        years.append({"year": y, "dinners": len(o["dates"]), "per_week": round(len(o["dates"]) / max(weeks, 1 / 7), 1),
                      "new_dishes": o["nw"], "new_share": round(100 * o["dinnew"] / max(1, o["din"])),
                      "tacos": len(o["tacos"]), "pizza": len(o["pizza"]),
                      "veg_share": round(100 * o["veg"] / o["vegk"]) if o["vegk"] else None})

    # main ingredient by year (dinner dishes whose title names one)
    P, tot = {}, defaultdict(int)
    for r in dish_rows:
        if r["slot"] == "Dinner" and r["protein"]:
            P.setdefault(r["date"][:4], defaultdict(int))[r["protein"]] += 1
            tot[r["protein"]] += 1
    keys = sorted(tot, key=lambda k: -tot[k])
    protein = {"keys": keys, "rows": [{"year": y, **{k: P[y].get(k, 0) for k in keys}} for y in sorted(P)]}

    # comebacks, faded, rising, feasts
    comebacks = []
    for v in info.values():
        best = None
        for a, b in zip(v["dates"], v["dates"][1:]):
            g = (_d(b) - _d(a)).days
            if not best or g > best[0]:
                best = (g, a, b)
        if best and best[0] > 0:
            comebacks.append({"dish": v["dish"], "uid": v["uid"], "gap_years": round(best[0] / 36.525) / 10, "before": best[1], "after": best[2]})
    comebacks = sorted(comebacks, key=lambda r: -r["gap_years"])[:10]
    lastd = _d(last)
    faded = sorted((v for v in info.values() if v["nights"] >= 5 and (lastd - _d(v["last"])).days > 540),
                   key=lambda v: (-v["nights"], v["last"]), reverse=False)[:10]
    rising = sorted((v for v in info.values() if v["nights"] >= 3 and (lastd - _d(v["first"])).days <= 1096),
                    key=lambda v: (-v["nights"], v["first"]))[:10]
    pick = lambda v, extra: {"dish": v["dish"], "uid": v["uid"], "nights": v["nights"], **{k: v[k] for k in extra}}
    days = defaultdict(list)
    for r in rows:
        if r["kind"] != "note":
            days[r["date"]].append(r)
    feasts = sorted(({"date": d, "items": len(rs), "drinks": sum(1 for r in rs if r["kind"] == "drink"),
                      "highlights": [{"dish": r["dish"], "uid": (info.get(r["key"]) or {}).get("uid")}
                                    for r in ([r for r in rs if r["kind"] == "dish"][:3] or rs[:3])]}
                     for d, rs in days.items()), key=lambda r: (-r["items"], r["date"]), reverse=False)[:8]
    unl = lambda v: not v["uid"]
    skip = lambda v: link_key(v["dish"]) in ignored
    unlinked = sorted((v for v in info.values() if unl(v) and not skip(v)), key=lambda v: (-v["nights"], v["dish"]))
    dismissed = sorted((v for v in info.values() if unl(v) and skip(v)), key=lambda v: (-v["nights"], v["dish"]))
    counted = [v for v in info.values() if not (unl(v) and skip(v))]   # dismissed notes are not recipes: leave them out
    summary["linked_pct"] = round(100 * sum(1 for v in counted if v["uid"]) / max(1, len(counted)))
    summary["linked_by_name"] = sum(1 for v in info.values() if v.get("inferred"))
    return {"empty": False, "summary": summary,
            "unlinked": [pick(v, ("last",)) for v in unlinked[:600]], "unlinked_total": len(unlinked),
            "dismissed": [{"dish": v["dish"], "nights": v["nights"]} for v in dismissed[:300]], "by_month": by_month, "busiest": busiest,
            "top": [pick(v, ("years", "first", "last")) for v in top[:15]],
            "weekday": weekday, "season": season, "years": years, "protein": protein,
            "comebacks": comebacks, "faded": [pick(v, ("last",)) for v in faded],
            "rising": [pick(v, ("first",)) for v in rising], "feasts": feasts}
