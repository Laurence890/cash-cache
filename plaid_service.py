"""Plaid integration for Ca$h Cache (see the Plaid sequence diagram, steps 1-35).

Read only (SRS 12.2.1): the client refuses every Plaid endpoint that is not in
ALLOWED_ENDPOINTS, so the app cannot pay, transfer or cancel anything.

Pieces
  PlaidClient   talks to the Plaid REST API (class diagram: PlaidAPI)
  TokenCipher   encrypts access tokens before they are stored (Jira KAN-3)
  PlaidStore    Supabase tables plaid_items / plaid_accounts / plaid_transactions
  link_bank, sync_user, disconnect_item   the three phases of the diagram
"""
import logging
import os
import re
import uuid
from collections import Counter, OrderedDict, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger(__name__)

PLAID_HOSTS = {
    "sandbox": "https://sandbox.plaid.com",
    "production": "https://production.plaid.com",
}

# Read-only endpoints only (SRS 12.2.1, TC-09.8.1).
ALLOWED_ENDPOINTS = {
    "/link/token/create",
    "/item/public_token/exchange",
    "/accounts/get",
    "/transactions/sync",
    "/item/remove",  # disconnect: stops data access, moves no money
}

# What the user sees for each Plaid error code (SRS 11.1.7). Raw details only go to the log.
FRIENDLY_ERRORS = {
    "ITEM_LOGIN_REQUIRED": "Your bank needs you to sign in again. Use Reconnect on the Bank Accounts page.",
    "INVALID_PUBLIC_TOKEN": "That bank connection didn't finish. Please try connecting again.",
    "RATE_LIMIT_EXCEEDED": "Your bank data is being requested too often. Please try again in a few minutes.",
    "INSTITUTION_DOWN": "Your bank isn't responding right now. Please try again later.",
    "INSTITUTION_NOT_RESPONDING": "Your bank isn't responding right now. Please try again later.",
    "INSTITUTION_NOT_SUPPORTED": "This bank isn't supported yet.",
    "NETWORK_ERROR": "We couldn't reach our bank data provider. Check your connection and try again.",
}
DEFAULT_ERROR = "We couldn't retrieve your financial data right now. Please try again later."


def friendly_message(error):
    return FRIENDLY_ERRORS.get(getattr(error, "error_code", ""), DEFAULT_ERROR)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ======================================================================
# PlaidClient
# ======================================================================

class PlaidError(Exception):
    def __init__(self, error_code, message="", error_type="", request_id="", status=None):
        super().__init__(f"{error_code}: {message}")
        self.error_code = error_code
        self.message = message
        self.error_type = error_type
        self.request_id = request_id
        self.status = status


class PlaidClient:
    """Minimal Plaid REST client (class diagram: PlaidAPI)."""

    def __init__(self, client_id, secret, env="sandbox", http=None, timeout=15.0,
                 client_name="Ca$h Cache", country_codes=("US",)):
        if env not in PLAID_HOSTS:
            raise ValueError(f"PLAID_ENV must be one of {sorted(PLAID_HOSTS)}")
        self.client_id = client_id
        self.secret = secret
        self.env = env
        self.base_url = PLAID_HOSTS[env]
        self.client_name = client_name
        self.country_codes = list(country_codes)
        self.http = http or httpx.Client(timeout=timeout)

    @classmethod
    def from_env(cls, environ=None):
        """Build from PLAID_CLIENT_ID / PLAID_SECRET / PLAID_ENV, or None if unset.
        PLAID_ENV defaults to sandbox (TC-09.0.3)."""
        environ = os.environ if environ is None else environ
        client_id = environ.get("PLAID_CLIENT_ID")
        secret = environ.get("PLAID_SECRET")
        if not client_id or not secret:
            return None
        return cls(client_id, secret, env=environ.get("PLAID_ENV", "sandbox") or "sandbox")

    def _post(self, path, body):
        if path not in ALLOWED_ENDPOINTS:
            raise PermissionError(f"Plaid endpoint {path} is not allowed (read-only app)")
        payload = dict(body, client_id=self.client_id, secret=self.secret)
        try:
            response = self.http.post(self.base_url + path, json=payload)
        except httpx.HTTPError as exc:
            raise PlaidError("NETWORK_ERROR", str(exc)) from exc
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code != 200:
            raise PlaidError(data.get("error_code", "UNKNOWN_ERROR"),
                             data.get("error_message", ""),
                             data.get("error_type", ""),
                             data.get("request_id", ""),
                             response.status_code)
        return data

    def create_link_token(self, user_id, access_token=None):
        """Step 3. With access_token, makes an update-mode token to reconnect a bank."""
        body = {
            "user": {"client_user_id": str(user_id)},
            "client_name": self.client_name,
            "country_codes": self.country_codes,
            "language": "en",
        }
        if access_token:
            body["access_token"] = access_token
        else:
            body["products"] = ["transactions"]
        return self._post("/link/token/create", body)["link_token"]

    def exchange_public_token(self, public_token):
        """Step 13. Returns (access_token, item_id)."""
        data = self._post("/item/public_token/exchange", {"public_token": public_token})
        return data["access_token"], data["item_id"]

    def get_accounts(self, access_token):
        """Step 20 (retrieveAccount)."""
        return self._post("/accounts/get", {"access_token": access_token})["accounts"]

    def sync_transactions(self, access_token, cursor=None):
        """Steps 22-23: pages through /transactions/sync until has_more is False."""
        added, modified, removed = [], [], []
        while True:
            body = {"access_token": access_token}
            if cursor:
                body["cursor"] = cursor
            data = self._post("/transactions/sync", body)
            added += data.get("added", [])
            modified += data.get("modified", [])
            removed += data.get("removed", [])
            cursor = data.get("next_cursor", cursor)
            if not data.get("has_more"):
                break
        return {"added": added, "modified": modified, "removed": removed, "next_cursor": cursor}

    def remove_item(self, access_token):
        """Step 32 (disconnectAccount)."""
        self._post("/item/remove", {"access_token": access_token})


# ======================================================================
# TokenCipher
# ======================================================================

class TokenCipher:
    """Encrypts access tokens at rest with PLAID_TOKEN_KEY (a Fernet key)."""

    def __init__(self, key):
        self._fernet = Fernet(key.encode() if isinstance(key, str) else key)

    @classmethod
    def from_env(cls, environ=None):
        environ = os.environ if environ is None else environ
        key = environ.get("PLAID_TOKEN_KEY")
        if not key:
            return None
        try:
            return cls(key)
        except ValueError:
            log.error("PLAID_TOKEN_KEY is not a valid Fernet key; bank linking is disabled")
            return None

    def encrypt(self, token):
        return self._fernet.encrypt(token.encode()).decode()

    def decrypt(self, token):
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise PlaidError("TOKEN_DECRYPT_FAILED", "stored access token could not be decrypted") from exc


# ======================================================================
# PlaidStore (Supabase Postgres; see supabase/migrations/*_plaid_tables.sql)
# ======================================================================

def _plain(row):
    """Postgres hands back Decimal, date and datetime; the rest of the app (and
    jsonify) expects floats and ISO strings, like the old SQLite rows."""
    for key, value in row.items():
        if isinstance(value, Decimal):
            row[key] = float(value)
        elif isinstance(value, (date, datetime)):
            row[key] = value.isoformat()
    if "pending" in row:
        row["pending"] = bool(row["pending"])
    if "account_id" in row:
        acct = str(row.get("account_id") or "")
        row["is_manual"] = acct == "manual" or acct.startswith("manual:")
    return row


class PlaidStore:
    """Bank data for each user, in the Supabase tables plaid_items,
    plaid_accounts and plaid_transactions. Only the Flask server reads them
    (over DATABASE_URL), and access tokens are stored encrypted (TokenCipher).
    `user` is the Supabase auth UUID (session["user_id"])."""

    def __init__(self, db):
        self.db = db  # storage.PostgresDatabase

    # ---- items (one per bank login) -------------------------------------
    def save_item(self, user, item_id, access_token_enc, institution_id, institution_name):
        self.db.execute(
            "INSERT INTO public.plaid_items (item_id, user_key, access_token_enc, institution_id, "
            "institution_name, cursor, updated_at) VALUES (%s, %s, %s, %s, %s, NULL, now()) "
            "ON CONFLICT (item_id) DO UPDATE SET user_key = excluded.user_key, "
            "access_token_enc = excluded.access_token_enc, institution_id = excluded.institution_id, "
            "institution_name = excluded.institution_name, cursor = NULL, updated_at = now()",
            (item_id, user, access_token_enc, institution_id, institution_name))

    def get_items(self, user):
        rows = self.db.query("SELECT * FROM public.plaid_items WHERE user_key = %s "
                             "AND item_id NOT LIKE 'manual-item:%%' "
                             "ORDER BY updated_at", (user,))
        return [_plain(r) for r in rows]

    def get_item(self, user, item_id):
        row = self.db.one("SELECT * FROM public.plaid_items WHERE user_key = %s AND item_id = %s",
                          (user, item_id))
        return _plain(row) if row else None

    def set_cursor(self, item_id, cursor):
        self.db.execute("UPDATE public.plaid_items SET cursor = %s, updated_at = now() "
                        "WHERE item_id = %s", (cursor, item_id))

    def delete_item(self, user, item_id):
        """Deletes the item with its accounts and transactions (SRS 12.2.4).
        Manual/cash transactions belong to 'manual-item:<user>' so they are never removed.
        """
        with self.db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.plaid_transactions WHERE user_key = %s AND account_id IN "
                    "(SELECT account_id FROM public.plaid_accounts WHERE item_id = %s AND user_key = %s)",
                    (user, item_id, user),
                )
                cur.execute(
                    "DELETE FROM public.plaid_accounts WHERE item_id = %s AND user_key = %s",
                    (item_id, user),
                )
                cur.execute(
                    "DELETE FROM public.plaid_items WHERE item_id = %s AND user_key = %s",
                    (item_id, user),
                )

    # ---- accounts ------------------------------------------------------
    def upsert_accounts(self, user, item_id, institution_name, accounts, updated):
        rows = [(
            a["account_id"], item_id, user, institution_name, a.get("name") or "",
            a.get("mask"), a.get("type"), a.get("subtype"),
            (a.get("balances") or {}).get("current"),
            (a.get("balances") or {}).get("available"),
            (a.get("balances") or {}).get("iso_currency_code"),
            updated,
        ) for a in accounts]
        if rows:
            self.db.executemany(
                "INSERT INTO public.plaid_accounts (account_id, item_id, user_key, institution_name, "
                "name, mask, type, subtype, balance_current, balance_available, iso_currency_code, "
                "last_updated) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (account_id) DO UPDATE SET "
                "item_id = excluded.item_id, user_key = excluded.user_key, "
                "institution_name = excluded.institution_name, name = excluded.name, mask = excluded.mask, "
                "type = excluded.type, subtype = excluded.subtype, "
                "balance_current = excluded.balance_current, balance_available = excluded.balance_available, "
                "iso_currency_code = excluded.iso_currency_code, last_updated = excluded.last_updated",
                rows)

    def get_accounts(self, user):
        rows = self.db.query("SELECT * FROM public.plaid_accounts WHERE user_key = %s "
                             "AND account_id NOT LIKE 'manual:%%' "
                             "ORDER BY institution_name, name", (user,))
        return [_plain(r) for r in rows]

    # ---- transactions --------------------------------------------------
    def apply_transactions(self, user, added, modified, removed):
        tx_list = list(added) + list(modified)
        pending_ids = [t.get("pending_transaction_id") for t in tx_list if t.get("pending_transaction_id")]
        inherited = {}
        if pending_ids:
            placeholders = ",".join("%s" for _ in pending_ids)
            for row in self.db.query(
                f"SELECT transaction_id, budget_category FROM public.plaid_transactions "
                f"WHERE user_key = %s AND budget_category IS NOT NULL AND transaction_id IN ({placeholders})",
                (user, *pending_ids),
            ):
                inherited[row["transaction_id"]] = row["budget_category"]

        rows = [(
            t["transaction_id"], t["account_id"], user, float(t["amount"]), str(t["date"]),
            t.get("name") or "", t.get("merchant_name"),
            ((t.get("personal_finance_category") or {}).get("primary")
             or ", ".join(t.get("category") or []) or None),
            bool(t.get("pending")), t.get("pending_transaction_id"),
        ) for t in list(added) + list(modified)]
        if rows:
            self.db.executemany(
                "INSERT INTO public.plaid_transactions (transaction_id, account_id, user_key, amount, "
                "date, name, merchant_name, category, pending, pending_transaction_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (transaction_id) DO UPDATE SET "
                "account_id = excluded.account_id, amount = excluded.amount, date = excluded.date, "
                "name = excluded.name, merchant_name = excluded.merchant_name, "
                "category = excluded.category, pending = excluded.pending, "
                "pending_transaction_id = excluded.pending_transaction_id "
                "WHERE plaid_transactions.user_key = excluded.user_key",
                rows)
            carry_rows = [
                (inherited[t["pending_transaction_id"]], user, t["transaction_id"])
                for t in tx_list
                if t.get("pending_transaction_id") in inherited
            ]
            if carry_rows:
                self.db.executemany(
                    "UPDATE public.plaid_transactions SET budget_category = %s "
                    "WHERE user_key = %s AND transaction_id = %s AND budget_category IS NULL",
                    carry_rows)
        ids = [(user, r["transaction_id"]) for r in removed if r.get("transaction_id")]
        if ids:
            self.db.executemany("DELETE FROM public.plaid_transactions "
                                "WHERE user_key = %s AND transaction_id = %s", ids)

    def get_transactions(self, user, limit=None):
        sql = ("SELECT * FROM public.plaid_transactions WHERE user_key = %s "
               "ORDER BY date DESC, transaction_id")
        params = (user,)
        if limit:
            sql += " LIMIT %s"
            params = (user, int(limit))
        return [_plain(r) for r in self.db.query(sql, params)]

    def get_transaction(self, user, transaction_id):
        row = self.db.one(
            "SELECT * FROM public.plaid_transactions WHERE user_key = %s AND transaction_id = %s",
            (user, transaction_id),
        )
        return _plain(row) if row is not None else None

    def set_transaction_budget_category(self, user, transaction_id, budget_category):
        """Assign or clear (None) a user-chosen budget category on a transaction."""
        _, count = self.db.execute(
            "UPDATE public.plaid_transactions SET budget_category = %s "
            "WHERE user_key = %s AND transaction_id = %s",
            (budget_category, user, transaction_id),
        )
        return count > 0

    def set_transactions_budget_category(self, user, transaction_ids, budget_category):
        """Assign or clear a budget category across multiple user-owned transactions."""
        ids = [str(tx_id) for tx_id in transaction_ids if tx_id]
        if not ids:
            return 0
        placeholders = ",".join("%s" for _ in ids)
        _, count = self.db.execute(
            f"UPDATE public.plaid_transactions SET budget_category = %s "
            f"WHERE user_key = %s AND transaction_id IN ({placeholders})",
            (budget_category, user, *ids),
        )
        return count

    def assign_untagged_transactions_budget(self, user, transaction_ids, budget_category):
        """Set budget_category only on transactions where budget_category IS NULL.
        Never overrides user-selected budgets or explicit exclusions ('__none__').
        """
        ids = [str(tx_id) for tx_id in transaction_ids if tx_id]
        if not ids:
            return 0
        placeholders = ",".join("%s" for _ in ids)
        _, count = self.db.execute(
            f"UPDATE public.plaid_transactions SET budget_category = %s "
            f"WHERE user_key = %s AND transaction_id IN ({placeholders}) "
            f"AND budget_category IS NULL",
            (budget_category, user, *ids),
        )
        return count

    def _ensure_manual_account(self, user):
        """Ensure a hidden manual item/account row exists so manual expenses satisfy
        the plaid_transactions.account_id foreign key in Supabase."""
        item_id = f"manual-item:{user}"
        account_id = f"manual:{user}"
        self.db.execute(
            "INSERT INTO public.plaid_items (item_id, user_key, access_token_enc, "
            "institution_name, updated_at) VALUES (%s, %s, 'manual', 'Cash / Manual', %s) "
            "ON CONFLICT (item_id) DO NOTHING",
            (item_id, user, now_iso()),
        )
        self.db.execute(
            "INSERT INTO public.plaid_accounts (account_id, item_id, user_key, "
            "institution_name, name, type, subtype) "
            "VALUES (%s, %s, %s, 'Cash / Manual', 'Cash / Manual', 'depository', 'cash') "
            "ON CONFLICT (account_id) DO NOTHING",
            (account_id, item_id, user),
        )
        return account_id

    def add_manual_transaction(self, user, amount, tx_date, name, category=None, budget_category=None):
        """Insert a user-entered cash/manual expense mirroring Plaid's schema."""
        account_id = self._ensure_manual_account(user)
        tx_id = f"manual-{uuid.uuid4().hex}"
        self.db.execute(
            "INSERT INTO public.plaid_transactions (transaction_id, account_id, user_key, amount, date, "
            "name, merchant_name, category, budget_category, pending, pending_transaction_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, NULL)",
            (tx_id, account_id, user, round(float(amount), 2), tx_date, name, name, category, budget_category),
        )
        return tx_id

    def delete_manual_transaction(self, user, transaction_id):
        """Delete a user-entered manual/cash transaction (never deletes synced Plaid items)."""
        _, count = self.db.execute(
            "DELETE FROM public.plaid_transactions WHERE user_key = %s AND transaction_id = %s "
            "AND (account_id = 'manual' OR account_id LIKE 'manual:%%')",
            (user, transaction_id),
        )
        return count > 0


# ======================================================================
# The three phases of the sequence diagram
# ======================================================================

def link_bank(client, store, cipher, user, public_token, institution=None):
    """Steps 12-15: swap the public token, store the encrypted access token.
    Re-linking the same institution replaces the old item (TC-09.2.6)."""
    institution = institution or {}
    inst_id = institution.get("institution_id")
    access_token, item_id = client.exchange_public_token(public_token)
    if inst_id:
        for old in store.get_items(user):
            if old.get("institution_id") == inst_id and old["item_id"] != item_id:
                disconnect_item(client, store, cipher, user, old["item_id"])
    store.save_item(user, item_id, cipher.encrypt(access_token), inst_id,
                    institution.get("name") or "Linked bank")
    return item_id


def sync_user(client, store, cipher, user):
    """Steps 17-28. Returns {"errors": [messages], "relink": [item_ids]}.
    Saved data stays in the store, so pages fall back to it on failure (SRS 12.2.2)."""
    result = {"errors": [], "relink": []}
    for item in store.get_items(user):
        try:
            token = cipher.decrypt(item["access_token_enc"])
            store.upsert_accounts(user, item["item_id"], item.get("institution_name"),
                                  client.get_accounts(token), now_iso())
            sync = client.sync_transactions(token, item.get("cursor"))
            store.apply_transactions(user, sync["added"], sync["modified"], sync["removed"])
            store.set_cursor(item["item_id"], sync["next_cursor"])
        except PlaidError as exc:
            log.warning("Plaid sync failed for item %s: %s (request_id=%s)",
                        item.get("item_id"), exc.error_code, exc.request_id)
            if exc.error_code == "ITEM_LOGIN_REQUIRED":
                result["relink"].append(item["item_id"])
            message = friendly_message(exc)
            if message not in result["errors"]:
                result["errors"].append(message)
    return result


def disconnect_item(client, store, cipher, user, item_id):
    """Steps 31-35. Local data is deleted even if Plaid can't be reached, so
    retrieval stops either way (SRS 12.2.4). Returns False if the item isn't the user's."""
    item = store.get_item(user, item_id)
    if not item:
        return False
    try:
        client.remove_item(cipher.decrypt(item["access_token_enc"]))
    except PlaidError as exc:
        log.warning("Plaid /item/remove failed for %s: %s", item_id, exc.error_code)
    store.delete_item(user, item_id)
    return True


def monthly_spending(transactions, months=6):
    """Totals of posted spending per month, oldest first (see is_expense)."""
    totals = OrderedDict()
    for t in sorted(transactions, key=lambda t: str(t["date"])):
        if not is_expense(t):
            continue
        key = str(t["date"])[:7]
        totals[key] = totals.get(key, 0.0) + float(t["amount"])
    keys = list(totals)[-months:]
    labels = [datetime.strptime(k, "%Y-%m").strftime("%b %Y") for k in keys]
    return labels, [round(totals[k], 2) for k in keys]


# ======================================================================
# Spending insights from retrieved transactions (FR-3, FR-4, FR-8)
# ======================================================================

# Plaid-compatible categories for manual/cash expenses (key -> display label).
MANUAL_EXPENSE_CATEGORIES = (
    ("FOOD_AND_DRINK", "Food and Drink"),
    ("GENERAL_MERCHANDISE", "General Merchandise / Shopping"),
    ("TRANSPORTATION", "Transportation & Gas"),
    ("ENTERTAINMENT", "Entertainment"),
    ("RENT_AND_UTILITIES", "Rent & Utilities"),
    ("GENERAL_SERVICES", "Services"),
    ("MEDICAL", "Medical & Health"),
    ("PERSONAL_CARE", "Personal Care & Fitness"),
    ("TRAVEL", "Travel"),
    ("HOME_IMPROVEMENT", "Home Improvement"),
    ("OTHER", "Other"),
)
MANUAL_EXPENSE_CATEGORY_KEYS = {key for key, _ in MANUAL_EXPENSE_CATEGORIES}

# Budget names people type -> words in Plaid's personal_finance_category.
CATEGORY_ALIASES = {
    "groceries": "food", "grocery": "food", "dining": "food", "restaurants": "food",
    "shopping": "merchandise", "clothes": "merchandise", "clothing": "merchandise",
    "rent": "rent", "bills": "utilities", "gas": "transportation", "transport": "transportation",
    "car": "transportation", "health": "medical", "fitness": "personal", "gym": "personal",
    "fun": "entertainment", "movies": "entertainment", "subscriptions": "entertainment",
}
STOP_WORDS = {"and", "the", "other", "general"}


def _words(text):
    return {w for w in str(text or "").lower().replace("_", " ").replace(",", " ").replace("&", " ").split()
            if w not in STOP_WORDS and len(w) >= 3}


def category_matches(budget_category, tx_category):
    """'Food' matches FOOD_AND_DRINK, 'Groceries' matches FOOD_AND_DRINK, etc."""
    wanted = _words(budget_category)
    wanted |= {CATEGORY_ALIASES[w] for w in wanted if w in CATEGORY_ALIASES}
    return bool(wanted & _words(tx_category))


# Money that leaves an account without being spent: moving it to your own
# accounts (savings, CDs) or paying off a loan or credit card. A card payment
# would also double-count the purchases already made on that card.
NON_SPENDING_PREFIXES = ("TRANSFER", "LOAN_PAYMENTS", "INCOME", "PAYMENT")
INITIAL_BILL_CATEGORY_PREFIXES = ("RENT_AND_UTILITIES", "LOAN_PAYMENTS")


def is_spending_category(category):
    cat = str(category or "").upper().replace(", ", "_").replace(" ", "_")
    return not cat.startswith(NON_SPENDING_PREFIXES)


def is_initial_bill_category(category):
    """True for categories eligible for initial automatic bill detection (Rent & Utilities, Loan Payments)."""
    cat = str(category or "").upper().replace(", ", "_").replace(" ", "_")
    return cat.startswith(INITIAL_BILL_CATEGORY_PREFIXES)


def is_expense(t):
    """A posted purchase: money out (Plaid amount > 0) that isn't a transfer,
    a debt payment or income."""
    return (not t.get("pending") and float(t["amount"]) > 0
            and is_spending_category(t.get("category")))


def is_budgetable_transaction(t):
    """True when a transaction can appear in / be assigned to a budget (posted money out
    that is either a spending category, a loan/rent bill category, or explicitly tagged to a budget)."""
    if t.get("pending") or float(t["amount"]) <= 0:
        return False
    assigned = t.get("budget_category")
    if assigned and assigned != EXCLUDED_BUDGET_VALUE:
        return True
    return is_spending_category(t.get("category")) or is_initial_bill_category(t.get("category"))


EXCLUDED_BUDGET_VALUE = "__none__"


def transaction_matches_budget(t, budget_category):
    """Manual budget_category assignment overrides Plaid category keyword matching.
    EXCLUDED_BUDGET_VALUE ('__none__') explicitly removes the transaction from all budgets.
    """
    assigned = t.get("budget_category")
    if assigned == EXCLUDED_BUDGET_VALUE:
        return False
    if assigned:
        return assigned.strip().lower() == str(budget_category).strip().lower()
    return category_matches(budget_category, t.get("category"))


UNTAGGED_FILTER = "__untagged__"
TX_TYPE_FILTERS = (
    ("expense", "Expenses"),
    ("income", "Income & Transfers"),
    ("manual", "Cash / Manual"),
    ("pending", "Pending"),
)
TX_TYPE_FILTER_KEYS = {key for key, _ in TX_TYPE_FILTERS}


def matching_budgets(t, budgets):
    """Return budget category names that transaction `t` counts toward."""
    if not is_budgetable_transaction(t):
        return []
    return [
        b["category"] for b in budgets
        if transaction_matches_budget(t, b["category"])
    ]


def transaction_matches_type(t, type_key):
    """Check whether transaction `t` matches a transaction type filter key."""
    if type_key == "expense":
        return is_budgetable_transaction(t)
    if type_key == "income":
        return float(t["amount"]) < 0 or (
            not t.get("pending") and not is_spending_category(t.get("category"))
        )
    if type_key == "manual":
        return bool(t.get("is_manual") or t.get("account_id") == "manual")
    if type_key == "pending":
        return bool(t.get("pending"))
    return False


def filter_transactions(transactions, budgets, selected_budgets=(), selected_types=()):
    """Filter transactions by budget membership (plus untagged) and transaction type.

    Within each group, multiple checked filters are combined with OR.
    Across groups (budgets and types), filters are combined with AND.
    When neither group has any filter selected, all transactions are returned.
    """
    valid_budgets = {b["category"].lower() for b in budgets}
    budget_keys = set()
    include_untagged = False
    for val in selected_budgets:
        cleaned = str(val or "").strip()
        if cleaned == UNTAGGED_FILTER:
            include_untagged = True
        elif cleaned.lower() in valid_budgets:
            budget_keys.add(cleaned.lower())

    type_keys = {str(v or "").strip().lower() for v in selected_types} & TX_TYPE_FILTER_KEYS

    if not budget_keys and not include_untagged and not type_keys:
        return list(transactions)

    filtered = []
    for t in transactions:
        if type_keys and not any(transaction_matches_type(t, k) for k in type_keys):
            continue
        if budget_keys or include_untagged:
            matched_lower = {cat.lower() for cat in matching_budgets(t, budgets)}
            matches_budget = bool(matched_lower & budget_keys)
            matches_untagged = include_untagged and not matched_lower
            if not (matches_budget or matches_untagged):
                continue
        filtered.append(t)
    return filtered


_PROCESSOR_PREFIX_RE = re.compile(r"^(?:sq\s*\*|tst\s*\*|paypal\s*\*|sp\s+|pos\s+|ach\s+|debit\s+)", re.IGNORECASE)
_STORE_NUM_RE = re.compile(r"(?:#\s*\d+|\b\d+\b)")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_SOURCE_STOP_WORDS = {
    "the", "and", "for", "inc", "llc", "corp", "ltd", "co", "com", "net", "org", "www",
    "store", "shop", "market", "pos", "ach", "debit", "credit", "card", "payment", "purchase",
}


def _normalize_source(text):
    """Normalize a merchant/description string by removing processor prefixes, store IDs, and punctuation."""
    s = str(text or "").strip().lower()
    s = _PROCESSOR_PREFIX_RE.sub("", s)
    s = s.replace("'", "").replace("\u2019", "")
    s = _STORE_NUM_RE.sub(" ", s)
    s = _NON_ALNUM_RE.sub(" ", s)
    return " ".join(s.split())


def _source_tokens(text):
    norm = _normalize_source(text)
    return {w for w in norm.split() if len(w) >= 2 and w not in _SOURCE_STOP_WORDS}


def is_similar_source(tx_a, tx_b):
    """Return True when two transactions appear to come from the same or similar merchant/source."""
    merch_a = _normalize_source(tx_a.get("merchant_name"))
    merch_b = _normalize_source(tx_b.get("merchant_name"))
    if merch_a and merch_b and merch_a == merch_b:
        return True

    src_a = _normalize_source(tx_a.get("merchant_name") or tx_a.get("name"))
    src_b = _normalize_source(tx_b.get("merchant_name") or tx_b.get("name"))
    if not src_a or not src_b:
        return False
    if src_a == src_b:
        return True

    tokens_a = _source_tokens(src_a)
    tokens_b = _source_tokens(src_b)
    if not tokens_a or not tokens_b:
        return False

    shared = tokens_a & tokens_b
    if not shared:
        return False

    shorter, longer = (tokens_a, tokens_b) if len(tokens_a) <= len(tokens_b) else (tokens_b, tokens_a)
    if shorter <= longer:
        return True

    union_len = len(tokens_a | tokens_b)
    return len(shared) >= 2 or (len(shared) / union_len) >= 0.5


def find_similar_transactions(reference_tx, transactions, budget_category, limit=25):
    """Find unassigned posted expense transactions from a similar source."""
    if not reference_tx or not budget_category:
        return []
    ref_id = reference_tx.get("transaction_id")
    matches = []
    for candidate in transactions:
        if candidate.get("transaction_id") == ref_id:
            continue
        if candidate.get("budget_category"):
            continue
        if not is_expense(candidate):
            continue
        if is_similar_source(reference_tx, candidate):
            matches.append(candidate)
            if len(matches) >= limit:
                break
    return matches


def _classify_recurrence_interval(days):
    """Map an interval in days between consecutive charges to a cadence, or None."""
    if 6 <= days <= 8:
        return "weekly"
    if 13 <= days <= 16:
        return "biweekly"
    if 26 <= days <= 35:
        return "monthly"
    return None


def _infer_bill_category(name, plaid_category):
    """Map a Plaid category or merchant name to a key in storage.BILL_CATEGORIES."""
    text = f"{name or ''} {plaid_category or ''}".lower()
    if any(k in text for k in ("rent", "mortgage", "housing")):
        return "housing"
    if any(k in text for k in ("phone", "wireless", "internet", "telecom", "verizon", "at&t", "tmobile", "t-mobile", "comcast", "spectrum", "xfinity")):
        return "phone_internet"
    if any(k in text for k in ("utilities", "electric", "water", "power", "sewer", "pg&e", "edison", "gas bill")):
        return "utilities"
    if any(k in text for k in ("insurance", "geico", "progressive", "state farm", "allstate")):
        return "insurance"
    if any(k in text for k in ("loan", "student", "auto loan")):
        return "loan"
    if any(k in text for k in ("subscription", "entertainment", "netflix", "spotify", "hulu", "disney", "icloud", "apple", "gym", "fitness", "membership")):
        return "subscription"
    return "other"


def detect_recurring_expenses(transactions):
    """Detect recurring bill expenses across months or within the same month.

    Initial detection only considers bill categories such as Rent & Utilities and
    Loan Payments so everyday discretionary spending (e.g. fast food) is not
    added automatically as a recurring bill.
    """
    grouped = defaultdict(list)
    for t in transactions:
        if t.get("pending") or float(t["amount"]) <= 0:
            continue
        if not is_initial_bill_category(t.get("category")):
            continue
        source_key = _normalize_source(t.get("merchant_name") or t.get("name"))
        if not source_key:
            continue
        try:
            tx_date = date.fromisoformat(str(t["date"])[:10])
        except ValueError:
            continue
        grouped[source_key].append((tx_date, t))

    detected = []
    for source_key, items in grouped.items():
        items.sort(key=lambda pair: (pair[0], str(pair[1].get("transaction_id") or "")))
        distinct_dates = sorted({d for d, _ in items})
        if len(distinct_dates) < 2:
            continue

        cadences = [
            _classify_recurrence_interval((distinct_dates[i] - distinct_dates[i - 1]).days)
            for i in range(1, len(distinct_dates))
        ]
        valid_cadences = [c for c in cadences if c is not None]
        if not valid_cadences or cadences[-1] is None:
            continue

        top_cadence, top_count = Counter(valid_cadences).most_common(1)[0]
        if top_count < len(cadences) / 2:
            continue
        frequency = cadences[-1] if cadences[-1] == top_cadence else top_cadence

        txs = [t for _, t in items]
        amounts = sorted(float(t["amount"]) for t in txs)
        median_amt = amounts[len(amounts) // 2]
        latest = txs[-1]
        cat_upper = str(latest.get("category") or "").upper()
        if "UTILITIES" in cat_upper or "RENT" in cat_upper:
            tolerance = max(5.0, median_amt * 0.25)
        else:
            tolerance = max(2.0, median_amt * 0.15)
        if any(abs(float(t["amount"]) - median_amt) > tolerance for t in txs):
            continue

        display_name = str(latest.get("merchant_name") or latest.get("name") or source_key).strip()[:100]
        detected.append({
            "source_key": source_key,
            "name": display_name,
            "cost": round(float(latest["amount"]), 2),
            "due_date": items[-1][0].isoformat(),
            "frequency": frequency,
            "category": _infer_bill_category(display_name, latest.get("category")),
            "transaction_ids": [t["transaction_id"] for t in txs],
        })

    detected.sort(key=lambda item: (item["due_date"], item["name"].lower()))
    return detected


def spending_in_month(transactions, month, category=None):
    """Posted expenses in a YYYY-MM month, optionally only one budget category."""
    if category is None:
        return round(sum(float(t["amount"]) for t in transactions
                         if is_expense(t) and str(t["date"]).startswith(month)), 2)
    return round(sum(float(t["amount"]) for t in transactions
                     if is_budgetable_transaction(t) and str(t["date"]).startswith(month)
                     and transaction_matches_budget(t, category)), 2)


def compare_months(transactions, today):
    """This month's spending so far next to all of last month's (FR-4)."""
    this_month = today.strftime("%Y-%m")
    last = (today.replace(day=1) - timedelta(days=1))
    last_month = last.strftime("%Y-%m")
    current = spending_in_month(transactions, this_month)
    previous = spending_in_month(transactions, last_month)
    change = None if previous == 0 else round((current - previous) / previous * 100)
    return {"current": current, "previous": previous, "change": change,
            "current_label": today.strftime("%B %Y"), "previous_label": last.strftime("%B %Y")}
