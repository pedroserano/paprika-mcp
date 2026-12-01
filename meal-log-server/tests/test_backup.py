import base64, gzip, json, sys, tempfile, threading, time, unittest, urllib.request, urllib.error, zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import backup as bk
from app.store import Store
from app.web import make_server

PHOTO = b"\xff\xd8\xff fake jpeg bytes"
A, B, C = "AAAAAAAA-1111-2222-3333-444444444444", "BBBBBBBB-1111-2222-3333-444444444444", "CCCCCCCC-1111-2222-3333-444444444444"


class Fake(BaseHTTPRequestHandler):
    state = {}
    def log_message(self, *a): pass
    def _send(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        st = Fake.state; st["active"] += 1; st["max_active"] = max(st["max_active"], st["active"])
        st["calls"].append(self.path); st["auth"].append(self.headers.get("Authorization", ""))
        try:
            if self.path == "/slow":
                time.sleep(1.0); return self._send(200, b"{}")
            if self.path.startswith("/photo/"):
                return self._send(200, PHOTO, "image/jpeg")
            if st["fail_status"].get(self.path):
                code = st["fail_status"][self.path]; st["fail_status"][self.path] = 0 if st.get("once") else code
                return self._send(code, b"", extra={"Retry-After": "2"})
            if self.path == "/api/v1/sync/recipes/":
                return self._send(200, json.dumps({"result": st["list"]}).encode())
            if self.path.startswith("/api/v1/sync/recipe/"):
                uid = self.path.split("/")[-2]
                return self._send(200, json.dumps({"result": st["recipes"][uid]}).encode())
            name = self.path.split("/")[-2]
            if name in st["collections"]:
                return self._send(200, json.dumps({"result": st["collections"][name]}).encode())
            self._send(404)
        finally:
            st["active"] -= 1


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        def rec(uid, name, h, photo):
            r = {"uid": uid, "name": name, "hash": h, "ingredients": "1 cup x"}
            if photo: r.update(photo_url=f"{self.base}/photo/{uid}.jpg", photo_hash="ph-" + uid[:1])
            return r
        self.rec = rec
        Fake.state = {"calls": [], "auth": [], "active": 0, "max_active": 0, "fail_status": {},
                      "recipes": {A: rec(A, "Soup", "h1", True), B: rec(B, "Toast", "h2", False),
                                  C: rec(C, "Stew", "h3", False)},
                      "list": [{"uid": A, "hash": "h1"}, {"uid": B, "hash": "h2"}, {"uid": C, "hash": "h3"}],
                      "collections": {"categories": [{"uid": "cat1", "name": "Soups"}],
                                      "meals": [{"uid": "m1", "name": "Soup"}], "menus": [],
                                      "status": {"recipes": 1, "photos": 1, "categories": 1, "meals": 1, "menus": 1}}}
        self.dir = Path(tempfile.mkdtemp())
        self.sleeps = []
        self.b = bk.Backup(self.dir, "me@example.com", "s3cret-pw", self.base, pause=0.5, sleep=self.sleeps.append, photos=True)
    def tearDown(self): self.srv.shutdown(); self.srv.server_close()

    def latest(self): return bk.load_manifest(self.dir, bk.manifest_ids(self.dir)[0])
    def stored(self, uid): return json.loads(bk.read_object(self.dir, self.latest()["recipes"][uid]["obj"]))
    def recipe_calls(self): return [c for c in Fake.state["calls"] if "/sync/recipe/" in c]
    def bump(self, *keys):
        for k in keys: Fake.state["collections"]["status"][k] += 1
    def called(self, name): return [c for c in Fake.state["calls"] if c == f"/api/v1/sync/{name}/"]

    def test_photo_catch_up_for_recipes_saved_without_photo(self):
        self.b.run()
        sp = self.dir / "state.json"; st = json.loads(sp.read_text())
        st["recipes"][A].pop("photo_obj"); st["recipes"][A].pop("photo_ext")   # as if saved by older code
        sp.write_text(json.dumps(st))
        rep = bk.photo_report(self.dir)
        self.assertEqual((rep["with_photo_url"], rep["url_but_not_stored"], rep["photo_stored"]), (1, 1, 0))
        self.assertNotIn("http", json.dumps(rep))                      # counts and hosts only, no URLs
        r = self.b.run()                                               # counters unchanged, still repaired
        self.assertTrue(r["ok"], r); self.assertEqual(r["photos_new"], 1)
        self.assertEqual(bk.read_object(self.dir, self.latest()["recipes"][A]["photo_obj"]), PHOTO)
        self.assertEqual(bk.photo_report(self.dir)["url_but_not_stored"], 0)
        v = bk.verify(self.dir); self.assertEqual(v["warnings"], [])

    def test_https_probe_is_remembered_per_host_and_short(self):
        calls, timeouts = [], []
        class Resp:
            headers = {"Content-Type": "image/jpeg"}
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return PHOTO
        def fake(u, timeout=None):
            calls.append(u); timeouts.append(timeout)
            if u.startswith("https://"): raise bk.urllib.error.URLError("timed out")
            return Resp()
        real = bk.urllib.request.urlopen; bk.urllib.request.urlopen = fake
        try:
            b = bk.Backup(self.dir / "p", "e", "p", "https://www.paprikaapp.com", sleep=lambda s: None)
            self.assertEqual(b._photo("http://8.8.8.8/a.jpg")[0], PHOTO)
            self.assertEqual(b._photo("http://8.8.8.8/b.jpg")[0], PHOTO)
        finally:
            bk.urllib.request.urlopen = real
        self.assertEqual(calls, ["https://8.8.8.8/a.jpg", "http://8.8.8.8/a.jpg", "http://8.8.8.8/b.jpg"])  # https tried once per host
        self.assertEqual(timeouts[0], bk.HTTPS_PROBE_TIMEOUT); self.assertLessEqual(max(timeouts), 30)

    def test_old_failure_marks_are_cleared_once(self):
        self.b.run()
        sp = self.dir / "state.json"; st = json.loads(sp.read_text())
        st["recipes"][A].pop("photo_obj"); st["recipes"][A]["photo_failed_at"] = time.time()
        st.pop("photo_fix", None)                                            # as saved by the earlier version
        sp.write_text(json.dumps(st))
        self.assertEqual(self.b._photo_backlog(json.loads(sp.read_text())), [A])   # mark ignored: photo is retried now
        r = self.b.run(); self.assertTrue(r["ok"], r); self.assertEqual(r["photos_new"], 1)
        self.assertEqual(json.loads(sp.read_text())["photo_fix"], 2)

    def test_failed_photo_is_not_retried_every_run(self):
        Fake.state["list"][0]["hash"] = "h1"
        self.b.run()
        sp = self.dir / "state.json"; st = json.loads(sp.read_text())
        st["recipes"][A].pop("photo_obj"); st["recipes"][A]["photo_failed_at"] = time.time()
        sp.write_text(json.dumps(st))
        self.assertEqual(self.b._photo_backlog(json.loads(sp.read_text())), [])
        v = bk.verify(self.dir, self.latest()["id"])                  # point still holds its photo: no warning
        self.assertEqual(v["warnings"], [])

    def test_read_timeout_is_a_retryable_network_error_not_a_crash(self):
        old = bk.paprika.TIMEOUT; bk.paprika.TIMEOUT = 0.2
        try:
            with self.assertRaises(bk.PaprikaNetwork) as cm:
                bk.paprika._call(urllib.request.Request(self.base + "/slow"), "slow")
            self.assertIn("TimeoutError", str(cm.exception))
        finally:
            bk.paprika.TIMEOUT = old

    def test_photo_urls_http_is_upgraded_then_falls_back_and_private_hosts_are_refused(self):
        self.assertEqual(bk._photo_urls("https://a.example/x.jpg", False), ["https://a.example/x.jpg"])
        self.assertEqual(bk._photo_urls("http://a.example/x.jpg", False), ["https://a.example/x.jpg", "http://a.example/x.jpg"])
        self.assertEqual(bk._photo_urls("http://127.0.0.1:1/x", True), ["http://127.0.0.1:1/x"])   # local test server: as given
        self.assertEqual(bk._photo_urls("ftp://a.example/x", False), [])
        for h in ("127.0.0.1", "10.1.2.3", "192.168.7.80", "169.254.1.1", "localhost", ""):
            self.assertFalse(bk._public_host(h), h)
        self.assertTrue(bk._public_host("8.8.8.8"))
        b = bk.Backup(self.dir / "x", "e", "p", "https://www.paprikaapp.com", sleep=lambda s: None)
        with self.assertRaises(bk.PaprikaError) as cm: b._photo("http://192.168.7.80/p.jpg")
        self.assertIn("not a public address", str(cm.exception))
        with self.assertRaises(bk.PaprikaError) as cm: b._photo("file:///etc/passwd")
        self.assertIn("unsupported scheme", str(cm.exception))

    def test_photos_are_off_by_default_no_photo_requests_no_refetch_no_noise(self):
        b = bk.Backup(self.dir / "off", "e", "p", self.base, sleep=lambda s: None)          # default: photos not backed up
        self.assertFalse(b.photos); self.assertFalse(b.status()["photos_enabled"])
        r = b.run(); self.assertTrue(r["ok"], r)
        self.assertEqual((r["recipes_total"], r["recipes_new"], r["photos_new"]), (3, 3, 0))
        self.assertFalse([c for c in Fake.state["calls"] if c.startswith("/photo/")])       # no photo downloads at all
        self.assertEqual(r["warnings"] and [w for w in r["warnings"] if w.startswith("photo")], [])
        st = json.loads((self.dir / "off" / "state.json").read_text())
        self.assertTrue(all("photo_obj" not in e and "photo_failed_at" not in e for e in st["recipes"].values()))
        self.assertEqual(b._photo_backlog(st), [])                                         # nothing is queued for re-fetch
        n = len(self.recipe_calls()); self.assertTrue(b.run()["ok"]); self.assertEqual(len(self.recipe_calls()), n)
        self.assertEqual(bk.verify(self.dir / "off")["warnings"], [])                       # no "photo not saved" noise

    def test_stop_keeps_progress_makes_no_point_and_next_run_continues(self):
        self.assertFalse(self.b.cancel())                                  # nothing running: nothing to stop
        n = {"calls": 0}
        def sleeper(sec):
            n["calls"] += 1
            if n["calls"] == 5: self.assertTrue(self.b.cancel())          # press Stop part-way through the recipes
        self.b.sleep = sleeper
        r = self.b.run()
        self.assertFalse(r["ok"]); self.assertTrue(r["cancelled"]); self.assertEqual(r["errors"], [])
        self.assertIn("stopped by you", r["note"]); self.assertEqual(bk.manifest_ids(self.dir), [])   # no restore point
        kept = json.loads((self.dir / "state.json").read_text())["recipes"]
        self.assertTrue(0 < len(kept) < 3, kept.keys())                    # progress was saved
        self.assertFalse(self.b.status()["running"])
        self.b.sleep = lambda s: None
        done = len(self.recipe_calls())
        r2 = self.b.run(); self.assertTrue(r2["ok"], r2)                   # the next run finishes the job
        self.assertEqual(len(self.latest()["recipes"]), 3)
        self.assertEqual(len(self.recipe_calls()) - done, 3 - len(kept))   # and only fetched what was missing

    def test_first_run_then_only_changes(self):
        r = self.b.run()
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["recipes_total"], r["recipes_new"], r["photos_new"]), (3, 3, 1))
        for u in (A, B, C): self.assertEqual(self.stored(u)["uid"], u)
        m = self.latest(); self.assertEqual(r["point"], m["id"])
        self.assertEqual(bk.read_object(self.dir, m["recipes"][A]["photo_obj"]), PHOTO)
        self.assertEqual(r["collections"]["categories"], "updated")
        self.assertTrue(any("groceries" in w for w in r["warnings"]))  # 404 is a warning, not a failure
        n = len(self.recipe_calls())
        r2 = self.b.run()                                      # nothing changed in Paprika
        self.assertTrue(r2["ok"], r2); self.assertEqual(len(self.recipe_calls()), n)
        self.assertIsNone(r2["point"]); self.assertIn("nothing changed", r2["note"])
        self.assertEqual(len(bk.manifest_ids(self.dir)), 1)
        self.assertEqual((r2["recipes_unchanged"], r2["recipes_new"], r2["recipes_updated"]), (3, 0, 0))
        self.assertEqual(r2["collections"]["categories"], "skipped (no change)")
        self.assertEqual(r2["recipes_list"], "skipped (no change)"); self.assertEqual(len(self.called("recipes")), 1)
        Fake.state["recipes"][B] = self.rec(B, "Toast v2", "h2b", False)   # one recipe edited
        Fake.state["list"][1]["hash"] = "h2b"; self.bump("recipes")
        before = len(self.recipe_calls())
        r3 = self.b.run()
        self.assertEqual((r3["recipes_updated"], len(self.recipe_calls()) - before), (1, 1))
        self.assertEqual(self.stored(B)["name"], "Toast v2")
        ids = bk.manifest_ids(self.dir); self.assertEqual(len(ids), 2)
        old = bk.load_manifest(self.dir, ids[1])           # the earlier restore point still has the old version
        self.assertEqual(json.loads(bk.read_object(self.dir, old["recipes"][B]["obj"]))["name"], "Toast")

    def test_removed_recipes_and_empty_answers_never_wipe_the_backup(self):
        self.b.run()
        Fake.state["list"] = [x for x in Fake.state["list"] if x["uid"] != C]   # removed from Paprika
        self.bump("recipes")
        r = self.b.run()
        self.assertEqual(r["recipes_removed_remote"], 1)
        self.assertEqual(self.stored(C)["name"], "Stew"); self.assertFalse(self.latest()["recipes"][C]["remote"])
        self.assertEqual(self.b.status()["stored"]["removed_from_paprika"], 1)
        Fake.state["list"] = []; self.bump("recipes")                              # Paprika answers "nothing"
        r = self.b.run()
        self.assertFalse(r["ok"]); self.assertIn("refusing to mark", r["errors"][0])
        self.assertEqual(self.b.status()["stored"]["recipes"], 3)
        Fake.state["list"] = [{"uid": A, "hash": "h1"}]; Fake.state["collections"]["categories"] = []
        self.bump("recipes", "categories")
        r = self.b.run()                                                          # empty collection answer
        self.assertTrue(any("empty list" in w for w in r["warnings"]))
        self.assertEqual(json.loads(bk.read_object(self.dir, self.latest()["collections"]["categories"]))[0]["name"], "Soups")

    def make_points(self, n):
        for i in range(n):
            Fake.state["collections"]["categories"] = [{"uid": "cat1", "name": f"Soups {i}"}]
            self.bump("categories"); self.assertTrue(self.b.run()["point"])
            time.sleep(1.05)                                   # ids are per second

    def test_delete_one_point_frees_only_its_own_files(self):
        self.make_points(3)
        ids = bk.manifest_ids(self.dir); self.assertEqual(len(ids), 3)
        listing = bk.list_backups(self.dir)
        mid = ids[1]
        freed = next(x for x in listing if x["id"] == mid)["freed"]
        self.assertGreater(freed, 0)                           # its own categories list
        shared = bk.load_manifest(self.dir, mid)["recipes"][A]["obj"]
        self.assertEqual(self.b.delete(mid)["deleted"], mid)
        self.assertEqual(bk.manifest_ids(self.dir), [ids[0], ids[2]])
        self.assertTrue(bk._obj_path(self.dir, shared).exists())            # still used by the others
        self.assertTrue(bk.verify(self.dir, ids[0])["ok"] and bk.verify(self.dir, ids[2])["ok"])
        with self.assertRaises(bk.NotFound): self.b.delete(mid)
        with self.assertRaises(bk.NotFound): self.b.delete("../../etc")
        for i in (ids[0], ids[2]): self.b.delete(i)            # delete everything: working copy stays
        self.assertEqual(bk.manifest_ids(self.dir), [])
        self.assertEqual(self.b.status()["stored"]["recipes"], 3)
        n = len(self.recipe_calls()); self.assertTrue(self.b.run()["point"]); self.assertEqual(len(self.recipe_calls()), n)

    def test_keep_limit_trims_oldest(self):
        self.b.keep = 2
        self.make_points(3)
        ids = bk.manifest_ids(self.dir); self.assertEqual(len(ids), 2)
        self.assertEqual(json.loads(bk.read_object(self.dir, bk.load_manifest(self.dir, ids[1])["collections"]["categories"]))[0]["name"], "Soups 1")

    def test_delete_refused_while_running(self):
        self.b.run(); i = bk.manifest_ids(self.dir)[0]
        self.b._lock.acquire()
        try:
            with self.assertRaises(RuntimeError): self.b.delete(i)
        finally: self.b._lock.release()

    def test_failed_run_creates_no_point_but_keeps_downloads(self):
        Fake.state["fail_status"]["/api/v1/sync/categories/"] = 500
        r = self.b.run(); self.assertFalse(r["ok"]); self.assertIsNone(r["point"])
        self.assertEqual(bk.manifest_ids(self.dir), []); self.assertEqual(self.b.status()["stored"]["recipes"], 3)

    def test_old_layout_is_migrated_not_lost(self):
        self.b.run(); m = self.latest()
        d2 = Path(tempfile.mkdtemp())                          # build the first version's flat layout
        (d2 / "recipes").mkdir(); (d2 / "photos").mkdir(); (d2 / "collections").mkdir()
        idx = {"recipes": {}, "counters": {"recipes": 1}, "last_full_at": 5}
        for u, r in m["recipes"].items():
            (d2 / "recipes" / f"{u}.json").write_bytes(bk.read_object(self.dir, r["obj"]))
            idx["recipes"][u] = {"hash": "x", "name": r["name"], "photo": None, "remote": True}
        (d2 / "photos" / f"{A}.jpg").write_bytes(PHOTO); idx["recipes"][A]["photo"] = f"photos/{A}.jpg"
        (d2 / "collections" / "categories.json").write_text('[{"uid": "c"}]')
        (d2 / "index.json").write_text(json.dumps(idx))
        b2 = bk.Backup(d2, "e", "p", self.base, sleep=lambda s: None)
        ids = bk.manifest_ids(d2); self.assertEqual(len(ids), 1)
        mm = bk.load_manifest(d2, ids[0]); self.assertEqual(mm["source"], "migrated")
        self.assertEqual(bk.read_object(d2, mm["recipes"][A]["photo_obj"]), PHOTO)
        self.assertTrue(bk.verify(d2)["ok"]); self.assertFalse((d2 / "recipes").exists())
        self.assertTrue((d2 / "index.json.migrated").exists())
        bk.Backup(d2, "e", "p", self.base, sleep=lambda s: None)            # second start: nothing happens twice
        self.assertEqual(len(bk.manifest_ids(d2)), 1)

    def test_only_the_changed_collection_is_fetched(self):
        self.b.run()
        Fake.state["calls"].clear()
        self.bump("meals")
        r = self.b.run()
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(self.called("meals")), 1); self.assertEqual(self.called("categories"), [])
        self.assertEqual(self.called("recipes"), []); self.assertFalse(r["full_check"])

    def test_weekly_full_check_and_force(self):
        self.b.run()
        idx = json.loads((self.dir / "state.json").read_text()); idx["last_full_at"] -= 8 * 24 * 3600
        (self.dir / "state.json").write_text(json.dumps(idx))
        Fake.state["calls"].clear()
        r = self.b.run()                                    # nothing changed, but it is over a week since a full check
        self.assertTrue(r["full_check"]); self.assertEqual(len(self.called("recipes")), 1)
        Fake.state["calls"].clear()
        self.assertFalse(self.b.run()["full_check"]); self.assertEqual(self.called("recipes"), [])
        self.assertTrue(self.b.run(force=True)["full_check"])

    def test_status_unavailable_means_full_backup_with_warning(self):
        Fake.state["collections"].pop("status")             # status endpoint 404s
        r1 = self.b.run(); r2 = self.b.run()
        self.assertTrue(r1["ok"] and r2["ok"], (r1, r2))
        self.assertTrue(any("status unavailable" in w for w in r2["warnings"]))
        self.assertEqual(len(self.called("recipes")), 2)    # listed every time, nothing skipped

    def test_failed_run_does_not_let_the_next_one_skip(self):
        self.b.run()
        self.bump("categories")
        Fake.state["fail_status"]["/api/v1/sync/categories/"] = 500        # Paprika errors out on one list
        r = self.b.run()
        self.assertFalse(r["ok"]); self.assertTrue(any("categories" in e for e in r["errors"]))
        Fake.state["fail_status"].clear()
        Fake.state["calls"].clear()
        r = self.b.run()
        self.assertTrue(r["ok"], r); self.assertEqual(len(self.called("categories")), 1)   # fetched again

    def test_rate_limit_is_retried_with_retry_after(self):
        Fake.state["once"] = True
        Fake.state["fail_status"][f"/api/v1/sync/recipe/{B}/"] = 429
        r = self.b.run()
        self.assertTrue(r["ok"], r); self.assertIn(2.0, self.sleeps)              # honoured Retry-After
        self.assertEqual(self.stored(B)["name"], "Toast")

    def test_bad_uid_skipped_and_rejected_credentials_stop(self):
        Fake.state["list"].append({"uid": "../../etc/passwd", "hash": "x"})
        r = self.b.run()
        self.assertFalse(r["ok"]); self.assertTrue(any("unusable uid" in e for e in r["errors"]))
        self.assertFalse((self.dir.parent / "etc").exists())
        self.assertEqual(r["recipes_new"], 3)                                     # the rest still saved
        Fake.state["fail_status"]["/api/v1/sync/recipes/"] = 401
        r = self.b.run()
        self.assertFalse(r["ok"]); self.assertIn("HTTP 401", r["errors"][0])
        blob = json.dumps(r) + json.dumps(self.b.status())
        self.assertNotIn("s3cret-pw", blob); self.assertNotIn("me@example.com", blob)

    def test_one_request_at_a_time_and_basic_auth_only_for_paprika(self):
        self.b.run()
        self.assertEqual(Fake.state["max_active"], 1)
        photo_auth = [a for c, a in zip(Fake.state["calls"], Fake.state["auth"]) if c.startswith("/photo/")]
        self.assertEqual(photo_auth, [""])                                        # photo request carries no credentials
        self.assertTrue(all(a.startswith("Basic ") for c, a in zip(Fake.state["calls"], Fake.state["auth"])
                            if not c.startswith("/photo/")))

    def test_verify_and_exports(self):
        self.b.run(); i = bk.manifest_ids(self.dir)[0]
        v = bk.verify(self.dir, i); self.assertTrue(v["ok"], v); self.assertEqual(v["recipes"], 3)
        out = self.dir / "e.zip"; self.assertEqual(bk.export_zip(self.dir, i, out), 3)
        names = zipfile.ZipFile(out).namelist()
        self.assertIn(f"recipes/{A}.json", names); self.assertIn(f"photos/{A}.jpg", names); self.assertIn("collections/categories.json", names)
        pr = self.dir / "all.paprikarecipes"; self.assertEqual(bk.export_paprika(self.dir, i, pr), 3)
        soup = json.loads(gzip.decompress(zipfile.ZipFile(pr).read("Soup.paprikarecipe")))
        self.assertEqual(base64.b64decode(soup["photo_data"]), PHOTO)
        bk._obj_path(self.dir, self.latest()["recipes"][C]["obj"]).write_text("tampered")
        v = bk.verify(self.dir, i); self.assertFalse(v["ok"]); self.assertTrue(any("corrupt" in e for e in v["errors"]))
        bk._obj_path(self.dir, self.latest()["recipes"][C]["obj"]).unlink()
        self.assertTrue(any("missing" in e for e in bk.verify(self.dir, i)["errors"]))

    def test_restore_db_roundtrip(self):
        store = Store(self.dir / "m.db")
        with store.conn() as c: c.execute("INSERT INTO meals(date,slot,dish) VALUES('2024-01-01','Dinner','Soup')")
        b = bk.Backup(self.dir / "bk", "e", "p", self.base, sleep=lambda s: None,
                      db_snapshot=store.snapshot_bytes, db_restore=store.restore_bytes)
        r = b.run(); self.assertTrue(r["ok"], r); pid = r["point"]
        with store.conn() as c: c.execute("DELETE FROM meals"); c.execute("INSERT INTO meals(date,slot,dish) VALUES('2024-02-02','Lunch','Wrong')")
        out = b.restore_db(pid)
        with store.conn() as c: rows = [tuple(x) for x in c.execute("SELECT date,dish FROM meals")]
        self.assertEqual(rows, [("2024-01-01", "Soup")])
        safety = gzip.decompress((b.root / "pre-restore" / out["safety_copy"]).read_bytes())  # the overwritten data was saved
        self.assertTrue(safety.startswith(b"SQLite format 3"))
        b2 = bk.Backup(self.dir / "bk2", "e", "p", self.base, sleep=lambda s: None)
        with self.assertRaises(RuntimeError): b2.restore_db(pid)

    def test_endpoints(self):
        srv = make_server("127.0.0.1", 0, None, "tok-tok-tok-tok-1234", lambda: {"ok": True}, backup=self.b)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        def call(path, method="GET", token="tok-tok-tok-tok-1234"):
            r = urllib.request.Request(base + path, method=method, data=b"" if method == "POST" else None,
                                       headers={"Authorization": f"Bearer {token}"} if token else {})
            try:
                with urllib.request.urlopen(r) as resp: return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
        self.assertEqual(call("/api/backup", "POST", None)[0], 401)
        self.assertEqual(call("/api/backup/status", token=None)[0], 401)
        code, body = call("/api/backup", "POST"); self.assertEqual((code, body["started"]), (202, True))
        for _ in range(100):
            st = call("/api/backup/status")[1]
            if not st["running"] and st["last"]: break
            time.sleep(0.05)
        self.assertTrue(st["last"]["ok"], st["last"]); self.assertEqual(st["stored"]["recipes"], 3)
        bid = st["backups"][0]["id"]
        def raw(path, method="GET", token="tok-tok-tok-tok-1234"):
            r = urllib.request.Request(base + path, method=method, headers={"Authorization": f"Bearer {token}"} if token else {})
            try:
                with urllib.request.urlopen(r) as resp: return resp.status, resp.read(), resp.headers
            except urllib.error.HTTPError as e: return e.code, e.read(), e.headers
        self.assertEqual(raw(f"/api/backups/{bid}/export", token=None)[0], 401)
        self.assertEqual(raw(f"/api/backups/{bid}", "DELETE", None)[0], 401)
        code, body, h = raw(f"/api/backups/{bid}/export?format=paprika")
        self.assertEqual(code, 200); self.assertIn("attachment", h["Content-Disposition"])
        p = self.dir / "dl.zip"; p.write_bytes(body); self.assertEqual(len(zipfile.ZipFile(p).namelist()), 3)
        code, body, _ = raw(f"/api/backups/{bid}/export?format=zip"); self.assertIn(f"recipes/{A}.json", zipfile.ZipFile(__import__("io").BytesIO(body)).namelist())
        self.assertEqual(raw(f"/api/backups/{bid}/export?format=bogus")[0], 400)
        self.assertEqual(call(f"/api/backups/{bid}/verify")[1]["ok"], True)
        self.assertEqual(call("/api/backups/2000-01-01T000000Z/verify")[0], 404)
        self.assertEqual(call(f"/api/backups/{bid}/restore-db", "POST")[0], 409)     # no database wired in this test
        self.assertEqual(call(f"/api/backups/{bid}", "DELETE")[0], 200)
        self.assertEqual(call("/api/backup/status")[1]["backups"], [])
        self.assertEqual(call(f"/api/backups/{bid}", "DELETE")[0], 404)
        srv.shutdown(); srv.server_close()
        off = make_server("127.0.0.1", 0, None, "tok-tok-tok-tok-1234", lambda: {}, backup=None)
        threading.Thread(target=off.serve_forever, daemon=True).start()
        r = urllib.request.Request(f"http://127.0.0.1:{off.server_port}/api/backup/status",
                                   headers={"Authorization": "Bearer tok-tok-tok-tok-1234"})
        with self.assertRaises(urllib.error.HTTPError) as cm: urllib.request.urlopen(r)
        self.assertEqual(cm.exception.code, 404); off.shutdown(); off.server_close()


if __name__ == "__main__":
    unittest.main()
