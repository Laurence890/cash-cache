"""PostgreSQL database layer for Ca$h Cache (Supabase PostgreSQL).

Every user's data is persisted in Postgres and scoped by user_key / user UUID.
Bank access tokens are stored Fernet-encrypted by plaid_service; nothing in here
is ever sent to the browser as-is.
"""
import calendar
import os
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
import psycopg
from psycopg.rows import dict_row
import points

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS public.plaid_items (
    item_id           TEXT PRIMARY KEY,
    user_key          TEXT NOT NULL,
    access_token_enc  TEXT NOT NULL,
    institution_id    TEXT,
    institution_name  TEXT,
    cursor            TEXT,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS plaid_items_user ON public.plaid_items (user_key);

CREATE TABLE IF NOT EXISTS public.plaid_accounts (
    account_id         TEXT PRIMARY KEY,
    item_id            TEXT NOT NULL,
    user_key           TEXT NOT NULL,
    institution_name   TEXT,
    name               TEXT NOT NULL DEFAULT '',
    mask               TEXT,
    type               TEXT,
    subtype            TEXT,
    balance_current    DOUBLE PRECISION,
    balance_available  DOUBLE PRECISION,
    iso_currency_code  TEXT,
    last_updated       TEXT
);
CREATE INDEX IF NOT EXISTS plaid_accounts_user ON public.plaid_accounts (user_key);

CREATE TABLE IF NOT EXISTS public.plaid_transactions (
    transaction_id          TEXT PRIMARY KEY,
    account_id              TEXT NOT NULL,
    user_key                TEXT NOT NULL,
    amount                  DOUBLE PRECISION NOT NULL,
    date                    TEXT NOT NULL,
    name                    TEXT NOT NULL DEFAULT '',
    merchant_name           TEXT,
    category                TEXT,
    budget_category         TEXT,
    pending                 BOOLEAN NOT NULL DEFAULT FALSE,
    pending_transaction_id  TEXT
);
CREATE INDEX IF NOT EXISTS plaid_tx_user_date ON public.plaid_transactions (user_key, date DESC);
ALTER TABLE public.plaid_transactions ADD COLUMN IF NOT EXISTS budget_category TEXT;

CREATE TABLE IF NOT EXISTS public.budgets (
    id            SERIAL PRIMARY KEY,
    user_key      TEXT NOT NULL,
    category      TEXT NOT NULL,
    amount_limit  DOUBLE PRECISION NOT NULL,
    spent         DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS budgets_user_category ON public.budgets (user_key, LOWER(category));

CREATE TABLE IF NOT EXISTS public.savings_goals (
    id            SERIAL PRIMARY KEY,
    user_key      TEXT NOT NULL,
    name          TEXT NOT NULL,
    target        DOUBLE PRECISION NOT NULL,
    saved         DOUBLE PRECISION NOT NULL DEFAULT 0,
    deadline      TEXT,
    completed_on  TEXT,
    created_on    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS goals_user ON public.savings_goals (user_key);

CREATE TABLE IF NOT EXISTS public.sync_days (
    user_key  TEXT NOT NULL,
    day       TEXT NOT NULL,
    PRIMARY KEY (user_key, day)
);

ALTER TABLE public.subscriptions ADD COLUMN IF NOT EXISTS source_key TEXT;
ALTER TABLE public.subscriptions ADD COLUMN IF NOT EXISTS is_auto BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE public.subscriptions ADD COLUMN IF NOT EXISTS due_date_locked BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE public.subscriptions ADD COLUMN IF NOT EXISTS frequency TEXT NOT NULL DEFAULT 'monthly';

ALTER TABLE public.bill_payments ADD COLUMN IF NOT EXISTS is_auto BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE public.bill_payments ADD COLUMN IF NOT EXISTS unmarked BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE public.bill_payments ADD COLUMN IF NOT EXISTS transaction_id TEXT;

CREATE TABLE IF NOT EXISTS public.dismissed_recurring_bills (
    user_key    TEXT NOT NULL,
    source_key  TEXT NOT NULL,
    PRIMARY KEY (user_key, source_key)
);
"""


class PostgresDatabase:
    def __init__(self, database_url):
        if not database_url:
            raise ValueError("DATABASE_URL is missing.")

        self.database_url = database_url
        self._schema_ready = False
        self._schema_lock = threading.Lock()

    @classmethod
    def from_env(cls):
        return cls(os.getenv("DATABASE_URL"))

    @contextmanager
    def connect(self):
        with psycopg.connect(
            self.database_url,
            row_factory=dict_row,
            connect_timeout=10
        ) as conn:
            yield conn

    def ensure_schema(self):
        """Create app-managed public.* tables in Postgres once if missing."""
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            with self.connect() as conn:
                with conn.cursor() as cur:
                    for stmt in POSTGRES_SCHEMA.split(";"):
                        stmt = stmt.strip()
                        if stmt:
                            cur.execute(stmt)
            self._schema_ready = True

    def query(self, sql, params=()):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql, params=()):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)

                result = cur.fetchone() if cur.description else None

                return result, cur.rowcount

    def executemany(self, sql, rows):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, rows)


# ======================================================================
# Subscriptions and bills
# ======================================================================

MONTH_NAMES = list(calendar.month_name)[1:]

# Recurring bill types, in the order the page lists them: key -> (label, icon).
# Icons are Lucide names.
BILL_CATEGORIES = {
    "housing": ("Rent & Mortgage", "house"),
    "utilities": ("Utilities", "zap"),
    "phone_internet": ("Phone & Internet", "wifi"),
    "insurance": ("Insurance", "shield-check"),
    "subscription": ("Subscriptions", "repeat"),
    "loan": ("Loans & Credit", "landmark"),
    "other": ("Other", "receipt"),
}
DEFAULT_BILL_CATEGORY = "other"


def renewal_label(due_date):
    d = date.fromisoformat(due_date)
    return f"Renews {MONTH_NAMES[d.month - 1]} {d.day}"


def add_months(d, months=1):
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def list_postgres_subscriptions(db, user):
    rows = db.query(
        """
        SELECT *
        FROM public.subscriptions
        WHERE user_key = %s
        ORDER BY id
        """,
        (user,)
    )

    for row in rows:
        row["due_date"] = str(row["due_date"])
        row["cost"] = float(row["cost"])
        row["is_auto"] = bool(row.get("is_auto"))
        row["due_date_locked"] = bool(row.get("due_date_locked"))
        row["frequency"] = row.get("frequency") or "monthly"

        row["billing_date"] = renewal_label(row["due_date"])

        if row.get("category") not in BILL_CATEGORIES:
            row["category"] = DEFAULT_BILL_CATEGORY

        row["category_label"], row["category_icon"] = (
            BILL_CATEGORIES[row["category"]]
        )

    return rows


def add_postgres_subscription(
    db, user, name, cost, due_date,
    color="new-subscription-card",
    category="subscription",
    source_key=None,
    is_auto=False,
    due_date_locked=True,
    frequency="monthly",
):
    if category not in BILL_CATEGORIES:
        raise ValueError(f"Unknown bill category: {category}")

    with db.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.subscriptions
                (user_key, name, cost, due_date, color, category,
                 source_key, is_auto, due_date_locked, frequency)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (user, name, cost, due_date, color, category,
                 source_key, bool(is_auto), bool(due_date_locked), frequency),
            )
            if not is_auto and source_key:
                cur.execute(
                    "DELETE FROM public.dismissed_recurring_bills "
                    "WHERE user_key = %s AND LOWER(source_key) = LOWER(%s)",
                    (user, source_key),
                )


def remove_postgres_subscription(db, user, subscription_id):
    with db.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name, source_key, is_auto FROM public.subscriptions "
                "WHERE id = %s AND user_key = %s",
                (subscription_id, user),
            )
            existing = cur.fetchone()
            if existing is None:
                return None
            cur.execute(
                "DELETE FROM public.bill_payments WHERE subscription_id = %s AND user_key = %s",
                (subscription_id, user),
            )
            cur.execute(
                "DELETE FROM public.subscriptions WHERE id = %s AND user_key = %s",
                (subscription_id, user),
            )
            if existing.get("is_auto") and existing.get("source_key"):
                cur.execute(
                    "INSERT INTO public.dismissed_recurring_bills (user_key, source_key) "
                    "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (user, existing["source_key"].lower()),
                )
            return existing


def update_postgres_subscription_due_date(db, user, subscription_id, due_date):
    """Update a bill's due date and lock it against automatic detection overrides."""
    _, count = db.execute(
        """
        UPDATE public.subscriptions
        SET due_date = %s, due_date_locked = TRUE
        WHERE id = %s AND user_key = %s
        """,
        (due_date, subscription_id, user),
    )
    return count > 0


def upsert_auto_recurring_bill(
    db, user, source_key, name, cost, due_date,
    category="subscription", frequency="monthly"
):
    """Create or update an auto-detected recurring bill.
    Never overrides due_date when due_date_locked is True (manual bills or user-edited dates).
    Skips bills the user explicitly removed earlier.
    """
    if category not in BILL_CATEGORIES:
        category = DEFAULT_BILL_CATEGORY

    norm_key = str(source_key or "").strip().lower()
    if not norm_key:
        return False

    dismissed = db.one(
        "SELECT 1 AS x FROM public.dismissed_recurring_bills "
        "WHERE user_key = %s AND LOWER(source_key) = LOWER(%s)",
        (user, norm_key),
    )
    if dismissed:
        return False

    existing = db.one(
        """
        SELECT id, due_date, is_auto, due_date_locked, source_key
        FROM public.subscriptions
        WHERE user_key = %s
          AND (LOWER(COALESCE(source_key, '')) = LOWER(%s) OR LOWER(name) = LOWER(%s))
        ORDER BY id
        LIMIT 1
        """,
        (user, norm_key, name),
    )

    if existing is None:
        add_postgres_subscription(
            db,
            user,
            name[:100],
            round(float(cost), 2),
            due_date,
            color="new-subscription-card",
            category=category,
            source_key=norm_key,
            is_auto=True,
            due_date_locked=False,
            frequency=frequency,
        )
        return True

    if existing.get("due_date_locked"):
        # User-entered or user-edited due date: never override due_date.
        if not existing.get("source_key"):
            db.execute(
                "UPDATE public.subscriptions SET source_key = %s WHERE id = %s AND user_key = %s",
                (norm_key, existing["id"], user),
            )
        if existing.get("is_auto"):
            db.execute(
                "UPDATE public.subscriptions SET cost = %s, frequency = %s WHERE id = %s AND user_key = %s",
                (round(float(cost), 2), frequency, existing["id"], user),
            )
        return False

    new_due = due_date if str(due_date) >= str(existing["due_date"]) else str(existing["due_date"])
    db.execute(
        """
        UPDATE public.subscriptions
        SET cost = %s, due_date = %s, frequency = %s, category = %s, source_key = %s
        WHERE id = %s AND user_key = %s AND due_date_locked = FALSE
        """,
        (round(float(cost), 2), new_due, frequency, category, norm_key, existing["id"], user),
    )
    return True


def record_postgres_bill_payment(
    db, user, sub_id, expected_due, paid_on, window_days=30
):
    with db.connect() as conn:
        with conn.cursor() as cur:

            cur.execute(
                """
                SELECT id, name, due_date, frequency
                FROM public.subscriptions
                WHERE id = %s AND user_key = %s
                FOR UPDATE
                """,
                (sub_id, user)
            )

            sub = cur.fetchone()

            if sub is None:
                return "not_found"

            raw_due = sub["due_date"]
            due = raw_due if isinstance(raw_due, date) else date.fromisoformat(str(raw_due)[:10])

            if due != expected_due:
                return "already_processed"

            if (due - paid_on).days > window_days:
                return "too_early"

            on_time = paid_on <= due

            # Record the bill payment (or reactivate if previously unmarked).
            cur.execute(
                """
                SELECT unmarked
                FROM public.bill_payments
                WHERE subscription_id = %s AND due_date = %s AND user_key = %s
                """,
                (sub_id, due, user),
            )
            existing_payment = cur.fetchone()

            if existing_payment is not None and not existing_payment.get("unmarked"):
                return "already_processed"

            cur.execute(
                """
                INSERT INTO public.bill_payments
                    (subscription_id, user_key, due_date,
                     paid_on, on_time, is_auto, unmarked)
                VALUES (%s, %s, %s, %s, %s, FALSE, FALSE)
                ON CONFLICT (subscription_id, due_date)
                DO UPDATE SET paid_on = EXCLUDED.paid_on,
                              on_time = EXCLUDED.on_time,
                              is_auto = FALSE,
                              unmarked = FALSE
                """,
                (sub_id, user, due, paid_on, on_time)
            )

            # Advance the billing date and lock it so older transactions don't pull it back.
            freq = sub.get("frequency") or "monthly"
            if freq == "weekly":
                next_due = due + timedelta(days=7)
            elif freq == "biweekly":
                next_due = due + timedelta(days=14)
            else:
                next_due = add_months(due)

            cur.execute(
                """
                UPDATE public.subscriptions
                SET due_date = %s, due_date_locked = TRUE
                WHERE id = %s AND user_key = %s
                """,
                (next_due, sub_id, user)
            )

            # Award points for paying on time.
            if on_time:
                period = f"{sub_id}:{due.isoformat()}"

                awarded = points.award_postgres_cursor(
                    cur,
                    user,
                    "bill",
                    period,
                    paid_on
                )

                if awarded:
                    return "on_time_rewarded"

                return "on_time"

            return "late"


def list_postgres_bill_payments(db, user):
    """Return all bill_payments rows for user normalized for Python."""
    rows = db.query(
        """
        SELECT subscription_id, due_date, paid_on, on_time,
               COALESCE(is_auto, FALSE) AS is_auto,
               COALESCE(unmarked, FALSE) AS unmarked,
               transaction_id
        FROM public.bill_payments
        WHERE user_key = %s
        ORDER BY due_date DESC
        """,
        (user,),
    )
    for row in rows:
        row["due_date"] = str(row["due_date"])
        row["paid_on"] = str(row["paid_on"])
        row["on_time"] = bool(row["on_time"])
        row["is_auto"] = bool(row["is_auto"])
        row["unmarked"] = bool(row["unmarked"])
    return rows


def auto_mark_postgres_bill_paid(db, user, sub_id, due_date_str, paid_on_str, transaction_id=None):
    """Automatically mark a bill paid from a matching transaction unless already paid or unmarked."""
    due_d = date.fromisoformat(str(due_date_str)[:10])
    paid_d = date.fromisoformat(str(paid_on_str)[:10])
    on_time = paid_d <= due_d
    _, count = db.execute(
        """
        INSERT INTO public.bill_payments
            (subscription_id, user_key, due_date, paid_on, on_time, is_auto, unmarked, transaction_id)
        VALUES (%s, %s, %s, %s, %s, TRUE, FALSE, %s)
        ON CONFLICT (subscription_id, due_date) DO NOTHING
        """,
        (sub_id, user, due_d, paid_d, on_time, transaction_id),
    )
    return count > 0


def unmark_postgres_bill_paid(db, user, sub_id, expected_due_str):
    """Manually unmark a bill payment so it shows unpaid and isn't auto-marked again for that cycle."""
    due_d = date.fromisoformat(str(expected_due_str)[:10])
    with db.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, due_date, is_auto FROM public.subscriptions WHERE id = %s AND user_key = %s",
                (sub_id, user),
            )
            sub = cur.fetchone()
            if sub is None:
                return False

            cur.execute(
                """
                SELECT is_auto, unmarked
                FROM public.bill_payments
                WHERE subscription_id = %s AND due_date = %s AND user_key = %s
                """,
                (sub_id, due_d, user),
            )
            pay = cur.fetchone()
            if pay is None or pay.get("unmarked"):
                return False

            cur.execute(
                """
                UPDATE public.bill_payments
                SET unmarked = TRUE
                WHERE subscription_id = %s AND due_date = %s AND user_key = %s
                """,
                (sub_id, due_d, user),
            )

            # If a manual Mark Paid had advanced sub.due_date past expected_due, restore expected_due.
            cur_due = sub["due_date"]
            cur_due_d = cur_due if isinstance(cur_due, date) else date.fromisoformat(str(cur_due)[:10])
            if not pay.get("is_auto") and cur_due_d > due_d:
                cur.execute(
                    "UPDATE public.subscriptions SET due_date = %s WHERE id = %s AND user_key = %s",
                    (due_d, sub_id, user),
                )
            return True


def undismiss_recurring_bill(db, user, source_key):
    """Allow a previously removed source_key to reappear when manually re-added to Bills."""
    if not source_key:
        return
    db.execute(
        "DELETE FROM public.dismissed_recurring_bills "
        "WHERE user_key = %s AND LOWER(source_key) = LOWER(%s)",
        (user, source_key),
    )


# ======================================================================
# Budgets
# ======================================================================

def list_budgets(db, user):
    rows = db.query(
        "SELECT id, user_key, category, amount_limit, spent "
        "FROM public.budgets WHERE user_key = %s ORDER BY id",
        (user,),
    )
    for row in rows:
        row["amount_limit"] = float(row["amount_limit"])
        row["limit"] = row["amount_limit"]
        row["spent"] = float(row["spent"])
    return rows


def budget_exists(db, user, category):
    return bool(db.one(
        "SELECT 1 AS x FROM public.budgets WHERE user_key = %s AND LOWER(category) = LOWER(%s)",
        (user, category),
    ))


def add_budget(db, user, category, limit, spent=0.0):
    db.execute(
        "INSERT INTO public.budgets (user_key, category, amount_limit, spent) "
        "VALUES (%s, %s, %s, %s)",
        (user, category, limit, spent),
    )


def remove_budget_at(db, user, index):
    rows = list_budgets(db, user)
    if 0 <= index < len(rows):
        target = rows[index]
        with db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.budgets WHERE id = %s AND user_key = %s",
                    (target["id"], user),
                )
                cur.execute(
                    "UPDATE public.plaid_transactions SET budget_category = NULL "
                    "WHERE user_key = %s AND LOWER(budget_category) = LOWER(%s)",
                    (user, target["category"]),
                )
        return True
    return False


def set_budget_spent(db, user, budget_id, spent):
    db.execute(
        "UPDATE public.budgets SET spent = %s WHERE id = %s AND user_key = %s",
        (spent, budget_id, user),
    )

# ---- Budgets in Supabase (public.budgets) ----------------------------

def _plain_row(row):
    """Decimal -> float and date -> ISO string, so templates and sums behave
    like they did with SQLite rows."""
    for key, value in row.items():
        if isinstance(value, Decimal):
            row[key] = float(value)
        elif isinstance(value, (date, datetime)):
            row[key] = value.isoformat()
    return row


def list_postgres_budgets(db, user):
    rows = db.query("SELECT id, user_key, category, amount_limit, spent FROM public.budgets "
                    "WHERE user_key = %s ORDER BY id", (user,))
    for row in rows:
        _plain_row(row)
        row["limit"] = row["amount_limit"]
    return rows


def postgres_budget_exists(db, user, category):
    return bool(db.one("SELECT 1 AS x FROM public.budgets "
                       "WHERE user_key = %s AND lower(category) = lower(%s)", (user, category)))


def add_postgres_budget(db, user, category, limit, spent=0.0):
    """Returns False if the user already has a budget with that name
    (the unique index catches two sign-ups racing each other)."""
    try:
        db.execute("INSERT INTO public.budgets (user_key, category, amount_limit, spent) "
                   "VALUES (%s, %s, %s, %s)", (user, category, limit, spent))
    except psycopg.errors.UniqueViolation:
        return False
    return True


def remove_postgres_budget_at(db, user, index):
    """Removes the budget at this position in list_postgres_budgets and clears
    any manual budget_category assignments pointing to that budget."""
    rows = list_postgres_budgets(db, user)
    if 0 <= index < len(rows):
        target = rows[index]
        with db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.budgets WHERE id = %s AND user_key = %s",
                    (target["id"], user),
                )
                cur.execute(
                    "UPDATE public.plaid_transactions SET budget_category = NULL "
                    "WHERE user_key = %s AND LOWER(budget_category) = LOWER(%s)",
                    (user, target["category"]),
                )
        return True
    return False


def remove_budget_at(db, user, index):
    return remove_postgres_budget_at(db, user, index)


def update_postgres_budget(db, user, budget_id, new_category, new_limit):
    """Update a budget's name and limit, keeping any manual transaction tags in sync.
    Returns 'ok', 'duplicate', or 'not_found'.
    """
    existing = db.one(
        "SELECT id, category FROM public.budgets WHERE id = %s AND user_key = %s",
        (budget_id, user),
    )
    if existing is None:
        return "not_found"

    conflict = db.one(
        "SELECT 1 AS x FROM public.budgets "
        "WHERE user_key = %s AND LOWER(category) = LOWER(%s) AND id <> %s",
        (user, new_category, budget_id),
    )
    if conflict is not None:
        return "duplicate"

    old_category = existing["category"]
    try:
        with db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.budgets SET category = %s, amount_limit = %s "
                    "WHERE id = %s AND user_key = %s",
                    (new_category, new_limit, budget_id, user),
                )
                if old_category != new_category:
                    cur.execute(
                        "UPDATE public.plaid_transactions SET budget_category = %s "
                        "WHERE user_key = %s AND LOWER(budget_category) = LOWER(%s)",
                        (new_category, user, old_category),
                    )
    except psycopg.errors.UniqueViolation:
        return "duplicate"
    return "ok"


# ======================================================================
# Savings goals
# ======================================================================

def list_goals(db, user):
    rows = db.query(
        "SELECT id, user_key, name, target, saved, deadline, completed_on, created_on "
        "FROM public.savings_goals WHERE user_key = %s "
        "ORDER BY (completed_on IS NOT NULL), id",
        (user,),
    )
    for row in rows:
        row["target"] = float(row["target"])
        row["saved"] = float(row["saved"])
    return rows


def add_goal(db, user, name, target, deadline, today):
    row, _ = db.execute(
        "INSERT INTO public.savings_goals (user_key, name, target, deadline, created_on) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (user, name, target, deadline, today.isoformat()),
    )
    return row["id"] if row else None


def get_goal(db, user, goal_id):
    row = db.one(
        "SELECT id, user_key, name, target, saved, deadline, completed_on, created_on "
        "FROM public.savings_goals WHERE id = %s AND user_key = %s",
        (goal_id, user),
    )
    if row:
        row["target"] = float(row["target"])
        row["saved"] = float(row["saved"])
    return row


def add_to_goal(db, user, goal_id, amount, today):
    """Adds money to a goal. Returns the goal, with just_completed=True the first
    time it reaches its target."""
    goal = get_goal(db, user, goal_id)
    if not goal:
        return None
    saved = round(goal["saved"] + amount, 2)
    just_completed = goal["completed_on"] is None and saved >= goal["target"]
    completed_on = today.isoformat() if just_completed else goal["completed_on"]
    db.execute(
        "UPDATE public.savings_goals SET saved = %s, completed_on = %s "
        "WHERE id = %s AND user_key = %s",
        (saved, completed_on, goal_id, user),
    )
    goal.update(saved=saved, completed_on=completed_on, just_completed=just_completed)
    return goal


def delete_goal(db, user, goal_id):
    _, count = db.execute(
        "DELETE FROM public.savings_goals WHERE id = %s AND user_key = %s",
        (goal_id, user),
    )
    return count > 0

# ---- Savings goals in Supabase (public.savings_goals) ----------------

def list_postgres_goals(db, user):
    rows = db.query("SELECT * FROM public.savings_goals WHERE user_key = %s "
                    "ORDER BY completed_on IS NOT NULL, id", (user,))
    return [_plain_row(r) for r in rows]


def add_postgres_goal(db, user, name, target, deadline, today):
    row, _ = db.execute(
        "INSERT INTO public.savings_goals (user_key, name, target, deadline, created_on) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id", (user, name, target, deadline, today))
    return row["id"] if row else None


def add_to_postgres_goal(db, user, goal_id, amount, today):
    """Adds money to a goal. The first time it reaches its target it is marked
    complete and the goal points are awarded, all in one transaction.
    Returns None if the goal isn't the user's, else the goal with
    just_completed and awarded set."""
    with db.connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM public.savings_goals WHERE id = %s AND user_key = %s "
                        "FOR UPDATE", (goal_id, user))
            goal = cur.fetchone()
            if goal is None:
                return None
            saved = round(float(goal["saved"]) + amount, 2)
            just_completed = goal["completed_on"] is None and saved >= float(goal["target"])
            completed_on = today if just_completed else goal["completed_on"]
            cur.execute("UPDATE public.savings_goals SET saved = %s, completed_on = %s "
                        "WHERE id = %s AND user_key = %s", (saved, completed_on, goal_id, user))
            awarded = False
            if just_completed:
                awarded = points.award_postgres_cursor(cur, user, "goal", str(goal_id), today)
    goal.update(saved=saved, completed_on=completed_on)
    _plain_row(goal)
    goal.update(just_completed=just_completed, awarded=awarded)
    return goal


def delete_postgres_goal(db, user, goal_id):
    _, count = db.execute("DELETE FROM public.savings_goals WHERE id = %s AND user_key = %s",
                          (goal_id, user))
    return count > 0


# ======================================================================
# Users & Friends (Supabase PostgreSQL)
# ======================================================================

# ---- Friends in Supabase (public.friendships, keyed by profile id) ----

def find_postgres_profile(db, name):
    """{"id", "username"} for a username typed in any case, or None."""
    row = db.one("SELECT id, username FROM public.profiles WHERE lower(username) = lower(%s)",
                 (name,))
    if row:
        row["id"] = str(row["id"])
    return row



def send_postgres_friend_request(db, user, other):
    """Returns 'sent', 'accepted' (they had already asked you), 'exists' or 'self'.
    One transaction, so two people asking each other at once can't both win."""
    if str(user) == str(other):
        return "self"
    with db.connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        ("friends:" + ":".join(sorted([str(user), str(other)])),))
            cur.execute("SELECT requester, status FROM public.friendships "
                        "WHERE (requester = %s AND addressee = %s) OR (requester = %s AND addressee = %s)",
                        (user, other, other, user))
            row = cur.fetchone()
            if row:
                if row["status"] == "pending" and str(row["requester"]) == str(other):
                    cur.execute("UPDATE public.friendships SET status = 'accepted' "
                                "WHERE requester = %s AND addressee = %s", (other, user))
                    return "accepted"
                return "exists"
            cur.execute("INSERT INTO public.friendships (requester, addressee, status) "
                        "VALUES (%s, %s, 'pending')", (user, other))
            return "sent"



def accept_postgres_friend_request(db, user, requester):
    _, count = db.execute("UPDATE public.friendships SET status = 'accepted' "
                          "WHERE requester = %s AND addressee = %s AND status = 'pending'",
                          (requester, user))
    return count > 0


def remove_postgres_friendship(db, user, other):
    """Declines a request, cancels one you sent, or removes a friend."""
    _, count = db.execute("DELETE FROM public.friendships WHERE (requester = %s AND addressee = %s) "
                          "OR (requester = %s AND addressee = %s)", (user, other, other, user))
    return count > 0


def postgres_friends_of(db, user):
    """Profile ids of the user's accepted friends."""
    rows = db.query("SELECT CASE WHEN requester = %s THEN addressee ELSE requester END AS id "
                    "FROM public.friendships WHERE status = 'accepted' "
                    "AND (requester = %s OR addressee = %s)", (user, user, user))
    return [str(r["id"]) for r in rows]



def postgres_incoming_requests(db, user):
    """Usernames of people waiting for the user to accept, oldest first."""
    return [r["username"] for r in db.query(
        "SELECT p.username FROM public.friendships f JOIN public.profiles p ON p.id = f.requester "
        "WHERE f.addressee = %s AND f.status = 'pending' ORDER BY f.created_at", (user,))]



def postgres_outgoing_requests(db, user):
    """Usernames the user has asked and who haven't answered yet."""
    return [r["username"] for r in db.query(
        "SELECT p.username FROM public.friendships f JOIN public.profiles p ON p.id = f.addressee "
        "WHERE f.requester = %s AND f.status = 'pending' ORDER BY f.created_at", (user,))]


def find_postgres_user_by_username(db, username):
    """Retrieve the account associated with a username."""

    return db.one(
        """
        SELECT
            p.id,
            p.username,
            u.email
        FROM public.profiles AS p
        INNER JOIN auth.users AS u
            ON p.id = u.id
        WHERE LOWER(p.username) = LOWER(%s)
        """,
        (username,)
    )
