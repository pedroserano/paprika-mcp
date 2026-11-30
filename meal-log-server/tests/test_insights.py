import sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.store import Store

U = "12345678-1234-1234-1234-123456789012"
R = lambda d, dish, kind="dish", tags=(), prot=None, veg=None, slot="Dinner", uid=None: dict(
    date=d, slot=slot, dish=dish, kind=kind, tags=list(tags), protein=prot, vegetarian=veg, recipe_uid=uid)


class Insights(unittest.TestCase):
    def setUp(self):
        self.s = Store(Path(tempfile.mkdtemp()) / "m.db")
        rows = [R("2020-01-07", "Tacos", tags=["Tacos"], uid=U), R("2020-01-14", "Tacos", tags=["Tacos"]),
                R("2020-01-15", "Tacos", tags=["Tacos"]), R("2020-02-01", "Pizza", tags=["Pizza"], veg="yes"),
                R("2020-02-02", "Pizza", tags=["Pizza"], veg="yes"), R("2020-02-03", "Soup", prot="Chicken", veg="no"),
                R("2020-02-04", "Old Dish"), R("2022-06-01", "Tacos", tags=["Tacos"]),
                R("2022-06-01", "Mojito", kind="drink"), R("2022-06-01", "Dentist", kind="note"),
                R("2020-03-01", "Lunch thing", slot="Lunch")]
        self.s.insert_many(rows)
        self.k = self.s.insights()

    def test_summary_counts(self):
        S = self.k["summary"]
        self.assertEqual(S["dinner_nights"], 8)                 # distinct dinner days (note/drink rows share a day)
        self.assertEqual(S["dishes"], 5)                        # drinks and notes are not dishes
        self.assertEqual(S["drinks"], 1)
        self.assertEqual((S["taco_nights"], S["taco_tuesday_pct"]), (4, 50))   # 2020-01-07 and 2020-01-14 are Tuesdays
        self.assertEqual((S["top_dish"], S["top_nights"]), ("Tacos", 4))
        self.assertEqual(S["made_once_pct"], round(100 * 3 / 5))  # Soup, Old Dish, Lunch thing were planned once

    def test_sections(self):
        k = self.k
        self.assertEqual(k["top"][0]["uid"], U)                 # link target for the dish name
        self.assertEqual(k["weekday"][0]["Tue"], 3)             # 2020-01-07, 2020-01-14, 2020-02-04
        y = {r["year"]: r for r in k["years"]}
        self.assertEqual(y["2020"]["dinners"], 7); self.assertEqual(y["2022"]["tacos"], 1)
        self.assertEqual(y["2020"]["veg_share"], round(100 * 2 / 3))   # 2 yes of 3 known
        self.assertEqual(k["protein"]["keys"], ["Chicken"])
        self.assertEqual(k["comebacks"][0]["dish"], "Tacos")    # a 2020 to 2022 gap
        self.assertTrue(any(r["dish"] == "Tacos" and r["gap_years"] > 2 for r in k["comebacks"]))
        self.assertEqual(k["feasts"][0]["date"], "2022-06-01"); self.assertEqual(k["feasts"][0]["drinks"], 1)  # note excluded
        self.assertEqual(k["feasts"][0]["highlights"], [{"dish": "Tacos", "uid": U}])   # names carry their link
        self.assertEqual(len(k["by_month"]), 30)                # 2020-01 to 2022-06, gaps filled with zero
        self.assertEqual(self.s.stats()["vegetarian_pct"], round(100 * 2 / 3))

    def test_dishes_without_a_link_match_recipe_titles_by_name(self):
        V = "99999999-1111-2222-3333-444444444444"
        k = self.s.insights({"pizza": V, "old dish": "ambiguous-not-passed"})
        by = {r["dish"]: r for r in k["top"]}
        self.assertEqual(by["Tacos"]["uid"], U)                  # already linked by its meal rows: kept
        self.assertEqual(k["summary"]["linked_by_name"], 2)      # Pizza and Old Dish matched by title
        self.assertNotIn("Pizza", [r["dish"] for r in k["unlinked"]])
        self.assertEqual({r["dish"] for r in k["unlinked"]}, {"Soup", "Lunch thing"})
        self.assertEqual(self.s.insights()["summary"]["linked_by_name"], 0)   # no names given: nothing inferred

    def test_title_matching_handles_duplicates_and_curly_quotes(self):
        import json
        from app import backup as bk, web
        root = Path(tempfile.mkdtemp())
        def rec(uid, name, **kw):
            sha = bk.put_object(root, json.dumps({"uid": uid, "name": name, **kw}).encode())
            return uid, {"name": name, "obj": sha, "remote": True}
        recs = dict([rec("A0000000-1111-2222-3333-444444444444", "Chicken Parm", in_trash=True, rating=5),
                     rec("B0000000-1111-2222-3333-444444444444", "chicken  parm", rating=3),
                     rec("C0000000-1111-2222-3333-444444444444", "Chicken Parm", rating=5),
                     rec("D0000000-1111-2222-3333-444444444444", "Mom\u2019s Soup")])
        recs["E0000000-1111-2222-3333-444444444444"] = {"name": "Gone", "obj": "x", "remote": False}
        (root / "state.json").write_text(json.dumps({"recipes": recs, "collections": {}}))
        class B: pass
        b = B(); b.root = root
        names = web.recipe_names(b)
        self.assertEqual(names["chicken parm"], "C0000000-1111-2222-3333-444444444444")   # not trashed, best rated
        self.assertEqual(names["mom's soup"], "D0000000-1111-2222-3333-444444444444")
        self.assertNotIn("gone", names)                                                # removed from Paprika
        self.assertEqual(web.fill_uids([{"name": "MOM'S  soup"}], names)[0]["uid"], "D0000000-1111-2222-3333-444444444444")

    def test_odd_stored_ids_are_cleaned_or_ignored(self):
        from app.store import clean_uid
        self.assertEqual(clean_uid("paprika3://recipes/" + U + "/"), U)
        S = "EDBBC405-BD18-445B-9054-B8A53BFC8C96-613-0000004574939199"      # real shape: UUID plus the apps' suffix
        self.assertEqual(clean_uid(S), S); self.assertEqual(clean_uid("paprika3://recipes/" + S), S)
        self.assertIsNone(clean_uid("not-a-uid")); self.assertIsNone(clean_uid(None))
        s = Store(Path(tempfile.mkdtemp()) / "x.db")
        s.insert_many([R("2021-01-01", "Messy", uid="{" + U + "}"), R("2021-01-02", "Junk", uid="xyz")])
        by = {r["dish"]: r["uid"] for r in s.insights()["top"]}
        self.assertEqual((by["Messy"], by["Junk"]), (U, None))

    def test_future_planned_meals_are_not_recent_or_new(self):
        from datetime import date, timedelta
        S = "EDBBC405-BD18-445B-9054-B8A53BFC8C96-613-0000004574939199"
        t = date.today()
        s = Store(Path(tempfile.mkdtemp()) / "f.db")
        s.insert_many([R((t - timedelta(days=1)).isoformat(), "Cooked", uid=S), R((t + timedelta(days=9)).isoformat(), "Planned", uid=S)])
        st = s.stats()
        self.assertEqual([m["name"] for m in st["recent"]], ["Cooked"])
        self.assertEqual([m["name"] for m in st["new_dishes"]], ["Cooked"])
        self.assertEqual(st["recent"][0]["uid"], S)                       # full id kept, not cut to 36 characters
        self.assertEqual(st["streak"]["current"], 1)                      # the future day does not extend it
        self.assertEqual({r["dish"]: r["uid"] for r in s.insights()["top"]}["Cooked"], S)

    def test_empty_database(self):
        self.assertTrue(Store(Path(tempfile.mkdtemp()) / "e.db").insights()["empty"])


if __name__ == "__main__":
    unittest.main()
