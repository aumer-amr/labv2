import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "kubernetes/apps/ai/zeroclaw/workflow"))
import mealie


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.account = {"email": "zeroclaw-mealie@aumer.dev", "admin": False, "householdId": mealie.HOUSEHOLD}
        self.sunday = date(2026, 12, 13)

    def test_refuses_wrong_account_or_household_before_data_reads(self):
        for change in ({"admin": True}, {"householdId": "elsewhere"}, {"email": "owner"}):
            with self.subTest(change=change), patch.object(mealie, "get", return_value=self.account | change) as get:
                with self.assertRaises(ValueError):
                    mealie.preview(self.sunday)
                get.assert_called_once_with("/users/self")

    def test_reserves_existing_dates_and_prefers_unused_household_recipes(self):
        plan = {"householdId": mealie.HOUSEHOLD, "entryType": "dinner", "date": "2026-12-13",
                "endDate": "2026-12-15", "recipeId": "old"}
        recipe = {"householdId": mealie.HOUSEHOLD, "id": "old", "name": "Apples"}
        with patch.object(mealie, "get", return_value=self.account), patch.object(mealie, "pages",
                side_effect=[[plan], [recipe, recipe | {"id": "new", "name": "Soup"},
                                      recipe | {"householdId": "elsewhere", "name": "Private"}]]):
            result = mealie.preview(self.sunday)
        self.assertEqual(result, {"start": "2026-12-14", "end": "2026-12-20",
                                  "already_planned": ["2026-12-14", "2026-12-15"], "recipes": ["Soup", "Apples"]})
