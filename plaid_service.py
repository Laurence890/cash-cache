"""Plaid integration for Ca$h Cache (see the Plaid sequence diagram, steps 1-35).

Read only (SRS 12.2.1): the client refuses every Plaid endpoint that is not in
ALLOWED_ENDPOINTS, so the app cannot pay, transfer or cancel anything.

Pieces
  PlaidClient   talks to the Plaid REST API (class diagram: PlaidAPI)
  TokenCipher   encrypts access tokens before they are stored (Jira KAN-3)
  PlaidStore    local database tables plaid_items / plaid_accounts / plaid_transactions
  link_bank, sync_user, disconnect_item   the three phases of the diagram
"""
import logging
import os
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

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
# PlaidStore (local SQLite database; see storage.py for the tables)
# ======================================================================

class PlaidStore:
    """Bank data stored in Supabase PostgreSQL."""

    def __init__(self, db):
        self.db = db

    # ---- items ---------------------------------------------------------

    def save_item(self, user, item_id, access_token_enc, institution_id, institution_name):
        self.db.execute(
            """
            INSERT INTO public.plaid_items
                (item_id, user_key, access_token_enc, institution_id,
                 institution_name, cursor, updated_at)
            VALUES (%s, %s, %s, %s, %s, NULL, %s)
            ON CONFLICT (item_id) DO UPDATE SET
                access_token_enc = EXCLUDED.access_token_enc,
                institution_id = EXCLUDED.institution_id,
                institution_name = EXCLUDED.institution_name,
                cursor = NULL,
                updated_at = EXCLUDED.updated_at
            WHERE public.plaid_items.user_key = EXCLUDED.user_key
            """,
            (item_id, user, access_token_enc, institution_id,
             institution_name, now_iso())
        )

    def get_items(self, user):
        return self.db.query(
            """
            SELECT *
            FROM public.plaid_items
            WHERE user_key = %s
            ORDER BY updated_at
            """,
            (user,)
        )

    def get_item(self, user, item_id):
        return self.db.one(
            """
            SELECT *
            FROM public.plaid_items
            WHERE user_key = %s AND item_id = %s
            """,
            (user, item_id)
        )

    def set_cursor(self, user, item_id, cursor):
        self.db.execute(
            """
            UPDATE public.plaid_items
            SET cursor = %s, updated_at = %s
            WHERE user_key = %s AND item_id = %s
            """,
            (cursor, now_iso(), user, item_id)
        )

    def delete_item(self, user, item_id):
        """Deletes the item and its associated accounts and transactions."""
        with self.db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM public.plaid_transactions
                    WHERE user_key = %s
                    AND account_id IN (
                        SELECT account_id
                        FROM public.plaid_accounts
                        WHERE item_id = %s AND user_key = %s
                    )
                    """,
                    (user, item_id, user)
                )

                cur.execute(
                    """
                    DELETE FROM public.plaid_accounts
                    WHERE item_id = %s AND user_key = %s
                    """,
                    (item_id, user)
                )

                cur.execute(
                    """
                    DELETE FROM public.plaid_items
                    WHERE item_id = %s AND user_key = %s
                    """,
                    (item_id, user)
                )

    # ---- accounts ------------------------------------------------------

    def upsert_accounts(self, user, item_id, institution_name, accounts, updated):
        rows = [
            (
                a["account_id"],
                item_id,
                user,
                institution_name,
                a.get("name") or "",
                a.get("mask"),
                a.get("type"),
                a.get("subtype"),
                (a.get("balances") or {}).get("current"),
                (a.get("balances") or {}).get("available"),
                (a.get("balances") or {}).get("iso_currency_code"),
                updated,
            )
            for a in accounts
        ]

        if rows:
            self.db.executemany(
                """
                INSERT INTO public.plaid_accounts
                    (account_id, item_id, user_key, institution_name,
                     name, mask, type, subtype, balance_current,
                     balance_available, iso_currency_code, last_updated)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (account_id) DO UPDATE SET
                    item_id = EXCLUDED.item_id,
                    user_key = EXCLUDED.user_key,
                    institution_name = EXCLUDED.institution_name,
                    name = EXCLUDED.name,
                    mask = EXCLUDED.mask,
                    type = EXCLUDED.type,
                    subtype = EXCLUDED.subtype,
                    balance_current = EXCLUDED.balance_current,
                    balance_available = EXCLUDED.balance_available,
                    iso_currency_code = EXCLUDED.iso_currency_code,
                    last_updated = EXCLUDED.last_updated
                """,
                rows
            )

    def get_accounts(self, user):
        rows = self.db.query(
            """
            SELECT *
            FROM public.plaid_accounts
            WHERE user_key = %s
            ORDER BY institution_name, name
            """,
            (user,)
        )

        # psycopg returns NUMERIC columns as Decimal.
        for row in rows:
            if row["balance_current"] is not None:
                row["balance_current"] = float(row["balance_current"])
            if row["balance_available"] is not None:
                row["balance_available"] = float(row["balance_available"])

        return rows

    # ---- transactions --------------------------------------------------

    def apply_transactions(self, user, added, modified, removed):
        rows = [
            (
                t["transaction_id"],
                t["account_id"],
                user,
                float(t["amount"]),
                str(t["date"]),
                t.get("name") or "",
                t.get("merchant_name"),
                (
                    (t.get("personal_finance_category") or {}).get("primary")
                    or ", ".join(t.get("category") or [])
                    or None
                ),
                bool(t.get("pending")),
                t.get("pending_transaction_id"),
            )
            for t in list(added) + list(modified)
        ]

        if rows:
            self.db.executemany(
                """
                INSERT INTO public.plaid_transactions
                    (transaction_id, account_id, user_key, amount, date,
                     name, merchant_name, category, pending,
                     pending_transaction_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (transaction_id) DO UPDATE SET
                    account_id = EXCLUDED.account_id,
                    amount = EXCLUDED.amount,
                    date = EXCLUDED.date,
                    name = EXCLUDED.name,
                    merchant_name = EXCLUDED.merchant_name,
                    category = EXCLUDED.category,
                    pending = EXCLUDED.pending,
                    pending_transaction_id = EXCLUDED.pending_transaction_id
                WHERE public.plaid_transactions.user_key = EXCLUDED.user_key
                """,
                rows
            )

        ids = [
            (user, r["transaction_id"])
            for r in removed
            if r.get("transaction_id")
        ]

        if ids:
            self.db.executemany(
                """
                DELETE FROM public.plaid_transactions
                WHERE user_key = %s AND transaction_id = %s
                """,
                ids
            )

    def get_transactions(self, user, limit=None):
        sql = """
            SELECT *
            FROM public.plaid_transactions
            WHERE user_key = %s
            ORDER BY date DESC, transaction_id
        """
        params = (user,)

        if limit:
            sql += " LIMIT %s"
            params = (user, int(limit))

        rows = self.db.query(sql, params)

        for row in rows:
            row["pending"] = bool(row["pending"])
            row["amount"] = float(row["amount"])

        return rows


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
            store.set_cursor(user, item["item_id"], sync["next_cursor"])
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


def is_spending_category(category):
    cat = str(category or "").upper().replace(", ", "_").replace(" ", "_")
    return not cat.startswith(NON_SPENDING_PREFIXES)


def is_expense(t):
    """A posted purchase: money out (Plaid amount > 0) that isn't a transfer,
    a debt payment or income."""
    return (not t.get("pending") and float(t["amount"]) > 0
            and is_spending_category(t.get("category")))


def spending_in_month(transactions, month, category=None):
    """Posted expenses in a YYYY-MM month, optionally only one budget category."""
    return round(sum(float(t["amount"]) for t in transactions
                     if is_expense(t) and str(t["date"]).startswith(month)
                     and (category is None or category_matches(category, t.get("category")))), 2)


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
