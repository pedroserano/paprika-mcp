"""Tests for the pantry tools, against the same fake Paprika as test_features.
Run from the project folder:  python3 -m unittest discover tests"""

import json
import unittest

from test_features import FakeClient, ServerCase  # noqa: F401  (sets up the test env)

import server


class PantryFake(FakeClient):
    def __init__(self):
        super().__init__()
        self.pantry_rows = [
            {"uid": "P1", "ingredient": "Olive oil", "quantity": "1 bottle", "in_trash": False},
            {"uid": "P2", "ingredient": "Flour", "in_trash": False, "deleted": True},
        ]

    def pantry(self):
        return json.loads(json.dumps(self.pantry_rows))

    def save_pantry(self, items):
        self.uploaded.append(("pantry", json.loads(json.dumps(items))))


class TestPantry(ServerCase):
    def setUp(self):
        super().setUp()
        self.client = PantryFake()
        self.store.client = self.client

    def test_list_hides_deleted_items(self):
        out = server.list_pantry()
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["items"], [{"uid": "P1", "item": "Olive oil", "quantity": "1 bottle"}])

    def test_add_new_item_uploads_one_row(self):
        out = server.add_to_pantry("Rice", quantity="2 lb", expires="2027-03-01")
        self.assertTrue(out["changed"])
        rows = self.uploads("pantry")
        self.assertEqual(len(rows), 1)
        row = rows[0][0]
        self.assertEqual(row["ingredient"], "Rice")
        self.assertEqual(row["quantity"], "2 lb")
        self.assertEqual(row["expiration_date"], "2027-03-01 00:00:00")
        self.assertFalse(row["deleted"])
        self.assertTrue(row["uid"])

    def test_add_existing_item_updates_instead_of_duplicating(self):
        out = server.add_to_pantry("olive oil", quantity="2 bottles")
        self.assertTrue(out["changed"])
        rows = self.uploads("pantry")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0]["uid"], "P1")
        self.assertEqual(rows[0][0]["quantity"], "2 bottles")
        self.assertEqual(rows[0][0]["ingredient"], "Olive oil")  # other fields kept

    def test_add_rejects_bad_expiry_without_uploading(self):
        out = server.add_to_pantry("Rice", expires="next tuesday")
        self.assertFalse(out["changed"])
        self.assertEqual(self.uploads("pantry"), [])

    def test_update_changes_only_given_fields(self):
        out = server.update_pantry_item("P1", expires="2027-01-15")
        self.assertTrue(out["changed"])
        row = self.uploads("pantry")[0][0]
        self.assertEqual(row["expiration_date"], "2027-01-15 00:00:00")
        self.assertEqual(row["quantity"], "1 bottle")

    def test_update_needs_something_to_set(self):
        out = server.update_pantry_item("P1")
        self.assertFalse(out["changed"])
        self.assertEqual(self.uploads("pantry"), [])

    def test_remove_preview_changes_nothing(self):
        out = server.remove_from_pantry("Olive oil")
        self.assertTrue(out["preview"])
        self.assertFalse(out["removed"])
        self.assertEqual(self.uploads("pantry"), [])

    def test_remove_marks_item_deleted(self):
        out = server.remove_from_pantry("Olive oil", preview=False)
        self.assertTrue(out["removed"])
        row = self.uploads("pantry")[0][0]
        self.assertEqual(row["uid"], "P1")
        self.assertTrue(row["deleted"])

    def test_unknown_item_reports_pantry_wording(self):
        out = server.remove_from_pantry("saffron", preview=False)
        self.assertIn("pantry item", out["error"])
        self.assertEqual(self.uploads("pantry"), [])


if __name__ == "__main__":
    unittest.main()
