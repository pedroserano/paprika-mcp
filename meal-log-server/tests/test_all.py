import gzip, json, os, sys, tempfile, threading, unittest, urllib.error, urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import paprika
from app.daytext import build_entry, build_text, normalize_slot, slot_from_type
from app.main import next_run, SYNC_TZ
from app.store import Store, seed_if_empty
from app.web import make_server

UID = "AAAAAAAA-1111-2222-3333-444444444444"
UID2 = "BBBBBBBB-1111-2222-3333-444444444444"


def tmp_store():
    d = tempfile.mkdtemp()
    return Store(Path(d) / "t.db"), d


class SlotAndText(unittest.TestCase):
    def test_slot_mapping(self):
        self.assertEqual([slot_from_type(i) for i in range(4)], ["Breakfast", "Lunch", "Dinner", "Snack"])
        self.assertEqual(slot_from_type("2"), "Dinner")
        for bad in (4, -1, None, "x"):
            with self.assertRaises(ValueError):
                slot_from_type(bad)
        self.assertEqual(normalize_slot(" dinner "), "Dinner")

    def test_text(self):
        meals = [{"slot": "Dinner", "dish": "Soup", "recipe_uid": UID},
                 {"slot": "Breakfast", "dish": "Toast", "recipe_uid": None}]
        self.assertEqual(build_text("2026-01-02", meals),
                         f"# Meals, Fri Jan 2, 2026\n\n**Breakfast**\n\n- Toast\n\n**Dinner**\n\n- [Soup](paprika3://recipes/{UID})\n")
        e = build_entry("2026-01-02", meals)
        self.assertEqual(set(e), {"date", "title", "text", "tags", "tags_text", "creationDate"})
        self.assertEqual(e["tags_text"].split("\n"), e["tags"])
        self.assertTrue(e["creationDate"].startswith("2026-01-02T18:30:00-05:00"))
        self.assertEqual(e["title"], "Meals, Fri Jan 2, 2026")


class DayOneSample(unittest.TestCase):
    """Reproduces the real entry of Sat Jun 18, 2022 (screenshot from Day One)."""
    def test_matches_real_entry(self):
        L = "11111111-1111-1111-1111-111111111111"
        M = "22222222-2222-2222-2222-222222222222"
        meals = [
            {"slot": "Lunch", "dish": "Best Chicken Salad", "recipe_uid": L, "kind": "dish",
             "protein": "Chicken", "cuisine": "Kentucky/Southern", "tags": "[]"},
            {"slot": "Dinner", "dish": "Grilled Lobster Tail", "recipe_uid": M, "kind": "dish",
             "protein": "Shrimp & shellfish", "cuisine": "", "tags": '["Grill & burgers"]'},
            {"slot": "Dinner", "dish": "Salmon burgers", "recipe_uid": None, "kind": "dish",
             "protein": "Fish", "cuisine": "", "tags": '["Grill & burgers"]'},
            {"slot": "Dinner", "dish": "Vegetables", "recipe_uid": None, "kind": "dish",
             "protein": "", "cuisine": "", "tags": "[]"},
            {"slot": "Dinner", "dish": "Reminder to buy ice", "recipe_uid": None, "kind": "note",
             "protein": "", "cuisine": "", "tags": "[]"}]
        e = build_entry("2022-06-18", meals)
        self.assertEqual(e["title"], "Meals, Sat Jun 18, 2022")
        self.assertEqual(e["text"], (
            "# Meals, Sat Jun 18, 2022\n\n**Lunch**\n\n"
            f"- [Best Chicken Salad](paprika3://recipes/{L})\n\n**Dinner**\n\n"
            f"- [Grilled Lobster Tail](paprika3://recipes/{M})\n- Salmon burgers\n- Vegetables\n"
            "- Reminder to buy ice\n"))
        self.assertEqual(e["tags"], ["chicken", "dinner", "fish", "grill & burgers", "kentucky/southern",
                                     "lunch", "paprika", "shrimp & shellfish"])
        self.assertTrue(e["creationDate"].startswith("2022-06-18T18:30:00-04:00"))


class Seed(unittest.TestCase):
    def test_seed_join_priority(self):
        st, d = tmp_store()
        sd = Path(d) / "seed"; sd.mkdir()
        rows = [{"date": "2026-01-02", "slot": "dinner", "dish": n, "kind": "home", "protein": "beef", "cuisine": "X", "themes": ["a"]}
                for n in ("Looked Up", "Overridden", "No Link", "Both", "Unknown")]
        rows.append({"date": "bad", "slot": "Dinner", "dish": "Bad"})
        (sd / "meals_enriched.json").write_text(json.dumps(rows))
        (sd / "paprika_uid_lookup.csv").write_text(f"name,uid\nlooked up,{UID}\nOverridden,{UID}\nNo Link,{UID}\nBoth,{UID}\n")
        (sd / "overrides.tsv").write_text(f"overridden\t{UID2}\nboth\tpaprika3://recipes/{UID2}\n")
        (sd / "nolink.txt").write_text("no link\nboth\n")
        r = seed_if_empty(st, sd)
        self.assertEqual((r["rows"], r["skipped_bad_rows"], r["unlinked"]), (5, 1, 2))
        uids = {m["dish"]: m["recipe_uid"] for m in st.meals_for("2026-01-02")}
        self.assertEqual(uids, {"Looked Up": UID, "Overridden": UID2, "No Link": None, "Both": UID2, "Unknown": None})
        self.assertFalse(seed_if_empty(st, sd)["seeded"])  # idempotent


class RealFormat(unittest.TestCase):
    """Shape of the real meals_enriched.json: dict wrapping a list, five slot names,
    pipe-separated themes, vegetarian and as_planned fields. Rows here are synthetic."""
    def test_seed_real_shape_and_backfill(self):
        st, d = tmp_store()
        sd = Path(d) / "seed"; sd.mkdir()
        rows = [
            {"date": "2024-05-04", "slot": "Brunch/party", "dish": "Test Dip", "as_planned": "Test Dip",
             "kind": "dish", "themes": "Pasta|Corn", "protein": "", "cuisine": "Italian", "vegetarian": "yes"},
            {"date": "2024-05-05", "slot": "Snacks/dessert", "dish": "Test Cake", "as_planned": "Test Cake",
             "kind": "dish", "themes": "", "protein": "", "cuisine": "", "vegetarian": ""},
            {"date": "2024-05-06", "slot": "Other", "dish": "Test Soup", "as_planned": "Test Soup",
             "kind": "drink", "themes": "Soup", "protein": "", "cuisine": "", "vegetarian": "no"},
            {"date": "2024-05-07", "slot": "Dinner", "dish": "Test Stew", "as_planned": "Test Stew",
             "kind": "note", "themes": "", "protein": "", "cuisine": "", "vegetarian": ""}]
        (sd / "meals_enriched.json").write_text(json.dumps({"meta": 1, "meals": rows}))
        r = seed_if_empty(st, sd)  # no lookup files: all unlinked, nothing breaks
        self.assertEqual((r["rows"], r["skipped_bad_rows"], r["unlinked"]), (4, 0, 4))
        m = st.meals_for("2024-05-04")[0]
        self.assertEqual((m["slot"], json.loads(m["tags"]), m["vegetarian"]), ("Brunch/party", ["Pasta", "Corn"], "yes"))
        self.assertEqual(st.meals_for("2024-05-05")[0]["slot"], "Snacks/dessert")
        # A later pull links the older row by dish name.
        out = paprika.apply_pull(st, [{"uid": "1", "recipe_uid": UID, "date": "2026-01-01", "type": 2,
                                       "name": "test dip", "deleted": False}])
        self.assertEqual(out["links_backfilled"], 1)
        self.assertEqual(st.meals_for("2024-05-04")[0]["recipe_uid"], UID)
        self.assertEqual(st.meals_for("2026-01-01")[0]["recipe_uid"], UID)

    def test_text_orders_extra_slots(self):
        meals = [{"slot": "Snacks/dessert", "dish": "B", "recipe_uid": None},
                 {"slot": "Brunch/party", "dish": "A", "recipe_uid": None},
                 {"slot": "Dinner", "dish": "C", "recipe_uid": None}]
        t = build_text("2024-05-04", meals)
        self.assertLess(t.index("**Brunch/party**"), t.index("**Dinner**"))
        self.assertLess(t.index("**Dinner**"), t.index("**Snacks/dessert**"))
        self.assertEqual(normalize_slot("snacks"), "Snack")
        self.assertEqual(normalize_slot("Brunch/Party"), "Brunch/party")


class Upsert(unittest.TestCase):
    def test_replace_keeps_other_dates_and_inherits(self):
        st, _ = tmp_store()
        st.insert_many([
            {"date": "2026-01-01", "slot": "Dinner", "dish": "Old", "protein": "fish", "cuisine": "Thai", "tags": ["x"], "kind": "home"},
            {"date": "2026-01-02", "slot": "Dinner", "dish": "Soup", "protein": "bean", "cuisine": "French", "tags": ["y"], "kind": "home"},
            {"date": "2026-01-02", "slot": "Lunch", "dish": "Gone"}])
        r = st.replace_dates({"2026-01-02": [{"date": "2026-01-02", "slot": "Dinner", "dish": "soup", "recipe_uid": UID}]})
        self.assertEqual((r["rows_replaced"], r["rows_inserted"]), (2, 1))
        self.assertEqual(len(st.meals_for("2026-01-01")), 1)
        (m,) = st.meals_for("2026-01-02")
        self.assertEqual((m["recipe_uid"], m["protein"], m["cuisine"], m["source"]), (UID, "bean", "French", "paprika"))

    def test_parse_skips_deleted_and_reports_bad(self):
        by, rep = paprika.parse_meals([
            {"uid": "1", "recipe_uid": UID, "date": "2026-01-02 00:00:00", "type": 2, "name": "A", "deleted": False},
            {"uid": "2", "date": "2026-01-02", "type": 2, "name": "B", "deleted": True},
            {"uid": "3", "date": "2026-01-02", "type": 9, "name": "C", "deleted": False},
            {"uid": "4", "date": "nope", "type": 1, "name": "D"}, "junk"])
        self.assertEqual([r["dish"] for r in by["2026-01-02"]], ["A"])
        self.assertEqual((rep["deleted_skipped"], len(rep["errors"])), (1, 3))

    def test_repeat_sync_writes_only_changes(self):
        st, _ = tmp_store()
        E = [{"uid": "1", "recipe_uid": UID, "date": "2026-02-03", "type": 2, "name": "Soup"},
             {"uid": "2", "recipe_uid": None, "date": "2026-02-04", "type": 2, "name": "Banana Bread"},
             {"uid": "3", "recipe_uid": UID2, "date": "2026-02-05", "type": 0, "name": "Toast"}]
        first = paprika.apply_pull(st, E)
        self.assertEqual((first["dates_changed"], first["rows_inserted"]), (3, 3))
        ids = {d: [m["id"] for m in st.meals_for(d)] for d in ("2026-02-03", "2026-02-04", "2026-02-05")}
        # A link back-filled onto the free-text Banana Bread must not look like a change.
        with st.conn() as c:
            c.execute("UPDATE meals SET recipe_uid=? WHERE dish='Banana Bread'", (UID,))
        again = paprika.apply_pull(st, E)
        self.assertEqual((again["dates_changed"], again["dates_unchanged"], again["rows_inserted"],
                          again["rows_replaced"]), (0, 3, 0, 0))
        self.assertEqual(ids, {d: [m["id"] for m in st.meals_for(d)] for d in ids})  # untouched rows
        E2 = [dict(E[0]), dict(E[1]), dict(E[2], name="Oatmeal")]  # one day changed in Paprika
        third = paprika.apply_pull(st, E2)
        self.assertEqual((third["dates_changed"], third["dates_unchanged"]), (1, 2))
        self.assertEqual(ids["2026-02-03"], [m["id"] for m in st.meals_for("2026-02-03")])
        self.assertEqual([m["dish"] for m in st.meals_for("2026-02-05")], ["Oatmeal"])

    def test_empty_name_with_recipe_is_a_warning(self):
        st, _ = tmp_store()
        st.insert_many([{"date": "2024-01-01", "slot": "Dinner", "dish": "Known Soup", "recipe_uid": UID}])
        out = paprika.apply_pull(st, [
            {"uid": "1", "recipe_uid": UID, "date": "2026-01-01", "type": 2, "name": "", "deleted": False},
            {"uid": "2", "recipe_uid": UID2, "date": "2026-01-01", "type": 2, "name": " ", "deleted": False},
            {"uid": "3", "recipe_uid": None, "date": "2026-01-01", "type": 2, "name": "", "deleted": False}])
        self.assertEqual(len(out["warnings"]), 2); self.assertEqual(len(out["errors"]), 1)  # only the no-recipe one
        dishes = sorted(m["dish"] for m in st.meals_for("2026-01-01"))
        self.assertEqual(dishes, ["(unnamed recipe)", "Known Soup"])

    def test_empty_pull_changes_nothing(self):
        st, _ = tmp_store()
        st.insert_many([{"date": "2026-01-01", "slot": "Dinner", "dish": "Keep"}])
        r = paprika.apply_pull(st, [])
        self.assertTrue(r["errors"]); self.assertEqual(st.count(), 1)


class FakePaprika(BaseHTTPRequestHandler):
    meals_payload = None; gz = False; login_ok = True; calls = []; active = 0; max_active = 0; status = None
    accept = {("/api/v1/sync/meals/", "Basic"), ("/api/v1/sync/meals/", "Bearer"), ("/api/v2/sync/meals/", "Bearer")}
    def log_message(self, *a): pass
    def _out(self, obj, gz=False):
        b = json.dumps(obj).encode()
        if gz: b = gzip.compress(b)
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        cls = FakePaprika; cls.active += 1; cls.max_active = max(cls.max_active, cls.active)
        n = int(self.headers.get("Content-Length", 0)); body = self.rfile.read(n).decode()
        cls.calls.append(("POST", self.path, self.headers.get("Authorization", "")[:5], "email=" in body and "password=" in body))
        if self.path == "/api/v1/account/login/" and cls.login_ok:
            self._out({"result": {"token": "tok123"}})
        else:
            self.send_response(401); self.send_header("Content-Length", "0"); self.end_headers()
        cls.active -= 1
    def do_GET(self):
        cls = FakePaprika; cls.active += 1; cls.max_active = max(cls.max_active, cls.active)
        auth = self.headers.get("Authorization", "")
        cls.calls.append(("GET", self.path, auth))
        if self.path == "/api/v1/sync/status/":
            if cls.status is None:
                self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers()
            else:
                self._out({"result": cls.status})
            cls.active -= 1
            return
        if (self.path, auth.split(" ")[0]) not in cls.accept:
            self.send_response(401 if self.path.startswith("/api/v1") else 404)
            self.send_header("Content-Length", "0"); self.end_headers()
        else:
            self._out(cls.meals_payload, cls.gz)
        cls.active -= 1


class PullAgainstFake(unittest.TestCase):
    def setUp(self):
        FakePaprika.calls = []; FakePaprika.login_ok = True; FakePaprika.gz = False; FakePaprika.status = None
        FakePaprika.accept = {("/api/v1/sync/meals/", "Basic"), ("/api/v1/sync/meals/", "Bearer"),
                              ("/api/v2/sync/meals/", "Bearer")}
        FakePaprika.max_active = 0
        self.srv = HTTPServer(("127.0.0.1", 0), FakePaprika)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.st, _ = tmp_store()
    def tearDown(self): self.srv.shutdown()

    ENTRIES = [{"uid": "1", "recipe_uid": UID, "date": "2026-02-03 00:00:00", "type": 2, "name": "Soup", "deleted": False},
               {"uid": "2", "recipe_uid": None, "date": "2026-02-03 00:00:00", "type": 0, "name": "Toast", "deleted": False}]

    def test_plain_list_gzip_and_wrapped(self):
        for n, (payload, gz) in enumerate(((self.ENTRIES, False), ({"result": self.ENTRIES}, True))):
            FakePaprika.meals_payload, FakePaprika.gz = payload, gz
            r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["rows_inserted"], 2 if n == 0 else 0)  # second pull: nothing changed
        self.assertEqual(len(self.st.meals_for("2026-02-03")), 2)
        self.assertEqual(r["auth"], "v1 basic")
        meal_calls = [c for c in FakePaprika.calls if "status" not in c[1]]
        self.assertEqual(meal_calls[0][:2], ("GET", "/api/v1/sync/meals/"))  # no login needed
        self.assertTrue(meal_calls[0][2].startswith("Basic "))
        self.assertEqual(FakePaprika.max_active, 1)  # never concurrent

    def meal_gets(self):
        return [c for c in FakePaprika.calls if c[0] == "GET" and "/sync/meals/" in c[1]]

    def test_unchanged_counter_skips_the_download(self):
        FakePaprika.meals_payload = self.ENTRIES
        FakePaprika.status = {"meals": 100, "recipes": 5}
        r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)
        self.assertTrue(r["ok"], r); self.assertNotIn("skipped", r); self.assertEqual(len(self.meal_gets()), 1)
        r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)     # counter unchanged
        self.assertTrue(r["ok"] and r["skipped"], r); self.assertEqual(len(self.meal_gets()), 1)
        FakePaprika.status = {"meals": 101}                                      # something changed in Paprika
        r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)
        self.assertNotIn("skipped", r); self.assertEqual(len(self.meal_gets()), 2)
        r = paprika.run_sync(self.st, "me@example.com", "pw", self.base, force=True)   # force always pulls
        self.assertNotIn("skipped", r); self.assertEqual(len(self.meal_gets()), 3)
        meta = self.st.get_meta("meals_sync"); meta["at"] -= 8 * 24 * 3600          # last full pull over a week ago
        self.st.set_meta("meals_sync", meta)
        r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)
        self.assertNotIn("skipped", r); self.assertEqual(len(self.meal_gets()), 4)

    def test_status_unavailable_falls_back_to_full_pull(self):
        FakePaprika.meals_payload = self.ENTRIES; FakePaprika.status = None      # status endpoint 404s
        for _ in range(2):
            r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)
            self.assertTrue(r["ok"], r); self.assertNotIn("skipped", r)
            self.assertTrue(any("status unavailable" in w for w in r["warnings"]))
        self.assertEqual(len(self.meal_gets()), 2)

    def test_failed_pull_is_not_remembered_as_done(self):
        FakePaprika.status = {"meals": 7}; FakePaprika.meals_payload = {"bad": 1}
        self.assertFalse(paprika.run_sync(self.st, "me@example.com", "pw", self.base)["ok"])
        FakePaprika.meals_payload = self.ENTRIES
        r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)         # same counter, but must retry
        self.assertTrue(r["ok"] and "skipped" not in r, r)

    def test_falls_back_to_token_then_v2(self):
        FakePaprika.meals_payload = self.ENTRIES
        FakePaprika.accept = {("/api/v1/sync/meals/", "Bearer")}  # Basic rejected, like the real 401
        r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)
        self.assertTrue(r["ok"], r); self.assertEqual(r["auth"], "v1 token")
        kinds = [(c[0], c[1]) for c in FakePaprika.calls if "status" not in c[1]]
        self.assertEqual(kinds, [("GET", "/api/v1/sync/meals/"), ("POST", "/api/v1/account/login/"),
                                 ("GET", "/api/v1/sync/meals/")])
        self.assertEqual([c for c in FakePaprika.calls if "status" not in c[1]][2][2], "Bearer tok123")
        FakePaprika.calls = []
        FakePaprika.accept = {("/api/v2/sync/meals/", "Bearer")}
        r = paprika.run_sync(self.st, "me@example.com", "pw", self.base)
        self.assertEqual(r["auth"], "v2 token")

    def test_all_rejected_lists_attempts(self):
        FakePaprika.accept = set()
        r = paprika.run_sync(self.st, "me@example.com", "s3cret-pw", self.base)
        self.assertFalse(r["ok"])
        self.assertIn("v1 basic: HTTP 401", r["errors"][0]); self.assertIn("v2 token: HTTP 404", r["errors"][0])
        self.assertNotIn("s3cret-pw", json.dumps(r))

    def test_failures_are_loud_and_leak_no_secrets(self):
        FakePaprika.login_ok = False
        FakePaprika.accept = set()
        r = paprika.run_sync(self.st, "me@example.com", "s3cret-pw", self.base)
        self.assertFalse(r["ok"]); self.assertIn("HTTP 401", r["errors"][0])
        self.assertNotIn("s3cret-pw", json.dumps(r)); self.assertNotIn("me@example.com", json.dumps(r))
        self.assertNotIn("s3cret-pw", json.dumps(self.st.last_sync()))
        FakePaprika.login_ok = True; FakePaprika.meals_payload = {"unexpected": 1}
        FakePaprika.accept = {("/api/v1/sync/meals/", "Basic")}
        r = paprika.run_sync(self.st, "a", "b", self.base)
        self.assertFalse(r["ok"]); self.assertIn("expected a list", r["errors"][0])
        self.assertFalse(paprika.run_sync(self.st, "", "", self.base)["ok"])


class Endpoints(unittest.TestCase):
    def setUp(self):
        self.st, _ = tmp_store()
        self.st.insert_many([
            {"date": "2026-01-02", "slot": "Dinner", "dish": "Soup", "recipe_uid": UID, "protein": "bean", "cuisine": "French"},
            {"date": "2026-01-02", "slot": "Breakfast", "dish": "Toast"},
            {"date": "2026-02-10", "slot": "Dinner", "dish": "Soup", "protein": "bean"}])
        self.synced = []
        self.srv = make_server("127.0.0.1", 0, self.st, "tok-tok-tok-tok-1234",
                               lambda: (self.synced.append(1), {"ok": True, "dates": 1, "errors": []})[1])
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
    def tearDown(self): self.srv.shutdown()

    def req(self, path, method="GET", token="tok-tok-tok-tok-1234"):
        r = urllib.request.Request(self.base + path, method=method, data=b"" if method == "POST" else None,
                                   headers={"Authorization": f"Bearer {token}"} if token is not None else {})
        try:
            with urllib.request.urlopen(r) as resp: return resp.status, resp.read()
        except urllib.error.HTTPError as e: return e.code, e.read()

    def test_auth(self):
        for p, m in (("/api/day/2026-01-02", "GET"), ("/api/stats", "GET"), ("/api/sync", "POST")):
            self.assertEqual(self.req(p, m, None)[0], 401)
            self.assertEqual(self.req(p, m, "wrong")[0], 401)
            self.assertEqual(self.req(p, m, "")[0], 401)  # "Bearer " with no token
        self.assertEqual(self.synced, [])
        code, body = self.req("/", token=None)
        self.assertEqual(code, 200); self.assertNotIn(b"http://", body); self.assertNotIn(b"https://", body)  # no CDN

    def test_day(self):
        code, body = self.req("/api/day/2026-01-02")
        j = json.loads(body); self.assertEqual(code, 200)
        self.assertIn(f"paprika3://recipes/{UID}", j["text"]); self.assertEqual(j["title"], "Meals, Fri Jan 2, 2026")
        self.assertEqual(self.req("/api/day/2026-03-03")[0], 404)
        self.assertEqual(self.req("/api/day/2026-13-45")[0], 400)
        self.assertEqual(self.req("/api/day")[0], 404)  # today: nothing recorded in fixture
        self.st.insert_many([{"date": datetime.now(SYNC_TZ).date().isoformat(), "slot": "Lunch", "dish": "Today"}])
        self.assertEqual(self.req("/api/day")[0], 200)

    def test_stats_and_sync(self):
        s = json.loads(self.req("/api/stats")[1])
        self.assertEqual(s["total"], 3); self.assertEqual({k: s["top_dishes"][0][k] for k in ("name", "count")}, {"name": "Soup", "count": 2}); self.assertIn("uid", s["top_dishes"][0])
        self.assertEqual(s["by_month"], [{"month": "2026-01", "count": 2}, {"month": "2026-02", "count": 1}])
        self.assertEqual(s["by_protein"][0], {"name": "bean", "count": 2})
        code, body = self.req("/api/sync", "POST")
        self.assertEqual((code, json.loads(body)["ok"], len(self.synced)), (200, True, 1))


class Schedule(unittest.TestCase):
    def test_next_run(self):
        a = next_run(datetime(2026, 11, 29, 10, 0, tzinfo=SYNC_TZ))
        self.assertEqual((a.day, a.hour, a.minute), (29, 23, 37))
        b = next_run(datetime(2026, 11, 29, 23, 37, tzinfo=SYNC_TZ))
        self.assertEqual((b.day, b.hour, b.minute), (30, 23, 37))


if __name__ == "__main__":
    unittest.main()
