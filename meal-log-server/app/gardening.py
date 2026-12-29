"""Garden page back end: planting and harvest log (in meals.db), what's ripe, recipes from
the Paprika backup, the forecast, pantry updates and optional ntfy pings."""
from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import garden, paprika
from . import backup as bkmod

log = logging.getLogger("garden")
UNITS = ("lb", "oz", "count", "bunch", "pint", "head", "cup")
# Lines that name a shop-bought form don't count as using the fresh crop.
PROCESSED = re.compile(r"\b(powder|flakes?|dried|paste|sauce|crushed|canned|sun-dried|seeds?|salt|oil|stock|broth)\b", re.I)
# The household eats no mammals except bacon.
MAMMAL = re.compile(r"\b(beef|pork|lamb|veal|venison|ham|sausages?|prosciutto|pancetta|guanciale|chorizo|salami|pepperoni)\b", re.I)
HOT_F = 95


class Gardening:
    def __init__(self, store, backup_dir=None, email="", password="", tz="America/New_York",
                 base_url=paprika.BASE_URL, ntfy_url="", lat="38.9072", lon="-77.0369",
                 weather_url="https://api.open-meteo.com/v1/forecast"):
        self.store, self.backup_dir = store, Path(backup_dir) if backup_dir else None
        self.email, self.password, self.base = email, password, base_url
        self.tz, self.ntfy_url = ZoneInfo(tz), ntfy_url
        self.weather_url = (f"{weather_url}?latitude={lat}&longitude={lon}&temperature_unit=fahrenheit"
                            "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
                            f"&forecast_days=7&timezone={tz}")
        self._wx = (0.0, None)
        self._recipes = (None, [])

    def today(self) -> date:
        return datetime.now(self.tz).date()

    # ---- input checks ----------------------------------------------------
    @staticmethod
    def _crop(name):
        if name not in garden.CROPS:
            raise ValueError(f"unknown crop {name!r}")
        return name

    @staticmethod
    def _slot(sid):
        if sid not in garden.SLOT_BY_ID:
            raise ValueError(f"unknown pot {sid!r}")
        return garden.SLOT_BY_ID[sid]

    def _day(self, text):
        return date.fromisoformat(text) if text else self.today()

    # ---- plantings and harvests ------------------------------------------
    def plantings(self) -> dict:
        with self.store.conn() as c:
            rows = c.execute("SELECT slot,crop,planted_on,notes FROM garden_plantings "
                             "WHERE removed_on IS NULL").fetchall()
        return {r["slot"]: dict(r) for r in rows}

    def plant(self, slot, crop, on=None, notes="") -> dict:
        s, crop, day = self._slot(slot), self._crop(crop), self._day(on).isoformat()
        with self.store.conn() as c:
            c.execute("UPDATE garden_plantings SET removed_on=? WHERE slot=? AND removed_on IS NULL", (day, s.id))
            c.execute("INSERT INTO garden_plantings(slot,crop,planted_on,notes) VALUES(?,?,?,?)",
                      (s.id, crop, day, str(notes or "")[:200]))
        return {"ok": True, "warning": garden.zone_mismatches(crop, s)}

    def clear(self, slot, on=None) -> dict:
        s = self._slot(slot)
        with self.store.conn() as c:
            n = c.execute("UPDATE garden_plantings SET removed_on=? WHERE slot=? AND removed_on IS NULL",
                          (self._day(on).isoformat(), s.id)).rowcount
        return {"ok": True, "removed": n}

    def add_harvest(self, crop, qty, unit, on=None, slot=None) -> dict:
        crop, qty = self._crop(crop), float(qty)
        if not 0 < qty < 10000:
            raise ValueError("amount must be a positive number")
        if unit not in UNITS:
            raise ValueError(f"unit must be one of {', '.join(UNITS)}")
        if slot:
            self._slot(slot)
        with self.store.conn() as c:
            cur = c.execute("INSERT INTO garden_harvests(crop,qty,unit,picked_on,slot) VALUES(?,?,?,?,?)",
                            (crop, qty, unit, self._day(on).isoformat(), slot or None))
        return {"ok": True, "id": cur.lastrowid}

    def delete_harvest(self, hid) -> dict:
        with self.store.conn() as c:
            n = c.execute("DELETE FROM garden_harvests WHERE id=?", (int(hid),)).rowcount
        return {"ok": True, "removed": n}

    def harvests(self) -> dict:
        year = str(self.today().year)
        with self.store.conn() as c:
            recent = [dict(r) for r in c.execute(
                "SELECT * FROM garden_harvests ORDER BY picked_on DESC, id DESC LIMIT 12")]
            totals = [dict(r) for r in c.execute(
                "SELECT crop, unit, ROUND(SUM(qty),2) AS qty FROM garden_harvests "
                "WHERE substr(picked_on,1,4)=? GROUP BY crop, unit ORDER BY crop", (year,))]
        return {"recent": recent, "totals": totals, "year": year}

    # ---- recipes (from the nightly backup, no network) --------------------
    def recipes(self) -> list[dict]:
        if not self.backup_dir or not (self.backup_dir / "state.json").exists():
            return []
        stamp = (self.backup_dir / "state.json").stat().st_mtime_ns
        if self._recipes[0] == stamp:
            return self._recipes[1]
        out = []
        for uid, ent in bkmod._read_state(self.backup_dir).get("recipes", {}).items():
            if ent.get("missing_since"):
                continue
            try:
                r = json.loads(bkmod.read_object(self.backup_dir, ent["obj"]))
            except (bkmod.NotFound, ValueError, KeyError):
                continue
            if r.get("in_trash"):
                continue
            lines = [l for l in (r.get("ingredients") or "").splitlines() if l.strip()]
            text = " ".join(lines) + " " + (r.get("name") or "")
            uses = set()
            for name, crop in garden.CROPS.items():
                for term in crop.paprika_terms:
                    rx = re.compile(rf"\b{re.escape(term)}(e?s)?\b", re.I)
                    # "garlic" is fine in any form but powder/salt; produce must be fresh.
                    if any(rx.search(l) and not PROCESSED.search(rx.sub("", l)) for l in lines):
                        uses.add(name)
                        break
            out.append({"uid": uid, "name": r.get("name") or "(unnamed)", "rating": r.get("rating") or 0,
                        "uses": uses, "mammal": bool(MAMMAL.search(text))})
        self._recipes = (stamp, out)
        return out

    def cook_counts(self) -> dict:
        """Meals in the last 365 days that used each crop, from the meal log."""
        since = (self.today() - timedelta(days=365)).isoformat()
        by_uid = {r["uid"]: r["uses"] for r in self.recipes()}
        counts = {name: 0 for name in garden.CROPS}
        with self.store.conn() as c:
            rows = c.execute("SELECT dish, recipe_uid FROM meals WHERE date>=? AND date<=?",
                             (since, self.today().isoformat())).fetchall()
        for row in rows:
            uses = by_uid.get(row["recipe_uid"])
            if uses is None:  # no recipe: go by the dish name
                uses = {n for n, c in garden.CROPS.items()
                        if any(re.search(rf"\b{re.escape(t)}(e?s)?\b", row["dish"], re.I) for t in c.paprika_terms)}
            for n in uses:
                counts[n] += 1
        return counts

    def ripe(self) -> list[dict]:
        """Crops ready within two weeks by planting date, or picked in the last ten days."""
        today, out = self.today(), {}
        for p in self.plantings().values():
            days = garden.HARVEST[p["crop"]][0]
            ready = date.fromisoformat(p["planted_on"]) + timedelta(days=days)
            if ready <= today + timedelta(days=14) and (p["crop"] not in out or ready.isoformat() < out[p["crop"]]["ready"]):
                out[p["crop"]] = {"crop": p["crop"], "ready": ready.isoformat(), "picked": False}
        for h in self.harvests()["recent"]:
            if date.fromisoformat(h["picked_on"]) >= today - timedelta(days=10):
                out.setdefault(h["crop"], {"crop": h["crop"], "ready": h["picked_on"], "picked": False})["picked"] = True
        return sorted(out.values(), key=lambda x: (not x["picked"], x["ready"]))

    def suggestions(self, ripe: list[dict], limit=8) -> list[dict]:
        wanted = {r["crop"] for r in ripe}
        if not wanted:
            return []
        with self.store.conn() as c:
            last = {r[0]: r[1] for r in c.execute(
                "SELECT recipe_uid, MAX(date) FROM meals WHERE recipe_uid IS NOT NULL GROUP BY recipe_uid")}
        hits = [r for r in self.recipes() if r["uses"] & wanted and not r["mammal"]]
        hits.sort(key=lambda r: (-len(r["uses"] & wanted), -r["rating"], last.get(r["uid"], ""), r["name"]))
        return [{"uid": r["uid"], "name": r["name"], "rating": r["rating"], "uses": sorted(r["uses"] & wanted),
                 "last_cooked": last.get(r["uid"]), "link": f"paprika3://recipes/{r['uid']}"} for r in hits[:limit]]

    # ---- weather -----------------------------------------------------------
    def forecast(self) -> dict:
        at, cached = self._wx
        if cached and time.time() - at < 3600:
            return cached
        try:
            with urllib.request.urlopen(self.weather_url, timeout=8) as r:
                d = json.load(r)["daily"]
            days = [{"date": day, "high": d["temperature_2m_max"][i], "low": d["temperature_2m_min"][i],
                     "rain": d["precipitation_probability_max"][i]} for i, day in enumerate(d["time"])]
            out = {"ok": True, "days": days}
            self._wx = (time.time(), out)
        except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
            out = {"ok": False, "days": [], "error": f"forecast unavailable ({type(e).__name__})"}
        return out

    def alerts(self, forecast: dict) -> list[str]:
        today, out = self.today(), []
        lows = {date.fromisoformat(d["date"]): d["low"] for d in forecast["days"] if d["low"] is not None}
        tender = sorted({p["crop"] for p in self.plantings().values()} & garden.TENDER)
        cold = garden.frost_warnings(lows, today)
        if cold and tender:
            out.append(f"Frost risk {', '.join(w['date'] for w in cold)}: low {min(w['low_f'] for w in cold):.0f}°F. "
                       f"Cover or bring in {', '.join(tender)}.")
        for d in forecast["days"][:2]:
            if d["high"] is not None and d["high"] >= HOT_F and self.plantings():
                out.append(f"Heat {d['date']}: high {d['high']:.0f}°F. Shade the pad pots in the afternoon.")
        return out

    # ---- what to do ----------------------------------------------------------
    def todo(self) -> list[dict]:
        today, planted, out = self.today(), self.plantings(), []
        due = garden.due_in(today)
        shown = {(w["crop"], w["start"]) for w in due["now"] + due["opening_soon"]}
        later = sorted((w for n in garden.CROPS for w in garden.next_windows(n, today)
                        if w["start"] > today.isoformat() and (n, w["start"]) not in shown),
                       key=lambda w: w["start"])
        due["later"] = later[:max(0, 4 - len(shown))]  # always show what's coming
        for status in ("now", "opening_soon", "later"):
            for w in due[status]:
                pots = [s.id for s in garden.SLOTS
                        if any(part in w["crop"] for part in s.label.split(" or "))]
                done = [s for s in pots if s in planted and planted[s]["crop"] == w["crop"]
                        and planted[s]["planted_on"] >= w["start"]]
                if w["action"] != "start indoors" and pots and len(done) == len(pots):
                    continue
                out.append({**w, "status": status, "free": [s for s in pots if s not in planted]})
        return out

    def overview(self) -> dict:
        planted, ripe, fc = self.plantings(), self.ripe(), self.forecast()
        counts, today = self.cook_counts(), self.today()
        zones = [{"zone": z, "description": d, "slots": [
                    {"id": s.id, "container": s.container, "suits": s.label, "planted": planted.get(s.id)}
                    for s in garden.SLOTS if s.zone == z]} for z, d in garden.ZONES.items()]
        plan = [{"crop": n, "cooked": counts[n], "sheet_2026": c.dishes_2026, "zones": list(c.zones),
                 "windows": garden.next_windows(n, today)} for n, c in garden.CROPS.items()]
        plan.sort(key=lambda p: (-p["cooked"], -p["sheet_2026"], p["crop"]))
        return {"today": today.isoformat(), "alerts": self.alerts(fc), "forecast": fc, "todo": self.todo(),
                "zones": zones, "plan": plan, "ripe": ripe, "recipes": self.suggestions(ripe),
                "recipe_count": len(self.recipes()), "harvests": self.harvests(), "units": list(UNITS),
                "crops": {n: {"shelf_days": h[1], "pantry_name": h[2]} for n, h in garden.HARVEST.items()},
                "pings": bool(self.ntfy_url)}

    # ---- Paprika pantry ------------------------------------------------------
    def _request(self, path, auth, data=None, ctype=None):
        req = urllib.request.Request(f"{self.base}{path}", data=data, method="POST" if data is not None else "GET",
                                     headers={"Accept-Encoding": "gzip", **({"Authorization": auth} if auth else {}),
                                              **({"Content-Type": ctype} if ctype else {})})
        body = paprika._call(req, "pantry")
        if isinstance(body, dict) and "error" in body:
            raise paprika.PaprikaError(f"pantry: {body['error']}")
        return body.get("result", body) if isinstance(body, dict) else body

    def _auth(self):
        if not (self.email and self.password):
            raise paprika.PaprikaError("PAPRIKA_EMAIL / PAPRIKA_PASSWORD not set")
        return "Basic " + base64.b64encode(f"{self.email}:{self.password}".encode()).decode()

    def _pantry_raw(self) -> list[dict]:
        items = self._request("/api/v1/sync/pantry/", self._auth())
        if not isinstance(items, list):
            raise paprika.PaprikaError("pantry: unexpected response")
        return [i for i in items if not i.get("deleted")]

    def _pantry_save(self, row: dict):
        boundary = f"----meal-log-{uuid.uuid4().hex}"
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="data"; filename="file"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n").encode() \
            + gzip.compress(json.dumps([row]).encode()) + f"\r\n--{boundary}--\r\n".encode()
        self._request("/api/v1/sync/pantry/", self._auth(), body, f"multipart/form-data; boundary={boundary}")
        try:  # ask the Paprika apps to pull the change
            self._request("/api/v1/sync/notify/", self._auth(), b"")
        except paprika.PaprikaError:
            pass

    def pantry(self) -> dict:
        ours = set(self.store.get_meta("garden_pantry") or [])
        return {"items": [{"uid": i.get("uid"), "item": i.get("ingredient"), "quantity": i.get("quantity") or "",
                           "expires": (i.get("expiration_date") or "")[:10] if i.get("has_expiration") else "",
                           "garden": i.get("uid") in ours} for i in self._pantry_raw()]}

    def pantry_change(self, crop, qty, unit, on=None, item=None, expires=None) -> tuple[dict, dict]:
        """-> (description for the preview, row to upload). Nothing is written here."""
        crop = self._crop(crop)
        day = self._day(on)
        name = str(item or garden.HARVEST[crop][2]).strip()[:80]
        exp = date.fromisoformat(expires) if expires else day + timedelta(days=garden.HARVEST[crop][1])
        amount = f"{float(qty):g} {unit}"
        old = next((i for i in self._pantry_raw()
                    if (i.get("ingredient") or "").strip().lower() == name.lower()), None)
        if old:
            had = (old.get("quantity") or "").strip()
            m = re.fullmatch(rf"([\d.]+)\s*{re.escape(unit)}", had)
            new = f"{float(m[1]) + float(qty):g} {unit}" if m else (f"{had} + {amount}" if had else amount)
            row = {**old, "quantity": new, "in_stock": True}
        else:
            had, new = "", amount
            row = {"uid": str(uuid.uuid4()).upper(), "ingredient": name, "quantity": amount, "aisle": "",
                   "in_stock": True, "purchase_date": f"{day.isoformat()} 00:00:00", "deleted": False}
        row.update(expiration_date=f"{exp.isoformat()} 00:00:00", has_expiration=True)
        return ({"action": "update" if old else "create", "item": name, "from": had, "to": new,
                 "expires": exp.isoformat()}, row)

    def pantry_add(self, **kw) -> dict:
        desc, row = self.pantry_change(**kw)
        self._pantry_save(row)
        ours = self.store.get_meta("garden_pantry") or []
        if row["uid"] not in ours:
            self.store.set_meta("garden_pantry", ours + [row["uid"]])
        return desc

    def pantry_used(self, uid) -> dict:
        row = next((i for i in self._pantry_raw() if i.get("uid") == uid), None)
        if not row:
            raise ValueError("that pantry item is no longer there")
        self._pantry_save({**row, "deleted": True})
        return {"ok": True, "removed": row.get("ingredient")}

    # ---- pings ---------------------------------------------------------------
    def messages(self) -> list[tuple[str, str]]:
        """(key, text) for everything worth a ping. The key stops repeats."""
        today, fc = self.today(), self.forecast()
        out = [(f"alert:{a.split(':')[0]}", a) for a in self.alerts(fc)]
        for w in self.todo():
            if w["status"] == "now":
                out.append((f"window:{w['crop']}:{w['start']}",
                            f"Time to {w['action']}: {w['crop']} (until {w['end']})."))
        for r in self.ripe():
            if not r["picked"] and r["ready"] <= today.isoformat():
                out.append((f"ripe:{r['crop']}:{r['ready']}", f"{r['crop'].capitalize()} should be ready to pick."))
        return out

    def ping(self, only_alerts=False) -> int:
        if not self.ntfy_url:
            return 0
        sent = self.store.get_meta("garden_sent") or []
        new = [(k, t) for k, t in self.messages() if k not in sent and (not only_alerts or k.startswith("alert:"))]
        if not new:
            return 0
        self.send("\n".join(t for _, t in new))
        self.store.set_meta("garden_sent", (sent + [k for k, _ in new])[-500:])
        return len(new)

    def send(self, text: str):
        req = urllib.request.Request(self.ntfy_url, data=text.encode(), headers={"Title": "Garden"}, method="POST")
        with urllib.request.urlopen(req, timeout=15):
            pass


def from_env(store, backup_dir, email, password, tz) -> Gardening:
    return Gardening(store, backup_dir, email, password, tz, ntfy_url=os.environ.get("NTFY_URL", ""),
                     lat=os.environ.get("GARDEN_LAT", "38.9072"), lon=os.environ.get("GARDEN_LON", "-77.0369"))
