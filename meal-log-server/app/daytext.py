"""Day One entry builder. Mirrors the format described for make_dayone.py:
"# Meals, <date>", bold slot headers, bullets linking paprika3://recipes/<uid>.
(make_dayone.py itself was not available when this was written - see README.)"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

# Paprika's own slots first, then the extra labels used in the historical file.
SLOTS = ["Breakfast", "Brunch/party", "Lunch", "Dinner", "Snack", "Snacks/dessert", "Other"]
_ALIASES = {"snacks": "Snack"}
TYPE_TO_SLOT = {0: "Breakfast", 1: "Lunch", 2: "Dinner", 3: "Snack"}


def slot_from_type(value) -> str:
    """Map Paprika's numeric meal type to a slot name. Unknown values raise."""
    try:
        return TYPE_TO_SLOT[int(value)]
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"unknown Paprika meal type: {value!r}") from None


def normalize_slot(value: str) -> str:
    v = (value or "").strip().lower()
    if v in _ALIASES:
        return _ALIASES[v]
    for s in SLOTS:
        if s.lower() == v:
            return s
    raise ValueError(f"unknown slot: {value!r}")


def build_text(date: str, meals: list[dict]) -> str:
    lines = [f"# Meals, {date}"]
    for slot in SLOTS:
        items = [m for m in meals if m["slot"] == slot]
        if not items:
            continue
        lines += ["", f"**{slot}**"]
        for m in items:
            uid = m.get("recipe_uid")
            lines.append(f"- [{m['dish']}](paprika3://recipes/{uid})" if uid else f"- {m['dish']}")
    return "\n".join(lines) + "\n"


def build_entry(date: str, meals: list[dict], tz: str = "America/New_York") -> dict:
    created = datetime.fromisoformat(date).replace(hour=12, tzinfo=ZoneInfo(tz))
    return {
        "date": date,
        "title": f"Meals, {date}",
        "text": build_text(date, meals),
        "tags": ["meals"],
        "creationDate": created.isoformat(),
    }
