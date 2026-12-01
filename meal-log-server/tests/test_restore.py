import base64, gzip, json, sys, tempfile, threading, time, unittest, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import backup as bk, restore as rs
from app.store import Store
from app.web import make_server

A, B = "AAAAAAAA-1111-2222-3333-444444444444", "BBBBBBBB-1111-2222-3333-444444444444"
PHOTO = b"\xff\xd8\xff photo"
M = lambda n, d, t, name, rec=None: {"uid": f"meal-{n:04d}", "date": f"{d} 00:00:00", "type": t, "name": name,
                                      "recipe_uid": rec, "deleted": False, "order_flag": 0}


class Fake(BaseHTTPRequestHandler):
    st = {}
    def log_message(self, *a): pass
    def _send(self, code, obj=None):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def _name(self):
        parts = [p for p in self.path.split("/") if p]
        return ("recipe", parts[-1]) if parts[-2] == "recipe" else (parts[-1], None)
    def do_GET(self):
        st = self.st; st["active"] += 1; st["max_active"] = max(st["max_active"], st["active"])
        try:
            if self.path.startswith("/photo/"):
                self.send_response(200); self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(PHOTO))); self.end_headers(); return self.wfile.write(PHOTO)
            name, uid = self._name()
            if name == "recipe":
                return self._send(200, {"result": st["recipe_docs"][uid]})
            if name == "recipes":
                return self._send(200, {"result": st["live"]["recipes"]})
            if name in st["live"]:
                return self._send(200, {"result": st["live"][name]})
            self._send(404)
        finally:
            st["active"] -= 1
    def do_POST(self):
        st = self.st; st["active"] += 1; st["max_active"] = max(st["max_active"], st["active"])
        try:
            n = int(self.headers["Content-Length"]); raw = self.rfile.read(n)
            st["auth"].append(self.headers.get("Authorization", ""))
            body = raw.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
            data = json.loads(gzip.decompress(body))
            name, uid = self._name()
            st["posts"].append((name, uid, data))
            if name in st["reject"]: return self._send(404)
            if name in st["blackhole"]: return self._send(200, {"result": True})
            if name == "recipe":
                st["live"]["recipes"].append({"uid": uid, "hash": data["hash"]}); st["recipe_docs"][uid] = data
            else:
                st["live"].setdefault(name, []).extend(data)
            self._send(200, {"result": True})
        finally:
            st["active"] -= 1


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        rec = lambda u, nm, h, ph: {"uid": u, "name": nm, "hash": h, "ingredients": "x",
                                    **({"photo_url": f"{self.base}/photo/{u}.jpg", "photo_hash": "p"} if ph else {})}
        meals = [M(1, "2026-11-24", 2, "Soup", A), M(2, "2026-11-25", 2, "Toast", B), M(3, "2026-11-26", 2, "Stew")]
        full = {"recipes": [{"uid": A, "hash": "h1"}, {"uid": B, "hash": "h2"}], "meals": meals,
                "categories": [{"uid": "cat-0001", "name": "Soups"}, {"uid": "cat-0002", "name": "Quick"}],
                "status": {"recipes": 1, "meals": 1, "categories": 1}}
        Fake.st = {"live": json.loads(json.dumps(full)), "recipe_docs": {A: rec(A, "Soup", "h1", True), B: rec(B, "Toast", "h2", False)},
                   "posts": [], "auth": [], "active": 0, "max_active": 0, "reject": set(), "blackhole": set()}
        d = Path(tempfile.mkdtemp())
        self.b = bk.Backup(d, "me@example.com", "s3cret-pw", self.base, pause=0, sleep=lambda s: None, photos=True)
        r = self.b.run(); self.assertTrue(r["ok"], r)
        self.bid = r["point"]
        # now Paprika "loses" data: one recipe, two meals, one category; one meal differs
        L = Fake.st["live"]
        L["recipes"] = [x for x in L["recipes"] if x["uid"] != A]
        L["meals"] = [dict(L["meals"][1], name="Toast (edited)")]
        L["categories"] = [L["categories"][0]]
        Fake.st["posts"].clear(); Fake.st["auth"].clear(); Fake.st["max_active"] = 0
        rs.STATE.update(running=False, last=None, progress={})
    def tearDown(self): self.srv.shutdown(); self.srv.server_close()

    def wait(self):
        for _ in range(400):
            if not rs.STATE["running"]: return rs.STATE["last"]
            time.sleep(0.02)
        self.fail("restore did not finish")

    def row(self, plan, name): return next(c for c in plan["collections"] if c["name"] == name)

    def test_preview_is_add_only_and_sends_nothing(self):
        p = rs.preview(self.b, self.bid)
        self.assertEqual((self.row(p, "recipes")["add"], self.row(p, "meals")["add"], self.row(p, "meals")["changed"],
                          self.row(p, "categories")["add"]), (1, 2, 1, 1))
        self.assertEqual(p["will_add"], 4)
        self.assertEqual(Fake.st["posts"], [])
        self.assertNotIn("s3cret", json.dumps(p))

    def test_restore_writes_missing_only_in_order_and_one_at_a_time(self):
        p = rs.preview(self.b, self.bid)
        rs.start(self.b, self.bid, p["will_add"], False); res = self.wait()
        self.assertTrue(res["ok"], res); self.assertEqual((res["written"], res["confirmed"]), (4, 4))
        names = [x[0] for x in Fake.st["posts"]]
        self.assertEqual(names, ["categories", "recipe", "meals", "meals"])   # parents first
        rec = next(d for n, u, d in Fake.st["posts"] if n == "recipe")
        self.assertEqual(base64.b64decode(rec["photo_data"]), PHOTO); self.assertNotIn("photo_url", rec)
        sent = [d[0]["uid"] for n, u, d in Fake.st["posts"] if n == "meals"]
        self.assertNotIn("meal-0002", sent)                                 # edited entry never touched
        self.assertEqual(Fake.st["max_active"], 1)
        self.assertTrue(all(a.startswith("Basic ") for a in Fake.st["auth"]))
        self.assertNotIn("s3cret", json.dumps(res))
        again = rs.preview(self.b, self.bid); self.assertEqual(again["will_add"], 0)

    def test_checkboxes_only_selected_lists(self):
        p = rs.preview(self.b, self.bid, only={"meals"})
        self.assertEqual(p["will_add"], 2); self.assertTrue(self.row(p, "meals")["selected"]); self.assertFalse(self.row(p, "recipes")["selected"])
        with self.assertRaises(ValueError): rs.start(self.b, self.bid, 4, False, {"meals"})  # count of the other plan
        rs.start(self.b, self.bid, 2, False, {"meals"}); res = self.wait()
        self.assertEqual({n for n, u, d in Fake.st["posts"]}, {"meals"}); self.assertEqual(res["written"], 2)

    def test_list_that_silently_ignores_writes_is_skipped_after_one_try(self):
        Fake.st["blackhole"].add("meals")
        rs.start(self.b, self.bid, 4, False); res = self.wait()
        meals = next(r for r in res["report"] if r["name"] == "meals")
        self.assertEqual((meals["written"], meals["confirmed"]), (1, 0)); self.assertIn("did not appear", meals["note"])
        self.assertEqual(len([1 for n, u, d in Fake.st["posts"] if n == "meals"]), 1)
        self.assertEqual(next(r for r in res["report"] if r["name"] == "recipes")["confirmed"], 1)  # others unaffected

    def test_list_that_rejects_writes_is_skipped_and_run_continues(self):
        Fake.st["reject"].add("categories")
        rs.start(self.b, self.bid, 4, False); res = self.wait()
        cat = next(r for r in res["report"] if r["name"] == "categories")
        self.assertEqual(cat["written"], 0); self.assertIn("HTTP 404", cat["note"])
        self.assertEqual(res["confirmed"], 3)

    def test_deleted_in_paprika_comes_back_only_when_asked(self):
        Fake.st["live"]["meals"].append(dict(M(1, "2026-11-24", 2, "Soup", A), deleted=True))
        self.assertEqual(self.row(rs.preview(self.b, self.bid), "meals")["deleted"], 1)
        self.assertEqual(rs.preview(self.b, self.bid)["will_add"], 3)
        self.assertEqual(rs.preview(self.b, self.bid, True)["will_add"], 4)

    def test_refused_while_backup_runs_and_endpoints(self):
        srv = make_server("127.0.0.1", 0, Store(Path(tempfile.mkdtemp()) / "m.db"), "t" * 20,
                          lambda force=False: {"ok": True}, backup=self.b)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        def call(path, method="GET", token="t" * 20):
            rq = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}", method=method,
                                        headers={"Authorization": "Bearer " + token})
            try:
                with urllib.request.urlopen(rq) as r: return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
        base = f"/api/backups/{self.bid}/restore-paprika"
        self.assertEqual(call(base, token="bad")[0], 401)
        c, j = call(base + "?only=meals"); self.assertEqual((c, j["will_add"]), (200, 2))
        self.assertEqual(call(base + "?confirm=9", "POST")[0], 409)         # wrong count
        self.b.running = True
        try: self.assertEqual(call(base)[0], 409)
        finally: self.b.running = False
        c, j = call(base + "?only=meals&confirm=2", "POST"); self.assertEqual((c, j["started"]), (202, True))
        res = self.wait(); self.assertEqual(res["written"], 2)
        self.assertEqual(call("/api/restore/status")[1]["last"]["written"], 2)
        self.assertEqual(call("/api/backups/2000-01-01T000000Z/restore-paprika")[0], 404)
        srv.shutdown()


if __name__ == "__main__":
    unittest.main()
