"""Tests for the garden planner: yard slots, planting windows, frost warnings,
zone checks, the planting log, and the MCP tools. No network. Run from the
project folder:  python3 -m unittest discover tests"""

import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PAPRIKA_CACHE_DIR", tempfile.mkdtemp())
os.environ.setdefault("PAPRIKA_MOODS_FILE", str(Path(os.environ["PAPRIKA_CACHE_DIR"]) / "moods.json"))
os.environ.setdefault("PAPRIKA_EMAIL", "test@example.invalid")
os.environ.setdefault("PAPRIKA_PASSWORD", "not-a-real-password")

import garden  # noqa: E402
import server  # noqa: E402


class SlotsAndCrops(unittest.TestCase):
    def test_slot_ids_are_unique(self):
        ids = [s.id for s in garden.SLOTS]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_slot_zone_is_described(self):
        for s in garden.SLOTS:
            self.assertIn(s.zone, garden.ZONES)

    def test_every_crop_has_valid_zones_and_windows(self):
        for name, crop in garden.CROPS.items():
            self.assertTrue(crop.zones, name)
            for z in crop.zones:
                self.assertIn(z, garden.ZONES, name)
            for w in garden.windows_for(name, 2027):
                self.assertLessEqual(w["start"], w["end"], f"{name}: {w}")

    def test_slot_crops_exist_in_crop_table(self):
        for s in garden.SLOTS:
            base = s.label.split(" or ")[0]
            self.assertTrue(
                any(base in name for name in garden.CROPS),
                f"slot {s.id} label {s.label!r} has no crop in CROPS")


class Windows(unittest.TestCase):
    def test_spring_offsets_follow_last_frost(self):
        os.environ.pop("GARDEN_LAST_FROST", None)
        w = [x for x in garden.windows_for("tomato", 2027)][0]
        self.assertEqual(w["start"], "2027-04-24")   # Apr 10 + 14
        self.assertEqual(w["end"], "2027-05-15")     # Apr 10 + 35

    def test_fall_planting_is_fixed_calendar(self):
        w = garden.windows_for("garlic", 2027)[0]
        self.assertEqual((w["start"], w["end"]), ("2027-10-15", "2027-11-15"))

    def test_frost_date_override(self):
        os.environ["GARDEN_LAST_FROST"] = "04-20"
        try:
            last, _ = garden.frost_dates(2027)
            self.assertEqual(last, date(2027, 4, 20))
        finally:
            os.environ.pop("GARDEN_LAST_FROST", None)

    def test_due_in_splits_now_and_soon(self):
        os.environ.pop("GARDEN_LAST_FROST", None)
        result = garden.due_in(date(2027, 3, 15))
        now = {w["crop"] for w in result["now"]}
        self.assertIn("kale", now)           # spring kale sow runs Feb 15 - Mar 31
        result = garden.due_in(date(2027, 4, 20))
        soon = {w["crop"] for w in result["opening_soon"]}
        self.assertIn("tomato", soon)        # tomato transplant opens Apr 24

    def test_nothing_due_in_december_except_garlic_soon(self):
        result = garden.due_in(date(2027, 12, 1))
        self.assertEqual(result["now"], [])


class FrostAndZones(unittest.TestCase):
    def test_frost_warning_within_two_days(self):
        today = date(2027, 10, 1)
        lows = {date(2027, 10, 2): 34.0, date(2027, 10, 9): 30.0}
        alerts = garden.frost_warnings(lows, today)
        self.assertEqual([a["date"] for a in alerts], ["2027-10-02"])

    def test_no_warning_when_warm(self):
        self.assertEqual(garden.frost_warnings({date(2027, 7, 2): 65.0}, date(2027, 7, 1)), [])

    def test_zone_mismatch_warns(self):
        slot = garden.SLOT_BY_ID["S-K1"]        # strip
        self.assertIsNotNone(garden.zone_mismatches("tomato", slot))
        self.assertIsNone(garden.zone_mismatches("kale", slot))

    def test_unknown_crop_is_reported(self):
        self.assertIn("unknown crop", garden.zone_mismatches("nope", garden.SLOT_BY_ID["S-K1"]))


class PlantingLog(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = garden.GardenStore(Path(self.dir) / "garden.db")

    def test_plant_then_replace(self):
        self.store.plant("P-T1", "tomato", date(2027, 5, 1))
        self.store.plant("P-T1", "tomato", date(2027, 5, 20), notes="Brandywine")
        current = self.store.current()
        self.assertEqual(current["P-T1"]["planted_on"], "2027-05-20")
        self.assertEqual(current["P-T1"]["notes"], "Brandywine")


class Tools(unittest.TestCase):
    def setUp(self):
        os.environ["GARDEN_DB"] = str(Path(tempfile.mkdtemp()) / "garden.db")
        server._garden = None

    def tearDown(self):
        os.environ.pop("GARDEN_DB", None)
        server._garden = None

    def test_slots_lists_every_zone(self):
        out = server.garden_slots()
        self.assertEqual({z["zone"] for z in out["zones"]}, set(garden.ZONES))

    def test_plant_tool_warns_on_wrong_zone(self):
        out = server.garden_plant("s-k1", "kale", "2027-03-01")
        self.assertNotIn("warning", out)
        out = server.garden_plant("S-B1", "tomato", "2027-05-01")
        self.assertIn("warning", out)

    def test_plant_tool_rejects_bad_input(self):
        self.assertIn("error", server.garden_plant("Z-99", "kale"))
        self.assertIn("error", server.garden_plant("S-K1", "dragonfruit"))

    def test_frost_check_tool(self):
        out = server.garden_frost_check({"2027-10-02": 33}, today="2027-10-01")
        self.assertEqual(len(out["alerts"]), 1)


if __name__ == "__main__":
    unittest.main()
