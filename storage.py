"""Local database for Ca$h Cache (SQLite; replaces Supabase).

One file (CASHCACHE_DB, default instance/cashcache.db) holds every user's data,
so it survives restarts and crashes (SRS 12.4.2) and each row is tied to one
user (TC-08.0.2). Bank access tokens are stored Fernet-encrypted by
plaid_service; nothing in here is ever sent to the browser as-is.

Every function takes the Database first, so tests can hand in a temporary one.
"""
import calendar
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
import psycopg
from psycopg.rows import dict_row
import points

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    username       TEXT NOT NULL,
    email          TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS users_username_ci ON users (lower(username));

-- Plaid (bank linking). access_token_enc is Fernet-encrypted with PLAID_TOKEN_KEY.
CREATE TABLE IF NOT EXISTS plaid_items (
    item_id           TEXT PRIMARY KEY,
    user_key          TEXT NOT NULL,
    access_token_enc  TEXT NOT NULL,
    institution_id    TEXT,
    institution_name  TEXT,
    cursor            TEXT,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS plaid_items_user ON plaid_items (user_key);

CREATE TABLE IF NOT EXISTS plaid_accounts (
    account_id         TEXT PRIMARY KEY,
    item_id            TEXT NOT NULL,
    user_key           TEXT NOT NULL,
    institution_name   TEXT,
    name               TEXT NOT NULL DEFAULT '',
    mask               TEXT,
    type               TEXT,
    subtype            TEXT,
    balance_current    REAL,
    balance_available  REAL,
    iso_currency_code  TEXT,
    last_updated       TEXT
);
CREATE INDEX IF NOT EXISTS plaid_accounts_user ON plaid_accounts (user_key);

CREATE TABLE IF NOT EXISTS plaid_transactions (
    transaction_id          TEXT PRIMARY KEY,
    account_id              TEXT NOT NULL,
    user_key                TEXT NOT NULL,
    amount                  REAL NOT NULL,      -- Plaid sign: positive = money out
    date                    TEXT NOT NULL,
    name                    TEXT NOT NULL DEFAULT '',
    merchant_name           TEXT,
    category                TEXT,
    pending                 INTEGER NOT NULL DEFAULT 0,
    pending_transaction_id  TEXT
);
CREATE INDEX IF NOT EXISTS plaid_tx_user_date ON plaid_transactions (user_key, date DESC);

-- Subscriptions, bills and budgets (one set per user).
CREATE TABLE IF NOT EXISTS subscriptions (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key  TEXT NOT NULL,
    name      TEXT NOT NULL,
    cost      REAL NOT NULL,
    due_date  TEXT NOT NULL,                    -- next renewal, YYYY-MM-DD
    color     TEXT NOT NULL DEFAULT 'new-subscription-card',
    category  TEXT NOT NULL DEFAULT 'subscription'  -- see BILL_CATEGORIES
);
CREATE INDEX IF NOT EXISTS subscriptions_user ON subscriptions (user_key);

CREATE TABLE IF NOT EXISTS bill_payments (
    subscription_id  INTEGER NOT NULL,
    user_key         TEXT NOT NULL,
    due_date         TEXT NOT NULL,
    paid_on          TEXT NOT NULL,
    on_time          INTEGER NOT NULL,
    PRIMARY KEY (subscription_id, due_date)
);

CREATE TABLE IF NOT EXISTS budgets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key      TEXT NOT NULL,
    category      TEXT NOT NULL,
    amount_limit  REAL NOT NULL,
    spent         REAL NOT NULL DEFAULT 0       -- used only when no bank is linked
);
CREATE UNIQUE INDEX IF NOT EXISTS budgets_user_category ON budgets (user_key, lower(category));

CREATE TABLE IF NOT EXISTS savings_goals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key      TEXT NOT NULL,
    name          TEXT NOT NULL,
    target        REAL NOT NULL,
    saved         REAL NOT NULL DEFAULT 0,
    deadline      TEXT,                          -- the goal's time frame (FR-8)
    completed_on  TEXT,
    created_on    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS goals_user ON savings_goals (user_key);

-- Social: friend requests and the points that drive the leaderboard.
CREATE TABLE IF NOT EXISTS friendships (
    requester   TEXT NOT NULL,
    addressee   TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('pending', 'accepted')),
    created_at  TEXT NOT NULL,
    PRIMARY KEY (requester, addressee)
);

CREATE TABLE IF NOT EXISTS point_awards (
    user_key    TEXT NOT NULL,
    rule        TEXT NOT NULL,
    period      TEXT NOT NULL,                   -- makes each award happen once
    points      INTEGER NOT NULL,
    awarded_on  TEXT NOT NULL,
    PRIMARY KEY (user_key, rule, period)
);

CREATE TABLE IF NOT EXISTS sync_days (
    user_key  TEXT NOT NULL,
    day       TEXT NOT NULL,
    PRIMARY KEY (user_key, day)
);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """Thin SQLite wrapper. A new connection per operation keeps it thread-safe
    under Flask's threaded dev server."""

    def __init__(self, path):
        self.path = path
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            # Databases made before bills had categories: add the column. Those
            # rows were all subscriptions, so the default fits them.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(subscriptions)")}
            if "category" not in columns:
                conn.execute("ALTER TABLE subscriptions ADD COLUMN category TEXT NOT NULL "
                             "DEFAULT 'subscription'")

    @classmethod
    def from_env(cls, environ=None):
        environ = os.environ if environ is None else environ
        return cls(environ.get("CASHCACHE_DB") or os.path.join("instance", "cashcache.db"))

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:  # commits, or rolls back on an exception
                yield conn
        finally:
            conn.close()

    def query(self, sql, params=()):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql, params=()):
        with self.connect() as conn:
            cur = conn.execute(sql, params)
            return cur.lastrowid, cur.rowcount

    def executemany(self, sql, rows):
        with self.connect() as conn:
            conn.executemany(sql, rows)

class PostgresDatabase:
    def __init__(self, database_url):
        if not database_url:
            raise ValueError("DATABASE_URL is missing.")

        self.database_url = database_url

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
# Users (replaces Supabase auth)
# ======================================================================

class DuplicateUser(Exception):
    def __init__(self, field):
        super().__init__(field)
        self.field = field  # "username" or "email"


def create_user(db, username, email, password_hash):
    if username_taken(db, username):
        raise DuplicateUser("username")
    if db.one("SELECT 1 AS x FROM users WHERE email = ?", (email.lower(),)):
        raise DuplicateUser("email")
    try:
        db.execute("INSERT INTO users (username, email, password_hash, created_at) "
                   "VALUES (?, ?, ?, ?)", (username, email.lower(), password_hash, now_iso()))
    except sqlite3.IntegrityError as exc:  # lost a race with another sign-up
        raise DuplicateUser("email" if "email" in str(exc) else "username") from exc


def username_taken(db, username):
    return bool(db.one("SELECT 1 AS x FROM users WHERE lower(username) = lower(?)", (username,)))


def find_user_for_login(db, identifier):
    """Email logins are case-insensitive; usernames are exact (TC-04.2.1)."""
    if "@" in identifier:
        return db.one("SELECT * FROM users WHERE email = ?", (identifier.lower(),))
    return db.one("SELECT * FROM users WHERE username = ?", (identifier,))


def find_username(db, name):
    """The stored spelling of a username typed in any case, or None."""
    row = db.one("SELECT username FROM users WHERE lower(username) = lower(?)", (name,))
    return row["username"] if row else None


def count_users(db):
    return db.one("SELECT count(*) AS n FROM users")["n"]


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


def list_subscriptions(db, user):
    rows = db.query("SELECT * FROM subscriptions WHERE user_key = ? ORDER BY id", (user,))
    for row in rows:
        row["billing_date"] = renewal_label(row["due_date"])
        if row.get("category") not in BILL_CATEGORIES:
            row["category"] = DEFAULT_BILL_CATEGORY
        row["category_label"], row["category_icon"] = BILL_CATEGORIES[row["category"]]
    return rows


def add_subscription(db, user, name, cost, due_date, color="new-subscription-card",
                     category="subscription"):
    if category not in BILL_CATEGORIES:
        raise ValueError(f"unknown bill category {category!r}")
    db.execute("INSERT INTO subscriptions (user_key, name, cost, due_date, color, category) "
               "VALUES (?, ?, ?, ?, ?, ?)", (user, name, cost, due_date, color, category))


def get_subscription(db, user, sub_id):
    return db.one("SELECT * FROM subscriptions WHERE id = ? AND user_key = ?", (sub_id, user))


def remove_subscription_at(db, user, index):
    rows = list_subscriptions(db, user)
    if 0 <= index < len(rows):
        db.execute("DELETE FROM subscriptions WHERE id = ? AND user_key = ?", (rows[index]["id"], user))
        db.execute("DELETE FROM bill_payments WHERE subscription_id = ?", (rows[index]["id"],))
        return True
    return False


def record_bill_payment(db, user, sub, paid_on):
    """Marks the current bill paid and moves the subscription to its next due date.
    Returns True if it was paid on or before the due date."""
    on_time = paid_on <= date.fromisoformat(sub["due_date"])
    db.execute("INSERT OR IGNORE INTO bill_payments (subscription_id, user_key, due_date, paid_on, on_time) "
               "VALUES (?, ?, ?, ?, ?)", (sub["id"], user, sub["due_date"], paid_on.isoformat(), int(on_time)))
    next_due = add_months(date.fromisoformat(sub["due_date"]))
    db.execute("UPDATE subscriptions SET due_date = ? WHERE id = ? AND user_key = ?",
               (next_due.isoformat(), sub["id"], user))
    return on_time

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
    category="subscription"
):
    if category not in BILL_CATEGORIES:
        raise ValueError(f"Unknown bill category: {category}")

    db.execute(
        """
        INSERT INTO public.subscriptions
        (user_key, name, cost, due_date, color, category)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (user, name, cost, due_date, color, category)
    )

def remove_postgres_subscription(db, user, subscription_id):
    result, rowcount = db.execute(
        """
        DELETE FROM public.subscriptions
        WHERE id = %s AND user_key = %s
        """,
        (subscription_id, user)
    )

    return rowcount > 0

def record_postgres_bill_payment(
    db, user, sub_id, expected_due, paid_on, window_days=30
):
    with db.connect() as conn:
        with conn.cursor() as cur:

            cur.execute(
                """
                SELECT id, name, due_date
                FROM public.subscriptions
                WHERE id = %s AND user_key = %s
                FOR UPDATE
                """,
                (sub_id, user)
            )

            sub = cur.fetchone()

            if sub is None:
                return "not_found"

            due = sub["due_date"]

            if due != expected_due:
                return "already_processed"

            if (due - paid_on).days > window_days:
                return "too_early"

            on_time = paid_on <= due

            # Record the bill payment.
            cur.execute(
                """
                INSERT INTO public.bill_payments
                    (subscription_id, user_key, due_date,
                     paid_on, on_time)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (subscription_id, due_date)
                DO NOTHING
                """,
                (sub_id, user, due, paid_on, on_time)
            )

            if cur.rowcount == 0:
                return "already_processed"

            # Advance the billing date.
            next_due = add_months(due)

            cur.execute(
                """
                UPDATE public.subscriptions
                SET due_date = %s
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

# ======================================================================
# Budgets
# ======================================================================

def list_budgets(db, user):
    rows = db.query("SELECT * FROM budgets WHERE user_key = ? ORDER BY id", (user,))
    for row in rows:
        row["limit"] = row["amount_limit"]
    return rows


def budget_exists(db, user, category):
    return bool(db.one("SELECT 1 AS x FROM budgets WHERE user_key = ? AND lower(category) = lower(?)",
                       (user, category)))


def add_budget(db, user, category, limit, spent=0.0):
    db.execute("INSERT INTO budgets (user_key, category, amount_limit, spent) VALUES (?, ?, ?, ?)",
               (user, category, limit, spent))


def remove_budget_at(db, user, index):
    rows = list_budgets(db, user)
    if 0 <= index < len(rows):
        db.execute("DELETE FROM budgets WHERE id = ? AND user_key = ?", (rows[index]["id"], user))
        return True
    return False


def set_budget_spent(db, user, budget_id, spent):
    db.execute("UPDATE budgets SET spent = ? WHERE id = ? AND user_key = ?", (spent, budget_id, user))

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
    """Removes the budget at this position in list_postgres_budgets."""
    rows = list_postgres_budgets(db, user)
    if 0 <= index < len(rows):
        db.execute("DELETE FROM public.budgets WHERE id = %s AND user_key = %s",
                   (rows[index]["id"], user))
        return True
    return False


# ======================================================================
# Savings goals
# ======================================================================

def list_goals(db, user):
    return db.query("SELECT * FROM savings_goals WHERE user_key = ? ORDER BY completed_on IS NOT NULL, id",
                    (user,))


def add_goal(db, user, name, target, deadline, today):
    lastrow, _ = db.execute(
        "INSERT INTO savings_goals (user_key, name, target, deadline, created_on) VALUES (?, ?, ?, ?, ?)",
        (user, name, target, deadline, today.isoformat()))
    return lastrow


def get_goal(db, user, goal_id):
    return db.one("SELECT * FROM savings_goals WHERE id = ? AND user_key = ?", (goal_id, user))


def add_to_goal(db, user, goal_id, amount, today):
    """Adds money to a goal. Returns the goal, with just_completed=True the first
    time it reaches its target."""
    goal = get_goal(db, user, goal_id)
    if not goal:
        return None
    saved = round(goal["saved"] + amount, 2)
    just_completed = goal["completed_on"] is None and saved >= goal["target"]
    completed_on = today.isoformat() if just_completed else goal["completed_on"]
    db.execute("UPDATE savings_goals SET saved = ?, completed_on = ? WHERE id = ? AND user_key = ?",
               (saved, completed_on, goal_id, user))
    goal.update(saved=saved, completed_on=completed_on, just_completed=just_completed)
    return goal


def delete_goal(db, user, goal_id):
    _, count = db.execute("DELETE FROM savings_goals WHERE id = ? AND user_key = ?", (goal_id, user))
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
# Friends
# ======================================================================

def friendship(db, a, b):
    """The row between a and b in either direction, or None."""
    return db.one("SELECT * FROM friendships WHERE (requester = ? AND addressee = ?) "
                  "OR (requester = ? AND addressee = ?)", (a, b, b, a))


def send_friend_request(db, user, other):
    """Returns 'sent', 'accepted' (they had already asked you), 'exists' or 'self'."""
    row = friendship(db, user, other)
    if row:
        if row["status"] == "pending" and row["requester"] == other:
            accept_friend_request(db, user, other)
            return "accepted"
        return "exists"
    db.execute("INSERT INTO friendships (requester, addressee, status, created_at) "
               "VALUES (?, ?, 'pending', ?)", (user, other, now_iso()))
    return "sent"


def accept_friend_request(db, user, requester):
    _, count = db.execute("UPDATE friendships SET status = 'accepted' "
                          "WHERE requester = ? AND addressee = ? AND status = 'pending'", (requester, user))
    return count > 0


def remove_friendship(db, user, other):
    """Declines a request, cancels one you sent, or removes a friend."""
    _, count = db.execute("DELETE FROM friendships WHERE (requester = ? AND addressee = ?) "
                          "OR (requester = ? AND addressee = ?)", (user, other, other, user))
    return count > 0


def friends_of(db, user):
    rows = db.query("SELECT CASE WHEN requester = ? THEN addressee ELSE requester END AS username "
                    "FROM friendships WHERE status = 'accepted' AND (requester = ? OR addressee = ?) "
                    "ORDER BY username", (user, user, user))
    return [r["username"] for r in rows]


def incoming_requests(db, user):
    return [r["requester"] for r in db.query(
        "SELECT requester FROM friendships WHERE addressee = ? AND status = 'pending' ORDER BY created_at",
        (user,))]


def outgoing_requests(db, user):
    return [r["addressee"] for r in db.query(
        "SELECT addressee FROM friendships WHERE requester = ? AND status = 'pending' ORDER BY created_at",
        (user,))]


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
