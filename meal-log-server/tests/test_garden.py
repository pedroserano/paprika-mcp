"""Tests for the garden planner: yard slots, planting windows, frost warnings,
zone checks and the planting log. No network. Run from the meal-log folder:
  python3 -m unittest discover -s tests"""

import gzip
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import backup as bk  # noqa: E402
from app import garden  # noqa: E402
from app.gardening import Gardening  # noqa: E402
from app.store import Store  # noqa: E402
from app.web import make_server  # noqa: E402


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

    def test_slot_labels_match_a_crop(self):
        for s in garden.SLOTS:
            base = s.label.split(" or ")[0]
            self.assertTrue(any(base in name for name in garden.CROPS),
                            f"slot {s.id} label {s.label!r} has no crop in CROPS")


class Windows(unittest.TestCase):
    def setUp(self):
        os.environ.pop("GARDEN_LAST_FROST", None)
        os.environ.pop("GARDEN_FIRST_FROST", None)

    def test_spring_offsets_follow_last_frost(self):
        w = garden.windows_for("tomato", 2027)[0]
        self.assertEqual(w["start"], "2027-04-24")   # Apr 10 + 14
        self.assertEqual(w["end"], "2027-05-15")     # Apr 10 + 35

    def test_fall_planting_is_fixed_calendar(self):
        w = garden.windows_for("garlic", 2027)[0]
        self.assertEqual((w["start"], w["end"]), ("2027-10-15", "2027-11-15"))

    def test_frost_date_override(self):
        os.environ["GARDEN_LAST_FROST"] = "04-20"
        last, _ = garden.frost_dates(2027)
        self.assertEqual(last, date(2027, 4, 20))

    def test_due_in_splits_now_and_soon(self):
        now = {w["crop"] for w in garden.due_in(date(2027, 3, 15))["now"]}
        self.assertIn("kale", now)            # spring kale sow runs Feb 15 - Mar 31
        soon = {w["crop"] for w in garden.due_in(date(2027, 4, 20))["opening_soon"]}
        self.assertIn("tomato", soon)         # tomato transplant opens Apr 24

    def test_nothing_due_in_early_december(self):
        self.assertEqual(garden.due_in(date(2027, 12, 1))["now"], [])


    def test_next_window_rolls_into_next_year(self):
        w = garden.next_windows("garlic", date(2027, 12, 1))[0]
        self.assertEqual(w["start"], "2028-10-15")


class FrostAndZones(unittest.TestCase):
    def test_frost_warning_within_two_days(self):
        lows = {date(2027, 10, 2): 34.0, date(2027, 10, 9): 30.0}
        alerts = garden.frost_warnings(lows, date(2027, 10, 1))
        self.assertEqual([a["date"] for a in alerts], ["2027-10-02"])

    def test_no_warning_when_warm(self):
        self.assertEqual(garden.frost_warnings({date(2027, 7, 2): 65.0}, date(2027, 7, 1)), [])

    def test_zone_mismatch_warns(self):
        slot = garden.SLOT_BY_ID["S-K1"]      # shaded strip
        self.assertIsNotNone(garden.zone_mismatches("tomato", slot))
        self.assertIsNone(garden.zone_mismatches("kale", slot))

    def test_unknown_crop_is_reported(self):
        self.assertIn("unknown crop", garden.zone_mismatches("nope", garden.SLOT_BY_ID["S-K1"]))


class Fake(BaseHTTPRequestHandler):
    """Stands in for Paprika's pantry endpoints, the forecast and ntfy."""
    pantry, pings, low = [], [], 34

    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/forecast"):
            days = [(date.today() + timedelta(days=i)).isoformat() for i in range(7)]
            return self._send({"daily": {"time": days, "temperature_2m_max": [60] * 7,
                                         "temperature_2m_min": [Fake.low] * 7,
                                         "precipitation_probability_max": [0] * 7}})
        self._send({"result": Fake.pantry})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/ntfy":
            Fake.pings.append(body.decode())
        elif self.path.endswith("/sync/pantry/"):
            blob = body[body.index(b"\x1f\x8b"):body.rindex(b"\r\n--")]
            for row in json.loads(gzip.decompress(blob)):
                Fake.pantry = [r for r in Fake.pantry if r["uid"] != row["uid"]] + [row]
        self._send({"result": True})


RECIPES = {
    "AAAAAAAA-1": {"name": "Tomato salad", "ingredients": "3 tomatoes\nsalt"},
    "BBBBBBBB-2": {"name": "Pantry sauce", "ingredients": "1 can tomato paste\ngarlic powder"},
    "CCCCCCCC-3": {"name": "Beef and tomato stew", "ingredients": "beef\n2 tomatoes"},
    "DDDDDDDD-4": {"name": "Bacon tomato toast", "ingredients": "bacon\n1 tomato"},
}


class Service(unittest.TestCase):
    def setUp(self):
        Fake.pantry, Fake.pings, Fake.low = [], [], 34
        self.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        url = f"http://127.0.0.1:{self.srv.server_port}"
        self.dir = Path(tempfile.mkdtemp())
        state = {"recipes": {u: {"obj": bk.put_object(self.dir, json.dumps(r).encode())}
                             for u, r in RECIPES.items()}, "collections": {}}
        (self.dir / "state.json").write_text(json.dumps(state))
        self.store = Store(self.dir / "meals.db")
        self.g = Gardening(self.store, self.dir, "a@example.invalid", "x", base_url=url,
                           ntfy_url=url + "/ntfy", weather_url=url + "/forecast")

    def test_plant_then_replace_and_clear(self):
        self.g.plant("P-T1", "tomato", "2027-05-01")
        self.g.plant("P-T1", "tomato", "2027-05-20", "Brandywine")
        self.assertEqual(self.g.plantings()["P-T1"]["planted_on"], "2027-05-20")
        self.g.clear("P-T1")
        self.assertEqual(self.g.plantings(), {})

    def test_bad_input(self):
        for call in (lambda: self.g.plant("Z-9", "kale"), lambda: self.g.plant("S-K1", "nope"),
                     lambda: self.g.add_harvest("kale", -1, "lb"), lambda: self.g.add_harvest("kale", 1, "ton")):
            self.assertRaises(ValueError, call)

    def test_ripe_crops_suggest_fresh_recipes_without_mammal_meat(self):
        self.g.add_harvest("tomato", 2, "lb")
        names = {r["name"] for r in self.g.suggestions(self.g.ripe())}
        self.assertEqual(names, {"Tomato salad", "Bacon tomato toast"})
        self.assertTrue(all(r["link"].startswith("paprika3://recipes/")
                            for r in self.g.suggestions(self.g.ripe())))

    def test_cook_counts_come_from_the_meal_log(self):
        self.store.insert_many([{"date": date.today().isoformat(), "slot": "Dinner",
                                 "dish": "Salad", "recipe_uid": "AAAAAAAA-1"}])
        self.assertEqual(self.g.cook_counts()["tomato"], 1)

    def test_pantry_preview_writes_nothing_then_add_and_combine(self):
        preview, _ = self.g.pantry_change("tomato", 2, "lb")
        self.assertEqual((preview["action"], Fake.pantry), ("create", []))
        self.g.pantry_add(crop="tomato", qty=2, unit="lb")
        self.assertEqual(self.g.pantry_add(crop="tomato", qty=1, unit="lb")["to"], "3 lb")
        self.assertEqual(len(Fake.pantry), 1)
        item = self.g.pantry()["items"][0]
        self.assertTrue(item["garden"])
        self.g.pantry_used(item["uid"])
        self.assertEqual(self.g.pantry()["items"], [])

    def test_ping_once_per_event(self):
        self.g.plant("P-T1", "tomato")
        self.assertGreater(self.g.ping(), 0)
        self.assertIn("Frost risk", Fake.pings[0])
        self.assertEqual(self.g.ping(), 0)

    def test_garden_is_part_of_the_database_backup(self):
        self.g.add_harvest("kale", 1, "bunch")
        copy = self.store.snapshot_bytes()
        self.g.delete_harvest(1)
        self.store.restore_bytes(copy)
        self.assertEqual(len(self.g.harvests()["recent"]), 1)

    def test_web_routes(self):
        app = make_server("127.0.0.1", 0, self.store, "tok-tok-tok-tok-1234", lambda: {}, garden=self.g)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)

        def call(path, body=None, token="tok-tok-tok-tok-1234"):
            req = urllib.request.Request(f"http://127.0.0.1:{app.server_port}{path}",
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)

        self.assertEqual(call("/api/garden", token="wrong")[0], 401)
        self.assertEqual(call("/api/garden/plant", {"slot": "S-K1", "crop": "kale"})[0], 200)
        self.assertEqual(call("/api/garden/plant", {"slot": "Z", "crop": "kale"})[0], 400)
        code, out = call("/api/garden")
        self.assertEqual(code, 200)
        self.assertEqual(out["recipe_count"], 4)


if __name__ == "__main__":
    unittest.main()
