"""Tests for the meal-plan, grocery, rating, notes and import tools. They run
against a fake Paprika that records what would be uploaded; nothing is sent to
paprikaapp.com. Run from the project folder:  python3 -m unittest discover tests"""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PAPRIKA_CACHE_DIR", tempfile.mkdtemp())
os.environ.setdefault("PAPRIKA_MOODS_FILE", str(Path(os.environ["PAPRIKA_CACHE_DIR"]) / "moods.json"))
os.environ.setdefault("PAPRIKA_EMAIL", "test@example.invalid")
os.environ.setdefault("PAPRIKA_PASSWORD", "not-a-real-password")

import recipe_import as ri  # noqa: E402
import server  # noqa: E402
from paprika_client import RecipeStore  # noqa: E402

TODAY = date.today()
TOMORROW = TODAY + timedelta(days=1)


class FakeClient:
    """Stands in for PaprikaClient. Records every upload in self.uploaded."""

    def __init__(self):
        self.recipes = {"R1": {"uid": "R1", "name": "Smoky Deviled Eggs", "categories": ["AC"],
                               "ingredients": "eggs", "notes": "", "rating": 0,
                               "on_favorites": False, "in_trash": False, "photo_data": "PHOTO"}}
        self.meal_list = [
            {"uid": "M1", "recipe_uid": "R1", "name": "Smoky Deviled Eggs", "type": 2,
             "date": f"{TODAY.isoformat()} 00:00:00", "order_flag": 0},
        ]
        self.grocery_list_rows = [{"uid": "L1", "name": "My Groceries", "is_default": True,
                                   "order_flag": 0}]
        self.item_rows = [
            {"uid": "G1", "name": "2 eggs", "list_uid": "L1", "purchased": False, "order_flag": 1},
            {"uid": "G2", "name": "1 lb beef", "list_uid": "L1", "purchased": True, "order_flag": 2},
            {"uid": "G3", "name": "flour", "list_uid": "OTHER", "purchased": False, "order_flag": 3},
        ]
        self.uploaded: list[tuple[str, object]] = []

    def recipe(self, uid):
        return json.loads(json.dumps(self.recipes[uid]))

    def save_recipe(self, rec):
        self.uploaded.append(("recipe", json.loads(json.dumps(rec))))
        self.recipes[rec["uid"]] = rec

    def meals(self):
        return json.loads(json.dumps(self.meal_list))

    def save_meals(self, meals):
        self.uploaded.append(("meals", json.loads(json.dumps(meals))))

    def grocery_lists(self):
        return self.grocery_list_rows

    def groceries(self):
        return json.loads(json.dumps(self.item_rows))

    def save_groceries(self, items):
        self.uploaded.append(("groceries", json.loads(json.dumps(items))))

    def meal_types(self):
        return []  # falls back to breakfast, lunch, dinner, snack

    def grocery_aisles(self):
        return []

    def grocery_ingredients(self):
        return []


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        store = RecipeStore(self.client, max_age_seconds=10**9)
        store.last_sync = 9e12  # never start a background sync
        store.categories = {"AC": {"uid": "AC", "name": "Ashley Christensen"},
                            "APP": {"uid": "APP", "name": "Appetizers"},
                            "DE": {"uid": "DE", "name": "Deviled Eggs", "parent_uid": "APP"}}
        store.recipes = {"R1": {"uid": "R1", "name": "Smoky Deviled Eggs", "categories": ["AC"],
                                "ingredients": "eggs", "in_trash": False}}
        store.meals = self.client.meals()
        server._store = store
        server._cached = None
        self.store = store

    def uploads(self, kind):
        return [payload for k, payload in self.client.uploaded if k == kind]


class TestRecipeImport(unittest.TestCase):
    PAGE = """<html><head>
    <script type="application/ld+json">{"@context":"https://schema.org","@graph":[
      {"@type":"WebSite","name":"Example"},
      {"@type":"Recipe","name":"Test &amp; Tasty Soup",
       "recipeIngredient":["2 cups stock","1 onion, diced"],
       "recipeInstructions":[{"@type":"HowToSection","name":"Base",
           "itemListElement":[{"@type":"HowToStep","text":"<p>Fry the onion.</p>"}]},
         {"@type":"HowToStep","text":"Add stock and simmer."}],
       "recipeYield":["4","4 servings"],"prepTime":"PT15M","cookTime":"PT1H30M",
       "totalTime":"PT1H45M","image":{"url":"https://img.example/soup.jpg"},
       "author":{"@type":"Person","name":"A. Cook"}}]}</script>
    </head><body></body></html>"""

    def test_duration(self):
        self.assertEqual(ri.duration_text("PT1H30M"), "1 hr 30 min")
        self.assertEqual(ri.duration_text("PT45M"), "45 min")
        self.assertEqual(ri.duration_text("P1DT2H"), "26 hr")
        self.assertEqual(ri.duration_text("soon"), "")
        self.assertEqual(ri.duration_text(None), "")

    def test_reads_recipe_from_graph(self):
        node = ri.find_recipe_node(self.PAGE)
        rec = ri.recipe_from_node(node, "https://example.com/soup")
        self.assertEqual(rec["name"], "Test & Tasty Soup")
        self.assertEqual(rec["ingredients"], "2 cups stock\n1 onion, diced")
        self.assertEqual(rec["directions"], "Fry the onion.\n\nAdd stock and simmer.")
        self.assertEqual(rec["servings"], "4")
        self.assertEqual(rec["prep_time"], "15 min")
        self.assertEqual(rec["cook_time"], "1 hr 30 min")
        self.assertEqual(rec["total_time"], "1 hr 45 min")
        self.assertEqual(rec["image_url"], "https://img.example/soup.jpg")
        self.assertEqual(rec["source"], "A. Cook")
        self.assertEqual(rec["source_url"], "https://example.com/soup")

    def test_page_without_recipe_data(self):
        with self.assertRaises(ri.RecipeImportError):
            ri.find_recipe_node("<html><body>No recipe here</body></html>")

    def test_refuses_private_and_non_web_links(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "http://127.0.0.1/admin",
                    "http://192.168.1.10/", "http://localhost/"):
            with self.assertRaises(ri.RecipeImportError, msg=url):
                ri.check_url(url)


class TestMealPlan(ServerCase):
    def test_remove_uploads_deleted_meal_and_hides_it(self):
        out = server.remove_from_meal_plan("smoky deviled", "today")
        self.assertTrue(out["changed"], out)
        meals = self.uploads("meals")[-1]
        self.assertEqual(meals[0]["uid"], "M1")
        self.assertTrue(meals[0]["deleted"])
        self.assertEqual(self.store.meals, [])

    def test_remove_reports_missing_plan(self):
        out = server.remove_from_meal_plan("smoky deviled", "tomorrow")
        self.assertFalse(out["changed"])
        self.assertIn("isn't planned", out["error"])

    def test_move_to_new_day_and_meal(self):
        out = server.move_in_meal_plan("smoky deviled", "today", "tomorrow", to_meal="lunch")
        self.assertTrue(out["changed"], out)
        meal = self.uploads("meals")[-1][0]
        self.assertEqual(meal["date"], f"{TOMORROW.isoformat()} 00:00:00")
        self.assertEqual(meal["type"], 1)  # lunch
        self.assertNotIn("type_uid", meal)  # the old dinner's uid must not carry over
        self.assertEqual(out["to_meal"], "Lunch")

    def test_list_meal_plan_skips_deleted(self):
        server.remove_from_meal_plan("smoky deviled", "today")
        plan = server.list_meal_plan(start="today", days=3)["plan"]
        self.assertEqual(plan, {})


class TestGroceries(ServerCase):
    def test_list_hides_bought_and_other_lists(self):
        out = server.list_groceries()
        self.assertEqual([i["item"] for i in out["items"]], ["2 eggs"])
        out = server.list_groceries(include_bought=True)
        self.assertEqual({i["item"] for i in out["items"]}, {"2 eggs", "1 lb beef"})

    def test_tick_off_and_back(self):
        out = server.set_grocery_bought("2 eggs")
        self.assertTrue(out["changed"])
        sent = self.uploads("groceries")[-1][0]
        self.assertEqual((sent["uid"], sent["purchased"], sent["list_uid"]), ("G1", True, "L1"))
        server.set_grocery_bought("G2", bought=False)
        self.assertFalse(self.uploads("groceries")[-1][0]["purchased"])

    def test_tick_off_unknown_item(self):
        self.assertIn("error", server.set_grocery_bought("caviar"))

    def test_clear_bought_previews_then_removes(self):
        preview = server.clear_bought_groceries()
        self.assertEqual(preview["would_remove"], ["1 lb beef"])
        self.assertEqual(self.uploads("groceries"), [])
        done = server.clear_bought_groceries(preview=False)
        self.assertEqual(done["removed"], 1)
        sent = self.uploads("groceries")[-1]
        self.assertEqual([(i["uid"], i["deleted"]) for i in sent], [("G2", True)])


class TestRecipeEdits(ServerCase):
    def test_rate_and_favourite(self):
        out = server.rate_recipe("smoky deviled", rating=4, favorite=True)
        self.assertEqual((out["rating"], out["favorite"]), (4, True))
        sent = self.uploads("recipe")[-1]
        self.assertEqual((sent["rating"], sent["on_favorites"]), (4, True))
        self.assertEqual(sent["photo_data"], "PHOTO")  # other fields kept

    def test_result_includes_paprika_link(self):
        out = server.rate_recipe("smoky deviled", rating=3)
        self.assertEqual(out["paprika_link"], "paprika3://recipes/R1")
        self.assertEqual(server.get_recipe("R1")["paprika_link"], "paprika3://recipes/R1")

    def test_rating_out_of_range(self):
        self.assertIn("error", server.rate_recipe("smoky deviled", rating=7))
        self.assertEqual(self.uploads("recipe"), [])

    def test_notes_append_then_replace(self):
        server.edit_recipe_notes("smoky deviled", "Use smoked paprika.")
        server.edit_recipe_notes("smoky deviled", "Chill before piping.")
        self.assertEqual(self.uploads("recipe")[-1]["notes"],
                         "Use smoked paprika.\nChill before piping.")
        server.edit_recipe_notes("smoky deviled", "Only this.", replace=True)
        self.assertEqual(self.uploads("recipe")[-1]["notes"], "Only this.")


class TestImport(ServerCase):
    def test_import_adds_new_recipe_with_categories(self):
        fixture = ri.recipe_from_node(ri.find_recipe_node(TestRecipeImport.PAGE),
                                      "https://example.com/soup")
        original = ri.recipe_from_url
        ri.recipe_from_url = lambda url: dict(fixture)
        try:
            out = server.import_recipe_from_url("https://example.com/soup",
                                                categories=["Appetizers", "Deviled Eggs"])
        finally:
            ri.recipe_from_url = original
        self.assertTrue(out["added"], out)
        sent = self.uploads("recipe")[-1]
        self.assertNotIn(sent["uid"], ("R1",))
        self.assertEqual(sent["categories"], ["APP", "DE"])
        self.assertTrue(sent["hash"])
        self.assertIn(sent["uid"], self.store.recipes)

    def test_import_refuses_unknown_category_before_upload(self):
        fixture = ri.recipe_from_node(ri.find_recipe_node(TestRecipeImport.PAGE),
                                      "https://example.com/soup")
        original = ri.recipe_from_url
        ri.recipe_from_url = lambda url: dict(fixture)
        try:
            out = server.import_recipe_from_url("https://example.com/soup",
                                                categories=["Not A Category"])
        finally:
            ri.recipe_from_url = original
        self.assertFalse(out["added"])
        self.assertEqual(self.uploads("recipe"), [])


if __name__ == "__main__":
    unittest.main()
