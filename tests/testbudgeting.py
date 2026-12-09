import os
import time
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from tests.pg_test_helper import FakePostgresDatabase, install_missing_optional_deps

install_missing_optional_deps()

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-anon-key")
os.environ.setdefault("DATABASE_URL", "postgresql://user:pass@localhost:5432/testdb")

import app as app_module
import plaid_service as plaid
import points
import storage


class TestBudgetingAndGoalsPostgres(unittest.TestCase):
    def setUp(self):
        self.test_db = FakePostgresDatabase()
        self.test_store = plaid.PlaidStore(self.test_db)

        self.db_patch = patch.object(app_module, "db", self.test_db)
        self.pg_patch = patch.object(app_module, "postgres_db", self.test_db)
        self.store_patch = patch.object(app_module, "plaid_store", self.test_store)
        self.ready_patch = patch.object(app_module, "plaid_ready", return_value=False)
        self.today_patch = patch.object(app_module, "today", return_value=date(2026, 12, 7))

        self.db_patch.start()
        self.pg_patch.start()
        self.store_patch.start()
        self.ready_patch.start()
        self.today_patch.start()

        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

        self.user_1 = "user-1-uuid"
        self.user_2 = "user-2-uuid"

    def tearDown(self):
        self.today_patch.stop()
        self.ready_patch.stop()
        self.store_patch.stop()
        self.pg_patch.stop()
        self.db_patch.stop()
        self.test_db.close()

    def _login(self, user_id, csrf="test-csrf-token"):
        with self.client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = user_id
            sess["username"] = "tester"
            sess["expires_at"] = time.time() + 3600
            sess[app_module.CSRF_SESSION_KEY] = csrf
        return csrf

    def test_create_budget_positive_amount_and_duplicate_check(self):
        csrf = self._login(self.user_1)

        # Reject non-positive amount
        self.client.post(
            "/budgeting",
            data={"csrf_token": csrf, "category": "Food", "limit": "-25"},
        )
        self.assertEqual(len(storage.list_budgets(self.test_db, self.user_1)), 0)

        # Create valid custom budget
        resp = self.client.post(
            "/budgeting",
            data={"csrf_token": csrf, "category": "Groceries", "limit": "250.50"},
        )
        self.assertEqual(resp.status_code, 302)

        # Case-insensitive duplicate rejected
        self.client.post(
            "/budgeting",
            data={"csrf_token": csrf, "category": "groceries", "limit": "100"},
        )

        rows = storage.list_budgets(self.test_db, self.user_1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["category"], "Groceries")
        self.assertAlmostEqual(rows[0]["limit"], 250.50)

    def test_budget_user_isolation(self):
        storage.add_budget(self.test_db, self.user_2, "Secret Budget", 500.0)

        csrf = self._login(self.user_1)
        resp = self.client.get("/budgeting")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Secret Budget", resp.get_data(as_text=True))

        # Deleting index 0 as user 1 does not touch user 2
        self.client.post("/budgeting/remove/0", data={"csrf_token": csrf})
        self.assertEqual(len(storage.list_budgets(self.test_db, self.user_2)), 1)

    def test_savings_goal_lifecycle_and_points_award(self):
        csrf = self._login(self.user_1)
        future_date = (date(2026, 12, 7) + timedelta(days=60)).isoformat()

        resp = self.client.post(
            "/goals",
            data={
                "csrf_token": csrf,
                "name": "Emergency Fund",
                "target": "300.00",
                "deadline": future_date,
            },
        )
        self.assertEqual(resp.status_code, 302)

        goals = storage.list_postgres_goals(self.test_db, self.user_1)
        self.assertEqual(len(goals), 1)
        goal_id = goals[0]["id"]

        # Contribute full amount -> completes goal and awards Postgres points
        add_resp = self.client.post(
            f"/goals/{goal_id}/add",
            data={"csrf_token": csrf, "amount": "300.00"},
        )
        self.assertEqual(add_resp.status_code, 302)

        goal = storage.list_postgres_goals(self.test_db, self.user_1)[0]
        self.assertAlmostEqual(goal["saved"], 300.00)
        self.assertEqual(goal["completed_on"], "2026-12-07")
        self.assertEqual(points.total_points_postgres(self.test_db, self.user_1), 200)

        # User 2 cannot delete User 1's goal
        csrf2 = self._login(self.user_2, csrf="csrf-2")
        del_other = self.client.post(
            f"/goals/{goal_id}/delete",
            data={"csrf_token": csrf2, "confirm": "yes"},
        )
        self.assertEqual(del_other.status_code, 404)

        # User 1 can delete with confirmation
        csrf = self._login(self.user_1)
        del_own = self.client.post(
            f"/goals/{goal_id}/delete",
            data={"csrf_token": csrf, "confirm": "yes"},
        )
        self.assertEqual(del_own.status_code, 302)
        self.assertEqual(len(storage.list_goals(self.test_db, self.user_1)), 0)

    def test_edit_budget_name_and_amount_updates_transaction_tags(self):
        csrf = self._login(self.user_1)
        storage.add_postgres_budget(self.test_db, self.user_1, "Coffee", 50.00)
        storage.add_postgres_budget(self.test_db, self.user_1, "Food", 300.00)
        storage.add_postgres_budget(self.test_db, self.user_2, "Coffee", 100.00)

        budgets = storage.list_postgres_budgets(self.test_db, self.user_1)
        coffee_id = next(b["id"] for b in budgets if b["category"] == "Coffee")

        tx_id = self.test_store.add_manual_transaction(
            self.user_1, 6.50, "2026-12-07", "Matcha Latte", category="FOOD_AND_DRINK", budget_category="Coffee"
        )

        # Duplicate name ("food") rejected
        dup_resp = self.client.post(
            f"/budgeting/edit/{coffee_id}",
            data={"csrf_token": csrf, "category": "food", "limit": "80.00"},
            follow_redirects=True,
        )
        self.assertIn("You already have a budget called food.", dup_resp.get_data(as_text=True))

        # Invalid limit rejected
        self.client.post(
            f"/budgeting/edit/{coffee_id}",
            data={"csrf_token": csrf, "category": "Cafe", "limit": "-10"},
        )
        still_coffee = next(b for b in storage.list_postgres_budgets(self.test_db, self.user_1) if b["id"] == coffee_id)
        self.assertEqual(still_coffee["category"], "Coffee")

        # Valid edit updates name, limit, and any transaction tags pointing to old name
        ok_resp = self.client.post(
            f"/budgeting/edit/{coffee_id}",
            data={"csrf_token": csrf, "category": "Cafe & Tea", "limit": "75.00"},
            follow_redirects=True,
        )
        self.assertEqual(ok_resp.status_code, 200)
        html = ok_resp.get_data(as_text=True)
        self.assertIn("Cafe &amp; Tea", html)
        self.assertIn("Budget: $75.00", html)
        self.assertIn("Spent: $6.50", html)
        self.assertEqual(self.test_store.get_transaction(self.user_1, tx_id)["budget_category"], "Cafe & Tea")

        # User 2 cannot edit User 1's budget
        csrf2 = self._login(self.user_2, csrf="csrf-2")
        cross_resp = self.client.post(
            f"/budgeting/edit/{coffee_id}",
            data={"csrf_token": csrf2, "category": "Hacked", "limit": "999.00"},
        )
        self.assertEqual(cross_resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
