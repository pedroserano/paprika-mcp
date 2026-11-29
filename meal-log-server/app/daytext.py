"""Day One entry builder. Mirrors the format described for make_dayone.py:
"# Meals, <date>", bold slot headers, bullets linking paprika3://recipes/<uid>.
(make_dayone.py itself was not available when this was written - see README.)"""
from __future__ import annotations

import json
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


def _day_label(date: str) -> str:
    d = datetime.fromisoformat(date)
    return f"{d.strftime('%a %b')} {d.day}, {d.year}"  # Sat Jun 18, 2022


def _journal_rows(meals: list[dict]) -> list[dict]:
    return list(meals)  # dishes, drinks and notes are all journaled


def build_text(date: str, meals: list[dict]) -> str:
    """Matches the existing Day One entries: an H1 title, a bold slot header, a blank
    line, then bullets (linked to Paprika when the recipe is known), blank line between slots."""
    meals = _journal_rows(meals)
    out = [f"# Meals, {_day_label(date)}"]
    for slot in SLOTS:
        items = [m for m in meals if m["slot"] == slot]
        if not items:
            continue
        out += ["", f"**{slot}**", ""]
        for m in items:
            uid = m.get("recipe_uid")
            out.append(f"- [{m['dish']}](paprika3://recipes/{uid})" if uid else f"- {m['dish']}")
    return "\n".join(out) + "\n"


def build_tags(meals: list[dict]) -> list[str]:
    """Lowercase slot names, proteins, themes and cuisines of the day, plus 'paprika'."""
    tags = {"paprika"}
    for m in _journal_rows(meals):
        tags.add(m["slot"].lower())
        for v in (m.get("protein"), m.get("cuisine")):
            if v:
                tags.add(v.lower())
        raw = m.get("tags") or []
        if isinstance(raw, str):
            raw = json.loads(raw)
        tags.update(t.lower() for t in raw if t)
    return sorted(tags)


def build_entry(date: str, meals: list[dict], tz: str = "America/New_York") -> dict:
    created = datetime.fromisoformat(date).replace(hour=18, minute=30, tzinfo=ZoneInfo(tz))
    return {
        "date": date,
        "title": f"Meals, {_day_label(date)}",
        "text": build_text(date, meals),
        "tags": build_tags(meals),
        "tags_text": "\n".join(build_tags(meals)),  # one tag per line, for Shortcuts' Split Text
        "creationDate": created.isoformat(),
    }
