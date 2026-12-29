"""Garden planner: what to plant, when, where, and what needs doing today.

Pure logic plus a small SQLite planting log. No network calls: frost-warning
checks take the forecast lows as input, so the caller decides where those come
from. Dates are approximate DC (zone 7b-8a) defaults; override them with
GARDEN_LAST_FROST / GARDEN_FIRST_FROST (MM-DD) once you have NOAA normals.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

DEFAULT_LAST_FROST = "04-10"
DEFAULT_FIRST_FROST = "10-30"
FROST_ALERT_F = 38          # forecast low at or below this: cover or bring in tender plants
TENDER = {"tomato", "eggplant", "chile", "cucumber", "basil"}


# --- Yard -----------------------------------------------------------------

@dataclass(frozen=True)
class Slot:
    id: str
    zone: str        # pad | strip | lightwell | east
    container: str   # e.g. "15-20 gal"
    label: str


ZONES = {
    "pad": "Northwest pavement pad: full sun, hot and dry",
    "strip": "South shaded strip: indirect light, cooler",
    "lightwell": "Lightwell: deepest shade",
    "east": "East under the sails: partial sun, movable shade",
}

SLOTS: tuple[Slot, ...] = (
    *(Slot(f"P-T{i}", "pad", "15-20 gal", "tomato") for i in range(1, 5)),
    Slot("P-E1", "pad", "10-15 gal", "eggplant"),
    *(Slot(f"P-C{i}", "pad", "5 gal", "chile") for i in range(1, 5)),
    *(Slot(f"P-CU{i}", "pad", "10 gal + trellis", "cucumber") for i in range(1, 3)),
    *(Slot(f"P-G{i}", "pad", "10 gal", "garlic") for i in range(1, 5)),
    *(Slot(f"S-B{i}", "strip", "3-5 gal", "basil") for i in range(1, 5)),
    *(Slot(f"S-K{i}", "strip", "5 gal", "kale") for i in range(1, 5)),
    *(Slot(f"S-R{i}", "strip", "2-3 gal", "romaine") for i in range(1, 9)),
    Slot("S-SC1", "strip", "trough", "scallions"),
    *(Slot(f"S-PA{i}", "strip", "1-2 gal", "parsley") for i in range(1, 3)),
    *(Slot(f"S-CH{i}", "strip", "1-2 gal", "chives") for i in range(1, 3)),
    *(Slot(f"L-LT{i}", "lightwell", "long trough", "lettuce and spinach") for i in range(1, 3)),
    *(Slot(f"L-AR{i}", "lightwell", "1-2 gal", "arugula") for i in range(1, 3)),
    Slot("L-MI1", "lightwell", "2 gal", "mint"),
    *(Slot(f"E-CA{i}", "east", "10-12 in. deep", "carrots") for i in range(1, 3)),
    *(Slot(f"E-BR{i}", "east", "5 gal", "broccoli or cauliflower") for i in range(1, 4)),
    *(Slot(f"E-ON{i}", "east", "5-10 gal", "onions") for i in range(1, 4)),
)
SLOT_BY_ID = {s.id: s for s in SLOTS}


# --- Crops ----------------------------------------------------------------
# windows: (start, end, action) where start/end are either
#   ("spring", days)  days after last frost,  ("fall", days)  days before first frost,
#   or ("fixed", "MM-DD") calendar dates.
# zones: where the crop can live. dishes_2026: approximate dish mentions in the 2026 meal sheet.

@dataclass(frozen=True)
class Crop:
    name: str
    zones: tuple[str, ...]
    dishes_2026: int
    windows: tuple[tuple[tuple, tuple, str], ...]
    paprika_terms: tuple[str, ...] = ()


def _spring(a: int, b: int):
    return ("spring", a), ("spring", b)


CROPS: dict[str, Crop] = {c.name: c for c in (
    Crop("tomato", ("pad",), 12,
         ((*_spring(14, 35), "transplant"),), ("tomato",)),
    Crop("eggplant", ("pad",), 8,
         ((("fixed", "02-01"), ("fixed", "03-01"), "start indoors"),
          (*_spring(21, 42), "transplant")), ("eggplant",)),
    Crop("chile", ("pad",), 20,
         ((("fixed", "02-01"), ("fixed", "03-15"), "start indoors"),
          (*_spring(21, 42), "transplant")), ("serrano", "jalapeño", "chile", "Thai chile", "Fresno")),
    Crop("cucumber", ("pad",), 4,
         ((*_spring(14, 42), "sow"),), ("cucumber",)),
    Crop("garlic", ("pad",), 80,
         ((("fixed", "10-15"), ("fixed", "11-15"), "plant cloves"),), ("garlic",)),
    Crop("basil", ("strip",), 2,
         ((*_spring(35, 60), "transplant"),), ("basil",)),
    Crop("kale", ("strip", "east"), 16,
         ((("fixed", "02-15"), ("fixed", "03-31"), "sow"),
          (("fixed", "06-01"), ("fixed", "07-15"), "sow for fall")), ("kale",)),
    Crop("romaine", ("strip", "east"), 13,
         ((("fixed", "03-15"), ("fixed", "04-30"), "sow or transplant"),
          (("fixed", "07-20"), ("fixed", "08-31"), "sow or transplant")), ("romaine",)),
    Crop("scallions", ("strip",), 18,
         ((("fixed", "03-01"), ("fixed", "04-15"), "sow"),
          (("fixed", "08-01"), ("fixed", "08-31"), "sow")), ("scallion", "green onion")),
    Crop("parsley", ("strip", "lightwell"), 0,
         ((("fixed", "03-01"), ("fixed", "04-15"), "sow"),), ("parsley",)),
    Crop("chives", ("strip", "lightwell"), 0,
         ((("fixed", "03-15"), ("fixed", "04-30"), "transplant"),), ("chive",)),
    Crop("lettuce and spinach", ("lightwell",), 0,
         ((("fixed", "03-15"), ("fixed", "04-15"), "sow"),
          (("fixed", "08-15"), ("fixed", "09-15"), "sow")), ("lettuce", "spinach")),
    Crop("arugula", ("lightwell", "strip"), 4,
         ((("fixed", "03-15"), ("fixed", "04-30"), "sow"),
          (("fixed", "08-15"), ("fixed", "09-30"), "sow")), ("arugula",)),
    Crop("mint", ("lightwell",), 0,
         ((("fixed", "04-01"), ("fixed", "05-31"), "transplant"),), ("mint",)),
    Crop("carrots", ("east",), 12,
         ((("fixed", "04-01"), ("fixed", "04-20"), "sow"),
          (("fixed", "07-20"), ("fixed", "08-15"), "sow for fall")), ("carrot",)),
    Crop("broccoli or cauliflower", ("east",), 7,
         ((("fixed", "07-25"), ("fixed", "08-15"), "transplant for fall"),), ("broccoli", "cauliflower")),
    Crop("onions", ("east",), 30,
         ((("fixed", "03-15"), ("fixed", "04-10"), "plant sets or starts"),), ("onion", "shallot")),
)}


# --- Dates ----------------------------------------------------------------

def _md(year: int, mmdd: str) -> date:
    m, d = map(int, mmdd.split("-"))
    return date(year, m, d)


def frost_dates(year: int) -> tuple[date, date]:
    last = _md(year, os.environ.get("GARDEN_LAST_FROST", DEFAULT_LAST_FROST))
    first = _md(year, os.environ.get("GARDEN_FIRST_FROST", DEFAULT_FIRST_FROST))
    return last, first


def _resolve(anchor: tuple, year: int) -> date:
    kind, value = anchor
    last, first = frost_dates(year)
    if kind == "spring":
        return last + timedelta(days=value)
    if kind == "fall":
        return first - timedelta(days=value)
    return _md(year, value)


def windows_for(crop: str, year: int) -> list[dict]:
    c = CROPS[crop]
    out = []
    for start, end, action in c.windows:
        out.append({"crop": crop, "action": action,
                    "start": _resolve(start, year).isoformat(),
                    "end": _resolve(end, year).isoformat()})
    return out


def due_in(day: date, horizon_days: int = 14) -> dict[str, list[dict]]:
    """Windows open today, or opening within horizon_days, grouped by status."""
    now, soon = [], []
    for crop in CROPS:
        for w in windows_for(crop, day.year):
            start, end = date.fromisoformat(w["start"]), date.fromisoformat(w["end"])
            if start <= day <= end:
                now.append(w)
            elif 0 < (start - day).days <= horizon_days:
                soon.append(w)
    return {"now": now, "opening_soon": soon}


def frost_warnings(lows: dict[date, float], today: date) -> list[dict]:
    """Forecast lows within the next 2 days at or below the alert threshold, with the
    tender crops that are planted out right now."""
    hits = [d for d, low in sorted(lows.items())
            if today <= d <= today + timedelta(days=2) and low <= FROST_ALERT_F]
    if not hits:
        return []
    return [{"date": d.isoformat(), "low_f": lows[d],
             "action": "cover or bring in tender plants tonight"} for d in hits]


def zone_mismatches(crop: str, slot: Slot) -> str | None:
    c = CROPS.get(crop)
    if c is None:
        return f"unknown crop {crop!r}"
    if slot.zone not in c.zones:
        return (f"{crop} usually needs {', '.join(c.zones)}, "
                f"but {slot.id} is in the {slot.zone} zone")
    return None


# --- Planting log ---------------------------------------------------------

class GardenStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._db.executescript("""
          CREATE TABLE IF NOT EXISTS plantings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slot TEXT NOT NULL, crop TEXT NOT NULL, planted_on TEXT NOT NULL,
            removed_on TEXT, notes TEXT);
        """)

    def plant(self, slot_id: str, crop: str, on: date, notes: str = "") -> dict:
        with self._lock:
            self._db.execute("UPDATE plantings SET removed_on = ? WHERE slot = ? AND removed_on IS NULL",
                             (on.isoformat(), slot_id))
            cur = self._db.execute(
                "INSERT INTO plantings(slot, crop, planted_on, notes) VALUES (?,?,?,?)",
                (slot_id, crop, on.isoformat(), notes))
            self._db.commit()
            return {"id": cur.lastrowid, "slot": slot_id, "crop": crop, "planted_on": on.isoformat()}

    def current(self) -> dict[str, dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT slot, crop, planted_on, notes FROM plantings WHERE removed_on IS NULL").fetchall()
        return {r["slot"]: dict(r) for r in rows}
