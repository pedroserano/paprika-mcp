import json, sys, tempfile, threading, unittest, urllib.request, urllib.error
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import backup as bk, web
from app.store import Store
from app.web import make_server

R1, R2, R3 = ("A0000000-1111-2222-3333-444444444444", "B0000000-1111-2222-3333-444444444444",
              "C0000000-1111-2222-3333-444444444444")


class Links(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        recs = {}
        for uid, name in ((R1, "Mushroom Gorgonzola Risotto With Peas / Asparagus"), (R2, "Ribollita (Tuscan Bread Soup)"),
                          (R3, "Zahav's Hummus Tehina")):
            recs[uid] = {"name": name, "obj": bk.put_object(d / "bk", json.dumps({"uid": uid, "name": name}).encode()), "remote": True}
        (d / "bk").mkdir(exist_ok=True)
        (d / "bk" / "state.json").write_text(json.dumps({"recipes": recs, "collections": {}}))
        self.b = bk.Backup(d / "bk", "e", "p", "http://127.0.0.1:1", sleep=lambda s: None)
        self.s = Store(d / "m.db")
        self.s.insert_many([{"date": "2021-01-01", "slot": "Dinner", "dish": "Mushroom Risotto With Peas / Asparagus", "kind": "dish"},
                            {"date": "2021-02-01", "slot": "Dinner", "dish": "mushroom risotto with peas / asparagus", "kind": "dish"},
                            {"date": "2021-03-01", "slot": "Dinner", "dish": "Ribollita", "kind": "dish"},
                            {"date": "2021-04-01", "slot": "Dinner", "dish": "Handwritten note", "kind": "dish"}])
        self.srv = make_server("127.0.0.1", 0, self.s, "t" * 20, lambda force=False: {"ok": True}, backup=self.b)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
    def tearDown(self): self.srv.shutdown(); self.srv.server_close()

    def call(self, path, method="GET", body=None, token="t" * 20):
        rq = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(rq) as r: return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

    def test_search_finds_renamed_and_punctuated_titles(self):
        names = lambda q: [x["name"] for x in self.call("/api/recipes?q=" + urllib.request.quote(q))[1]["recipes"]]
        self.assertEqual(names("Ribollita"), ["Ribollita (Tuscan Bread Soup)"])
        self.assertEqual(names("Zahav’s Hummus ‘Tehina’"), ["Zahav's Hummus Tehina"])       # curly quotes ignored
        self.assertEqual(names("Mushroom Risotto With Peas / Asparagus")[0], "Mushroom Gorgonzola Risotto With Peas / Asparagus")  # partial match
        self.assertEqual(names("zzzz"), [])

    def test_link_is_kept_for_every_entry_and_shown_in_stats(self):
        self.assertEqual(self.call("/api/links", "POST", {"dish": "Mushroom Risotto With Peas / Asparagus", "uid": R1}), (200, {"linked": True, "rows_updated": 2}))
        self.assertEqual({m["recipe_uid"] for d in ("2021-01-01", "2021-02-01") for m in self.s.meals_for(d)}, {R1})
        self.assertIsNone(self.s.meals_for("2021-04-01")[0]["recipe_uid"])
        k = self.call("/api/insights")[1]
        self.assertEqual({r["dish"]: r["uid"] for r in k["top"]}["Mushroom Risotto With Peas / Asparagus"], R1)
        self.assertNotIn("Mushroom Risotto With Peas / Asparagus", [r["dish"] for r in k["unlinked"]])
        # a later sync that rewrites a day without the link gets it back
        self.s.replace_dates({"2021-01-01": [{"date": "2021-01-01", "slot": "Dinner", "dish": "Mushroom Risotto With Peas / Asparagus", "recipe_uid": None, "raw_type": 2, "order_flag": 0}]})
        self.s.apply_links()
        self.assertEqual(self.s.meals_for("2021-01-01")[0]["recipe_uid"], R1)

    def test_dismiss_as_not_a_recipe_and_restore(self):
        self.call("/api/links", "POST", {"dish": "Ribollita", "uid": R2})          # one real recipe, so the percentage can move
        before = self.call("/api/insights")[1]
        self.assertIn("Handwritten note", [r["dish"] for r in before["unlinked"]])
        lp = before["summary"]["linked_pct"]
        self.assertEqual(self.call("/api/ignore", "POST", {"dish": "handwritten NOTE"})[1]["changed"], True)   # case ignored
        after = self.call("/api/insights")[1]
        self.assertNotIn("Handwritten note", [r["dish"] for r in after["unlinked"]])
        self.assertEqual([d["dish"] for d in after["dismissed"]], ["Handwritten note"])
        self.assertEqual(after["unlinked_total"], before["unlinked_total"] - 1)
        self.assertGreater(after["summary"]["linked_pct"], lp)                  # a note is not a recipe: not counted against linking
        self.assertEqual(self.call("/api/ignore", "POST", {"dish": "Handwritten note", "ignore": False})[1]["changed"], True)
        self.assertIn("Handwritten note", [r["dish"] for r in self.call("/api/insights")[1]["unlinked"]])
        self.assertEqual(self.call("/api/ignore", "POST", {"dish": ""})[0], 400)
        self.assertEqual(self.call("/api/ignore", "POST", {"dish": "x"}, token="bad")[0], 401)

    def test_stop_endpoint(self):
        self.assertEqual(self.call("/api/backup/cancel", "POST")[0], 409)          # nothing running
        self.assertEqual(self.call("/api/backup/cancel", "POST", token="bad")[0], 401)
        self.b.running = True
        try: self.assertEqual(self.call("/api/backup/cancel", "POST"), (200, {"stopping": True}))
        finally: self.b.running = False; self.b._cancel.clear()

    def test_validation_and_auth(self):
        self.assertEqual(self.call("/api/links", "POST", {"dish": "x", "uid": "not-a-recipe"})[0], 400)
        self.assertEqual(self.call("/api/links", "POST", {"dish": "", "uid": R1})[0], 400)
        self.assertEqual(self.call("/api/links", "POST", {"dish": "x", "uid": R1}, token="bad")[0], 401)
        self.assertEqual(self.call("/api/recipes?q=a", token="bad")[0], 401)
        self.assertTrue(self.s.remove_link("anything") is False)


if __name__ == "__main__":
    unittest.main()
