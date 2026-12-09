import os
import time
import unittest
from datetime import date
from unittest.mock import MagicMock, patch

from tests.pg_test_helper import FakePostgresDatabase, install_missing_optional_deps

install_missing_optional_deps()

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-anon-key")
os.environ.setdefault("DATABASE_URL", "postgresql://user:pass@localhost:5432/testdb")

import app as app_module
import plaid_service as plaid
import storage


class TestTransactionBudgetAssignment(unittest.TestCase):
    def setUp(self):
        self.test_db = FakePostgresDatabase()
        self.test_store = plaid.PlaidStore(self.test_db)

        self.db_patch = patch.object(app_module, "db", self.test_db)
        self.pg_patch = patch.object(app_module, "postgres_db", self.test_db)
        self.store_patch = patch.object(app_module, "plaid_store", self.test_store)
        self.ready_patch = patch.object(app_module, "plaid_ready", return_value=True)
        self.today_patch = patch.object(app_module, "today", return_value=date(2026, 12, 7))

        self.db_patch.start()
        self.pg_patch.start()
        self.store_patch.start()
        self.ready_patch.start()
        self.today_patch.start()

        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

        self.user_a = "user-a-uuid"
        self.user_b = "user-b-uuid"

        # Seed budgets for user A and user B
        storage.add_budget(self.test_db, self.user_a, "Food", 300.0)
        storage.add_budget(self.test_db, self.user_a, "Coffee", 50.0)
        storage.add_budget(self.test_db, self.user_b, "Coffee", 100.0)

        # Seed transactions for user A and user B
        self.test_store.apply_transactions(
            self.user_a,
            added=[
                {
                    "transaction_id": "tx-coffee-1",
                    "account_id": "acct-1",
                    "amount": 12.50,
                    "date": "2026-12-05",
                    "name": "Local Roasters",
                    "merchant_name": "Local Roasters",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-grocery-1",
                    "account_id": "acct-1",
                    "amount": 80.00,
                    "date": "2026-12-04",
                    "name": "Trader Joe's",
                    "merchant_name": "Trader Joe's",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-pending-1",
                    "account_id": "acct-1",
                    "amount": 6.00,
                    "date": "2026-12-07",
                    "name": "Pending Cafe",
                    "merchant_name": "Pending Cafe",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": True,
                },
            ],
            modified=[],
            removed=[],
        )
        self.test_store.apply_transactions(
            self.user_b,
            added=[
                {
                    "transaction_id": "tx-b-1",
                    "account_id": "acct-b",
                    "amount": 15.00,
                    "date": "2026-12-05",
                    "name": "User B Cafe",
                    "merchant_name": "User B Cafe",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                },
            ],
            modified=[],
            removed=[],
        )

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

    def test_assign_custom_budget_updates_spending_without_double_counting(self):
        csrf = self._login(self.user_a)

        rows_before, _ = app_module.budget_rows(
            self.user_a, self.test_store.get_transactions(self.user_a)
        )
        by_cat_before = {r["category"]: r["spent"] for r in rows_before}
        self.assertAlmostEqual(by_cat_before["Food"], 92.50)
        self.assertAlmostEqual(by_cat_before["Coffee"], 0.00)

        resp = self.client.post(
            "/transactions/tx-coffee-1/budget",
            json={"budget_category": "coffee"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json(),
            {
                "ok": True,
                "budget_category": "Coffee",
                "excluded": False,
                "in_budget": True,
                "source_name": "Local Roasters",
                "suggestions": [],
            },
        )

        rows_after, _ = app_module.budget_rows(
            self.user_a, self.test_store.get_transactions(self.user_a)
        )
        by_cat_after = {r["category"]: r["spent"] for r in rows_after}
        self.assertAlmostEqual(by_cat_after["Food"], 80.00)
        self.assertAlmostEqual(by_cat_after["Coffee"], 12.50)

    def test_plaid_sync_preserves_manual_assignment_and_carries_over_pending(self):
        self.assertTrue(
            self.test_store.set_transaction_budget_category(self.user_a, "tx-coffee-1", "Coffee")
        )
        self.assertTrue(
            self.test_store.set_transaction_budget_category(self.user_a, "tx-pending-1", "Coffee")
        )

        self.test_store.apply_transactions(
            self.user_a,
            added=[
                {
                    "transaction_id": "tx-posted-1",
                    "account_id": "acct-1",
                    "amount": 6.25,
                    "date": "2026-12-07",
                    "name": "Posted Cafe",
                    "merchant_name": "Posted Cafe",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                    "pending_transaction_id": "tx-pending-1",
                }
            ],
            modified=[
                {
                    "transaction_id": "tx-coffee-1",
                    "account_id": "acct-1",
                    "amount": 12.50,
                    "date": "2026-12-05",
                    "name": "Local Roasters Updated",
                    "merchant_name": "Local Roasters",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                }
            ],
            removed=[{"transaction_id": "tx-pending-1"}],
        )

        tx_coffee = self.test_store.get_transaction(self.user_a, "tx-coffee-1")
        tx_posted = self.test_store.get_transaction(self.user_a, "tx-posted-1")
        self.assertEqual(tx_coffee["budget_category"], "Coffee")
        self.assertEqual(tx_posted["budget_category"], "Coffee")

    def test_deleting_budget_clears_budget_category_to_null(self):
        csrf = self._login(self.user_a)

        self.test_store.set_transaction_budget_category(self.user_a, "tx-coffee-1", "Coffee")
        self.test_store.set_transaction_budget_category(self.user_b, "tx-b-1", "Coffee")

        resp = self.client.post(
            "/budgeting/remove/1",
            data={"csrf_token": csrf},
        )
        self.assertEqual(resp.status_code, 302)

        tx_a = self.test_store.get_transaction(self.user_a, "tx-coffee-1")
        self.assertIsNone(tx_a["budget_category"])

        tx_b = self.test_store.get_transaction(self.user_b, "tx-b-1")
        self.assertEqual(tx_b["budget_category"], "Coffee")

        rows, _ = app_module.budget_rows(
            self.user_a, self.test_store.get_transactions(self.user_a)
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["category"], "Food")
        self.assertAlmostEqual(rows[0]["spent"], 92.50)

    def test_user_isolation_and_validation(self):
        csrf = self._login(self.user_a)

        resp_other = self.client.post(
            "/transactions/tx-b-1/budget",
            json={"budget_category": "Coffee"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp_other.status_code, 404)

        resp_bad_budget = self.client.post(
            "/transactions/tx-coffee-1/budget",
            json={"budget_category": "Nonexistent"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp_bad_budget.status_code, 400)

        resp_pending = self.client.post(
            "/transactions/tx-pending-1/budget",
            json={"budget_category": "Coffee"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp_pending.status_code, 400)

        self.test_store.set_transaction_budget_category(self.user_a, "tx-coffee-1", "Coffee")
        resp_clear = self.client.post(
            "/transactions/tx-coffee-1/budget",
            data={"csrf_token": csrf, "budget_category": ""},
        )
        self.assertEqual(resp_clear.status_code, 302)
        self.assertIsNone(self.test_store.get_transaction(self.user_a, "tx-coffee-1")["budget_category"])

    def test_accounts_page_renders_budget_dropdown(self):
        self._login(self.user_a)
        self.test_store.set_transaction_budget_category(self.user_a, "tx-coffee-1", "Coffee")

        resp = self.client.get("/accounts")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("/transactions/tx-coffee-1/budget", html)
        self.assertIn("Auto (Plaid)", html)
        self.assertIn('<option value="Coffee" selected>Coffee</option>', html)

    def test_add_manual_expense_without_plaid_updates_budgets_and_saves_to_user(self):
        csrf = self._login(self.user_a)

        with patch.object(app_module, "plaid_ready", return_value=False):
            resp = self.client.post(
                "/transactions/add",
                data={
                    "csrf_token": csrf,
                    "name": "Farmers Market Cash",
                    "amount": "24.50",
                    "date": "2026-12-06",
                    "category": "FOOD_AND_DRINK",
                    "budget_category": "",
                },
            )
            self.assertEqual(resp.status_code, 302)

            resp2 = self.client.post(
                "/transactions/add",
                json={
                    "name": "Cash Espresso",
                    "amount": "5.75",
                    "date": "2026-12-07",
                    "category": "FOOD_AND_DRINK",
                    "budget_category": "coffee",
                },
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(resp2.status_code, 201)
            tx_id = resp2.get_json()["transaction_id"]
            self.assertTrue(tx_id.startswith("manual-"))

            tx = self.test_store.get_transaction(self.user_a, tx_id)
            self.assertIsNotNone(tx)
            self.assertEqual(tx["account_id"], f"manual:{self.user_a}")
            self.assertTrue(tx["is_manual"])
            self.assertEqual(tx["merchant_name"], "Cash Espresso")
            self.assertEqual(tx["category"], "FOOD_AND_DRINK")
            self.assertEqual(tx["budget_category"], "Coffee")
            self.assertFalse(tx["pending"])
            self.assertIsNone(self.test_store.get_transaction(self.user_b, tx_id))

            budget_resp = self.client.get("/budgeting")
            self.assertEqual(budget_resp.status_code, 200)
            budget_html = budget_resp.get_data(as_text=True)
            self.assertIn("Spent: $117.00", budget_html)
            self.assertIn("Spent: $5.75", budget_html)

            acct_resp = self.client.get("/accounts")
            self.assertEqual(acct_resp.status_code, 200)
            html = acct_resp.get_data(as_text=True)
            self.assertIn("Add Cash / Manual Expense", html)
            self.assertIn("Farmers Market Cash", html)
            self.assertIn("Cash / Manual", html)

    def test_manual_expense_validation_and_deletion_isolation(self):
        csrf = self._login(self.user_a)

        bad_amt = self.client.post(
            "/transactions/add",
            json={"name": "Bad", "amount": "-5", "date": "2026-12-06", "category": "OTHER"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(bad_amt.status_code, 400)

        bad_cat = self.client.post(
            "/transactions/add",
            json={"name": "Bad", "amount": "5", "date": "2026-12-06", "category": "FAKE_CAT"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(bad_cat.status_code, 400)

        del_plaid = self.client.post(
            "/transactions/tx-coffee-1/delete",
            data={"csrf_token": csrf},
        )
        self.assertEqual(del_plaid.status_code, 404)
        self.assertIsNotNone(self.test_store.get_transaction(self.user_a, "tx-coffee-1"))

        b_manual_id = self.test_store.add_manual_transaction(
            self.user_b, 10.0, "2026-12-07", "User B Cash", category="OTHER"
        )
        del_other = self.client.post(
            f"/transactions/{b_manual_id}/delete",
            data={"csrf_token": csrf},
        )
        self.assertEqual(del_other.status_code, 404)
        self.assertIsNotNone(self.test_store.get_transaction(self.user_b, b_manual_id))

        a_manual_id = self.test_store.add_manual_transaction(
            self.user_a, 10.0, "2026-12-07", "User A Cash", category="OTHER"
        )
        del_own = self.client.post(
            f"/transactions/{a_manual_id}/delete",
            data={"csrf_token": csrf},
        )
        self.assertEqual(del_own.status_code, 302)
        self.assertIsNone(self.test_store.get_transaction(self.user_a, a_manual_id))

    def test_disconnecting_plaid_bank_preserves_manual_expenses(self):
        self.test_store.save_item(self.user_a, "item-1", "enc-tok", "ins-1", "Test Bank")
        self.test_store.upsert_accounts(
            self.user_a,
            "item-1",
            "Test Bank",
            [{"account_id": "acct-1", "name": "Checking", "type": "depository"}],
            "2026-12-07T00:00:00Z",
        )
        manual_id = self.test_store.add_manual_transaction(
            self.user_a, 15.0, "2026-12-07", "Cash Lunch", category="FOOD_AND_DRINK"
        )

        self.test_store.delete_item(self.user_a, "item-1")
        self.assertIsNone(self.test_store.get_transaction(self.user_a, "tx-coffee-1"))
        self.assertIsNotNone(self.test_store.get_transaction(self.user_a, manual_id))

    def test_detects_similar_source_expenses_and_bulk_assigns(self):
        csrf = self._login(self.user_a)
        storage.add_budget(self.test_db, self.user_a, "Groceries", 400.0)

        self.test_store.apply_transactions(
            self.user_a,
            added=[
                {
                    "transaction_id": "tx-tj-2",
                    "account_id": "acct-1",
                    "amount": 42.10,
                    "date": "2026-12-02",
                    "name": "TRADER JOE'S #204 SAN DIEGO",
                    "merchant_name": None,
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-tj-3",
                    "account_id": "acct-1",
                    "amount": 19.40,
                    "date": "2026-12-01",
                    "name": "SQ *Trader Joes",
                    "merchant_name": "Trader Joe's",
                    "personal_finance_category": {"primary": "GENERAL_MERCHANDISE"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-unrelated",
                    "account_id": "acct-1",
                    "amount": 11.00,
                    "date": "2026-12-03",
                    "name": "McDonald's #12",
                    "merchant_name": "McDonald's",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                },
            ],
            modified=[],
            removed=[],
        )

        # Assign tx-grocery-1 ("Trader Joe's") to Groceries via JSON -> suggests tx-tj-2 & tx-tj-3, NOT McDonald's or Local Roasters
        resp = self.client.post(
            "/transactions/tx-grocery-1/budget",
            json={"budget_category": "Groceries"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["budget_category"], "Groceries")
        suggested_ids = {s["transaction_id"] for s in data["suggestions"]}
        self.assertEqual(suggested_ids, {"tx-tj-2", "tx-tj-3"})

        # Bulk assign suggested transactions (plus attempt to sneak in user_b's tx-b-1, which must be ignored)
        bulk_resp = self.client.post(
            "/transactions/budget/bulk",
            json={
                "budget_category": "Groceries",
                "transaction_ids": ["tx-tj-2", "tx-tj-3", "tx-b-1"],
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(bulk_resp.status_code, 200)
        bulk_data = bulk_resp.get_json()
        self.assertEqual(bulk_data["updated_count"], 2)
        self.assertEqual(set(bulk_data["updated_ids"]), {"tx-tj-2", "tx-tj-3"})

        self.assertEqual(self.test_store.get_transaction(self.user_a, "tx-tj-2")["budget_category"], "Groceries")
        self.assertEqual(self.test_store.get_transaction(self.user_a, "tx-tj-3")["budget_category"], "Groceries")
        self.assertIsNone(self.test_store.get_transaction(self.user_b, "tx-b-1")["budget_category"])

    def test_similar_suggestions_form_flow_and_dismiss(self):
        csrf = self._login(self.user_a)
        storage.add_budget(self.test_db, self.user_a, "Groceries", 400.0)

        self.test_store.apply_transactions(
            self.user_a,
            added=[
                {
                    "transaction_id": "tx-tj-2",
                    "account_id": "acct-1",
                    "amount": 35.00,
                    "date": "2026-12-03",
                    "name": "TRADER JOE'S #99",
                    "merchant_name": "Trader Joe's",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                }
            ],
            modified=[],
            removed=[],
        )

        # Form POST redirects and stores suggestion banner in session
        resp = self.client.post(
            "/transactions/tx-grocery-1/budget",
            data={"csrf_token": csrf, "budget_category": "Groceries"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('Similar expenses found for &#34;Groceries&#34;' if '&#34;' in html else 'Similar expenses found for "Groceries"', html)
        self.assertIn('value="tx-tj-2"', html)
        self.assertIn("Trader Joe&#39;s", html)

        # Dismiss clears banner
        dismiss_resp = self.client.post(
            "/transactions/budget/dismiss",
            data={"csrf_token": csrf},
            follow_redirects=True,
        )
        self.assertEqual(dismiss_resp.status_code, 200)
        dismissed_html = dismiss_resp.get_data(as_text=True)
        self.assertIn('id="similar-budget-banner" class="bank-item similar-budget-card" hidden', dismissed_html)

    def test_transaction_filters_match_user_budgets_untagged_and_multi_select(self):
        self._login(self.user_a)
        storage.add_budget(self.test_db, self.user_b, "UserBOnlyBudget", 200.0)

        # Assign tx-coffee-1 manually to Coffee; tx-grocery-1 auto-matches Food.
        self.test_store.set_transaction_budget_category(self.user_a, "tx-coffee-1", "Coffee")

        # Add an untagged expense (Entertainment), an income deposit, and a manual Food expense.
        self.test_store.apply_transactions(
            self.user_a,
            added=[
                {
                    "transaction_id": "tx-movie-untagged",
                    "account_id": "acct-1",
                    "amount": 18.00,
                    "date": "2026-12-06",
                    "name": "AMC Theatres",
                    "merchant_name": "AMC Theatres",
                    "personal_finance_category": {"primary": "ENTERTAINMENT"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-payroll",
                    "account_id": "acct-1",
                    "amount": -500.00,
                    "date": "2026-12-01",
                    "name": "Payroll Deposit",
                    "merchant_name": "Payroll Deposit",
                    "personal_finance_category": {"primary": "INCOME"},
                    "pending": False,
                },
            ],
            modified=[],
            removed=[],
        )
        self.test_store.add_manual_transaction(
            self.user_a, 14.00, "2026-12-07", "Cash Tacos", category="FOOD_AND_DRINK"
        )

        # 1. No filters -> all transactions rendered, and filter checkboxes match only user A's budgets.
        all_html = self.client.get("/accounts").get_data(as_text=True)
        self.assertIn("Local Roasters", all_html)
        self.assertIn("Trader Joe&#39;s", all_html)
        self.assertIn("AMC Theatres", all_html)
        self.assertIn("Payroll Deposit", all_html)
        self.assertIn("Pending Cafe", all_html)
        self.assertIn("Cash Tacos", all_html)
        self.assertIn('name="budget" value="Food"', all_html)
        self.assertIn('name="budget" value="Coffee"', all_html)
        self.assertIn('name="budget" value="__untagged__"', all_html)
        self.assertNotIn("UserBOnlyBudget", all_html)

        # 2. Single budget filter: Coffee only
        coffee_html = self.client.get("/accounts?budget=Coffee").get_data(as_text=True)
        self.assertIn("Local Roasters", coffee_html)
        self.assertNotIn("Trader Joe&#39;s", coffee_html)
        self.assertNotIn("AMC Theatres", coffee_html)
        self.assertIn("Clear filters", coffee_html)

        # 3. Multiple budget filters: Coffee + Untagged (excludes Food-only Trader Joe's and Cash Tacos)
        multi_html = self.client.get("/accounts?budget=Coffee&budget=__untagged__").get_data(as_text=True)
        self.assertIn("Local Roasters", multi_html)
        self.assertIn("AMC Theatres", multi_html)
        self.assertIn("Payroll Deposit", multi_html)
        self.assertIn("Pending Cafe", multi_html)
        self.assertNotIn("Trader Joe&#39;s", multi_html)
        self.assertNotIn("Cash Tacos", multi_html)

        # 4. Type + Budget combined: Cash/Manual AND Food -> only Cash Tacos
        combo_html = self.client.get("/accounts?budget=Food&type=manual").get_data(as_text=True)
        self.assertIn("Cash Tacos", combo_html)
        self.assertNotIn("Trader Joe&#39;s", combo_html)
        self.assertNotIn("Local Roasters", combo_html)

        # 5. Multiple type filters: income + pending
        types_html = self.client.get("/accounts?type=income&type=pending").get_data(as_text=True)
        self.assertIn("Payroll Deposit", types_html)
        self.assertIn("Pending Cafe", types_html)
        self.assertNotIn("Trader Joe&#39;s", types_html)

        # 6. Zero matches still preserves the filter bar and shows an empty-match notice
        empty_html = self.client.get("/accounts?budget=Coffee&type=income").get_data(as_text=True)
        self.assertIn("No transactions match the selected filters.", empty_html)
        self.assertIn('id="tx-filter-form"', empty_html)

    def test_remove_transaction_from_budget_excludes_from_spending_and_filters(self):
        csrf = self._login(self.user_a)

        # Assign tx-coffee-1 manually to Coffee; tx-grocery-1 auto-matches Food.
        self.test_store.set_transaction_budget_category(self.user_a, "tx-coffee-1", "Coffee")

        # Removing tx-coffee-1 from budgets via __none__ removes it from Coffee AND prevents Food auto-match.
        resp = self.client.post(
            "/transactions/tx-coffee-1/budget",
            json={"budget_category": "__none__"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["excluded"])
        self.assertFalse(resp.get_json()["in_budget"])

        # Remove auto-matched tx-grocery-1 from Food via form POST (Remove button).
        resp2 = self.client.post(
            "/transactions/tx-grocery-1/budget",
            data={"csrf_token": csrf, "budget_category": "__none__"},
            follow_redirects=True,
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertIn("Removed transaction from budgets.", resp2.get_data(as_text=True))

        # Neither Food nor Coffee counts the removed transactions in /budgeting.
        budget_html = self.client.get("/budgeting").get_data(as_text=True)
        self.assertEqual(budget_html.count("Spent: $0.00"), 2)

        # Both removed transactions now appear under Untagged and NOT under Food or Coffee.
        untagged_html = self.client.get("/accounts?budget=__untagged__").get_data(as_text=True)
        self.assertIn("Local Roasters", untagged_html)
        self.assertIn("Trader Joe&#39;s", untagged_html)
        food_html = self.client.get("/accounts?budget=Food").get_data(as_text=True)
        self.assertNotIn("Local Roasters", food_html)
        self.assertNotIn("Trader Joe&#39;s", food_html)

    def test_plaid_link_detects_recurring_expenses_creates_bills_budget_and_respects_overrides(self):
        csrf = self._login(self.user_a)

        # User manually created a bill "City Electric" with custom due date "2026-12-28" (must NOT be overridden)
        storage.add_postgres_subscription(
            self.test_db,
            self.user_a,
            "City Electric",
            85.00,
            "2026-12-28",
            category="utilities",
            source_key="city electric",
            is_auto=False,
            due_date_locked=True,
        )

        mock_client = MagicMock()
        mock_client.exchange_public_token.return_value = ("access-tok-1", "item-link-1")
        mock_client.get_accounts.return_value = [
            {"account_id": "acct-link-1", "name": "Checking", "type": "depository"}
        ]
        mock_client.sync_transactions.return_value = {
            "added": [
                # Monthly Rent & Utilities (11/15 and 12/15) -> detected, latest paid date 2026-12-15
                {
                    "transaction_id": "tx-rent-1",
                    "account_id": "acct-link-1",
                    "amount": 1500.00,
                    "date": "2026-11-15",
                    "name": "Oakwood Apartments",
                    "merchant_name": "Oakwood Apartments",
                    "personal_finance_category": {"primary": "RENT_AND_UTILITIES"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-rent-2",
                    "account_id": "acct-link-1",
                    "amount": 1500.00,
                    "date": "2026-12-15",
                    "name": "Oakwood Apartments",
                    "merchant_name": "Oakwood Apartments",
                    "personal_finance_category": {"primary": "RENT_AND_UTILITIES"},
                    "pending": False,
                },
                # Biweekly Loan Payments ($250 on 12/01 and 12/15) -> detected, latest paid date 2026-12-15
                {
                    "transaction_id": "tx-loan-1",
                    "account_id": "acct-link-1",
                    "amount": 250.00,
                    "date": "2026-12-01",
                    "name": "SoFi Auto Loan",
                    "merchant_name": "SoFi Auto Loan",
                    "personal_finance_category": {"primary": "LOAN_PAYMENTS"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-loan-2",
                    "account_id": "acct-link-1",
                    "amount": 250.00,
                    "date": "2026-12-15",
                    "name": "SoFi Auto Loan",
                    "merchant_name": "SoFi Auto Loan",
                    "personal_finance_category": {"primary": "LOAN_PAYMENTS"},
                    "pending": False,
                },
                # Existing manual bill City Electric (charges on 11/02 and 12/02; locked due date 12/28 must stay!)
                {
                    "transaction_id": "tx-elec-1",
                    "account_id": "acct-link-1",
                    "amount": 85.00,
                    "date": "2026-11-02",
                    "name": "City Electric",
                    "merchant_name": "City Electric",
                    "personal_finance_category": {"primary": "RENT_AND_UTILITIES"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-elec-2",
                    "account_id": "acct-link-1",
                    "amount": 85.00,
                    "date": "2026-12-02",
                    "name": "City Electric",
                    "merchant_name": "City Electric",
                    "personal_finance_category": {"primary": "RENT_AND_UTILITIES"},
                    "pending": False,
                },
                # Repeated McDonald's (FOOD_AND_DRINK) -> must NOT be added to Bills on initial detection!
                {
                    "transaction_id": "tx-mcd-1",
                    "account_id": "acct-link-1",
                    "amount": 9.99,
                    "date": "2026-12-01",
                    "name": "McDonald's",
                    "merchant_name": "McDonald's",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-mcd-2",
                    "account_id": "acct-link-1",
                    "amount": 9.99,
                    "date": "2026-12-15",
                    "name": "McDonald's",
                    "merchant_name": "McDonald's",
                    "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                    "pending": False,
                },
            ],
            "modified": [],
            "removed": [],
            "next_cursor": "cur-1",
        }
        mock_cipher = MagicMock()
        mock_cipher.encrypt.side_effect = lambda tok: f"enc:{tok}"
        mock_cipher.decrypt.side_effect = lambda tok: tok.replace("enc:", "")

        # Pre-seed tx-rent-1 with user-chosen "Coffee" and tx-loan-1 with "__none__" (excluded)
        self.test_store.apply_transactions(
            self.user_a,
            added=[
                {
                    "transaction_id": "tx-rent-1",
                    "account_id": "acct-link-1",
                    "amount": 1500.00,
                    "date": "2026-11-15",
                    "name": "Oakwood Apartments",
                    "merchant_name": "Oakwood Apartments",
                    "personal_finance_category": {"primary": "RENT_AND_UTILITIES"},
                    "pending": False,
                },
                {
                    "transaction_id": "tx-loan-1",
                    "account_id": "acct-link-1",
                    "amount": 250.00,
                    "date": "2026-12-01",
                    "name": "SoFi Auto Loan",
                    "merchant_name": "SoFi Auto Loan",
                    "personal_finance_category": {"primary": "LOAN_PAYMENTS"},
                    "pending": False,
                },
            ],
            modified=[],
            removed=[],
        )
        self.test_store.set_transaction_budget_category(self.user_a, "tx-rent-1", "Coffee")
        self.test_store.set_transaction_budget_category(self.user_a, "tx-loan-1", "__none__")

        with patch.object(app_module, "plaid_client", mock_client), patch.object(
            app_module, "plaid_cipher", mock_cipher
        ):
            resp = self.client.post(
                "/plaid/exchange_token",
                json={
                    "public_token": "pub-123",
                    "institution": {"institution_id": "ins-1", "name": "Test Bank"},
                },
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(resp.status_code, 200)
            payload = resp.get_json()
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["recurring"]["bills_budget_created"])
            self.assertEqual(payload["recurring"]["detected_count"], 3)

        # "Bills" budget was created automatically
        budgets = storage.list_postgres_budgets(self.test_db, self.user_a)
        bills_budget = next((b for b in budgets if b["category"] == "Bills"), None)
        self.assertIsNotNone(bills_budget)

        # Unassigned Rent/Utilities & Loan Payments got tagged "Bills", user overrides stayed intact, McDonald's stayed untagged!
        self.assertEqual(self.test_store.get_transaction(self.user_a, "tx-rent-1")["budget_category"], "Coffee")
        self.assertEqual(self.test_store.get_transaction(self.user_a, "tx-rent-2")["budget_category"], "Bills")
        self.assertEqual(self.test_store.get_transaction(self.user_a, "tx-loan-1")["budget_category"], "__none__")
        self.assertEqual(self.test_store.get_transaction(self.user_a, "tx-loan-2")["budget_category"], "Bills")
        self.assertIsNone(self.test_store.get_transaction(self.user_a, "tx-mcd-1")["budget_category"])
        self.assertIsNone(self.test_store.get_transaction(self.user_a, "tx-mcd-2")["budget_category"])

        # Bills appear in subscriptions (McDonald's does NOT), and manual/locked City Electric stays 2026-12-28
        subs = {s["name"]: s for s in storage.list_postgres_subscriptions(self.test_db, self.user_a)}
        self.assertNotIn("McDonald's", subs)
        self.assertEqual(subs["Oakwood Apartments"]["due_date"], "2026-12-15")
        self.assertTrue(subs["Oakwood Apartments"]["is_auto"])
        self.assertEqual(subs["SoFi Auto Loan"]["due_date"], "2026-12-15")
        self.assertEqual(subs["SoFi Auto Loan"]["frequency"], "biweekly")
        self.assertEqual(subs["City Electric"]["due_date"], "2026-12-28")

        # User edits Oakwood Apartments due date -> locks due_date
        edit_resp = self.client.post(
            f"/subscriptions/{subs['Oakwood Apartments']['id']}/due-date",
            data={"csrf_token": csrf, "due_date": "2026-12-10"},
            follow_redirects=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        self.assertIn("Due date updated.", edit_resp.get_data(as_text=True))

        # Re-running recurring detection MUST NOT overwrite user-edited due_date (2026-12-10)
        app_module.sync_recurring_bills_and_budget(self.user_a, ensure_bills_budget=False)
        subs_after = {s["name"]: s for s in storage.list_postgres_subscriptions(self.test_db, self.user_a)}
        self.assertEqual(subs_after["Oakwood Apartments"]["due_date"], "2026-12-10")
        self.assertTrue(subs_after["Oakwood Apartments"]["due_date_locked"])

    def test_bills_budget_appears_in_recurring_bills_auto_paid_unmark_and_remove_untags(self):
        csrf = self._login(self.user_a)
        storage.add_postgres_budget(self.test_db, self.user_a, "Bills", 500.0)

        # User manually assigns a one-off / entertainment expense ("Netflix") to "Bills" on /accounts
        self.test_store.apply_transactions(
            self.user_a,
            added=[
                {
                    "transaction_id": "tx-nflx-manual",
                    "account_id": "acct-1",
                    "amount": 15.49,
                    "date": "2026-12-05",
                    "name": "Netflix",
                    "merchant_name": "Netflix",
                    "personal_finance_category": {"primary": "ENTERTAINMENT"},
                    "pending": False,
                }
            ],
            modified=[],
            removed=[],
        )
        assign_resp = self.client.post(
            "/transactions/tx-nflx-manual/budget",
            json={"budget_category": "Bills"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(assign_resp.status_code, 200)

        # /subscriptions shows Netflix, and because it's on the transactions list, auto-marks it Paid with a Paid tag!
        subs_html = self.client.get("/subscriptions").get_data(as_text=True)
        self.assertIn("Netflix", subs_html)
        self.assertIn('<span class="reminder-status paid-status">Paid</span>', subs_html)
        self.assertIn("Unmark Paid", subs_html)

        subs = {s["name"]: s for s in storage.list_postgres_subscriptions(self.test_db, self.user_a)}
        nflx_id = subs["Netflix"]["id"]

        # Manually unmark paid -> Paid tag goes away and does NOT auto-re-mark on reload!
        unmark_resp = self.client.post(
            f"/subscriptions/{nflx_id}/unpaid",
            data={"csrf_token": csrf, "due_date": "2026-12-05"},
            follow_redirects=True,
        )
        self.assertEqual(unmark_resp.status_code, 200)
        unmarked_html = unmark_resp.get_data(as_text=True)
        self.assertIn("Bill unmarked as paid.", unmarked_html)
        self.assertNotIn('<span class="reminder-status paid-status">Paid</span>', unmarked_html)
        self.assertIn("Mark Paid", unmarked_html)

        # Reloading /subscriptions keeps it unmarked (not overridden by auto-detection)
        reload_html = self.client.get("/subscriptions").get_data(as_text=True)
        self.assertNotIn('<span class="reminder-status paid-status">Paid</span>', reload_html)

        # Clicking Remove on Netflix removes it from Recurring Bills AND removes the "Bills" tag from tx-nflx-manual!
        rm_resp = self.client.post(
            f"/subscriptions/remove/{nflx_id}",
            data={"csrf_token": csrf},
            follow_redirects=True,
        )
        self.assertEqual(rm_resp.status_code, 200)
        self.assertIsNone(self.test_store.get_transaction(self.user_a, "tx-nflx-manual")["budget_category"])
        subs_after_rm = storage.list_postgres_subscriptions(self.test_db, self.user_a)
        self.assertNotIn("Netflix", {s["name"] for s in subs_after_rm})


if __name__ == "__main__":
    unittest.main()
