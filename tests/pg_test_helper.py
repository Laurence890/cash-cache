"""Test helpers for running Flask/Postgres tests locally without external SDKs or live DB."""
import datetime
import re
import sqlite3
import sys
import types
from contextlib import contextmanager
from unittest.mock import MagicMock


def install_missing_optional_deps():
    """Stub optional external SDKs only when they aren't installed in the local venv."""
    if "dotenv" not in sys.modules:
        try:
            import dotenv  # noqa: F401
        except ImportError:
            mod = types.ModuleType("dotenv")
            mod.load_dotenv = lambda *a, **kw: False
            sys.modules["dotenv"] = mod

    needs_supabase = "supabase" not in sys.modules
    if not needs_supabase:
        if not hasattr(sys.modules["supabase"], "create_client"):
            needs_supabase = True
    else:
        try:
            import supabase  # noqa: F401
            if not hasattr(supabase, "create_client"):
                needs_supabase = True
        except ImportError:
            needs_supabase = True

    if needs_supabase:
        supa = types.ModuleType("supabase")
        supa.create_client = MagicMock()
        supa_client = types.ModuleType("supabase.client")
        supa_client.ClientOptions = MagicMock()
        sys.modules["supabase"] = supa
        sys.modules["supabase.client"] = supa_client

    if "supabase_auth" not in sys.modules:
        try:
            import supabase_auth.errors  # noqa: F401
        except ImportError:
            sa = types.ModuleType("supabase_auth")
            sa_err = types.ModuleType("supabase_auth.errors")

            class AuthApiError(Exception):
                def __init__(self, message="", status=400, code=""):
                    super().__init__(message)
                    self.message = message
                    self.status = status
                    self.code = code

            sa_err.AuthApiError = AuthApiError
            sys.modules["supabase_auth"] = sa
            sys.modules["supabase_auth.errors"] = sa_err

    if "psycopg" not in sys.modules:
        try:
            import psycopg  # noqa: F401
        except ImportError:
            psy = types.ModuleType("psycopg")
            psy.connect = MagicMock()
            psy_errors = types.ModuleType("psycopg.errors")
            psy_errors.UniqueViolation = sqlite3.IntegrityError
            psy.errors = psy_errors
            psy_rows = types.ModuleType("psycopg.rows")
            psy_rows.dict_row = object()
            sys.modules["psycopg"] = psy
            sys.modules["psycopg.errors"] = psy_errors
            sys.modules["psycopg.rows"] = psy_rows

    if "httpx" not in sys.modules:
        try:
            import httpx  # noqa: F401
        except ImportError:
            hx = types.ModuleType("httpx")
            hx.HTTPError = Exception
            hx.Client = MagicMock()
            sys.modules["httpx"] = hx

    if "cryptography" not in sys.modules:
        try:
            import cryptography.fernet  # noqa: F401
        except ImportError:
            crypto = types.ModuleType("cryptography")
            fernet_mod = types.ModuleType("cryptography.fernet")
            fernet_mod.Fernet = MagicMock()
            fernet_mod.InvalidToken = Exception
            sys.modules["cryptography"] = crypto
            sys.modules["cryptography.fernet"] = fernet_mod


FAKE_PG_SCHEMA = """
CREATE TABLE public.plaid_items (
    item_id           TEXT PRIMARY KEY,
    user_key          TEXT NOT NULL,
    access_token_enc  TEXT NOT NULL,
    institution_id    TEXT,
    institution_name  TEXT,
    cursor            TEXT,
    updated_at        TEXT NOT NULL
);

CREATE TABLE public.plaid_accounts (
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

CREATE TABLE public.plaid_transactions (
    transaction_id          TEXT PRIMARY KEY,
    account_id              TEXT NOT NULL,
    user_key                TEXT NOT NULL,
    amount                  REAL NOT NULL,
    date                    TEXT NOT NULL,
    name                    TEXT NOT NULL DEFAULT '',
    merchant_name           TEXT,
    category                TEXT,
    budget_category         TEXT,
    pending                 INTEGER NOT NULL DEFAULT 0,
    pending_transaction_id  TEXT
);

CREATE TABLE public.budgets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key      TEXT NOT NULL,
    category      TEXT NOT NULL,
    amount_limit  REAL NOT NULL,
    spent         REAL NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX public.budgets_user_category ON budgets (user_key, lower(category));

CREATE TABLE public.savings_goals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key      TEXT NOT NULL,
    name          TEXT NOT NULL,
    target        REAL NOT NULL,
    saved         REAL NOT NULL DEFAULT 0,
    deadline      TEXT,
    completed_on  TEXT,
    created_on    TEXT NOT NULL
);

CREATE TABLE public.point_awards (
    user_key    TEXT NOT NULL,
    rule        TEXT NOT NULL,
    period      TEXT NOT NULL,
    points      INTEGER NOT NULL,
    awarded_on  TEXT NOT NULL,
    PRIMARY KEY (user_key, rule, period)
);

CREATE TABLE public.sync_days (
    user_key  TEXT NOT NULL,
    day       TEXT NOT NULL,
    PRIMARY KEY (user_key, day)
);

CREATE TABLE public.subscriptions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key         TEXT NOT NULL,
    name             TEXT NOT NULL,
    cost             REAL NOT NULL,
    due_date         TEXT NOT NULL,
    color            TEXT NOT NULL DEFAULT 'new-subscription-card',
    category         TEXT NOT NULL DEFAULT 'subscription',
    source_key       TEXT,
    is_auto          INTEGER NOT NULL DEFAULT 0,
    due_date_locked  INTEGER NOT NULL DEFAULT 0,
    frequency        TEXT NOT NULL DEFAULT 'monthly'
);

CREATE TABLE public.dismissed_recurring_bills (
    user_key    TEXT NOT NULL,
    source_key  TEXT NOT NULL,
    PRIMARY KEY (user_key, source_key)
);

CREATE TABLE public.bill_payments (
    subscription_id  INTEGER NOT NULL,
    user_key         TEXT NOT NULL,
    due_date         TEXT NOT NULL,
    paid_on          TEXT NOT NULL,
    on_time          INTEGER NOT NULL,
    is_auto          INTEGER NOT NULL DEFAULT 0,
    unmarked         INTEGER NOT NULL DEFAULT 0,
    transaction_id   TEXT,
    PRIMARY KEY (subscription_id, due_date)
);

CREATE TABLE public.profiles (
    id        TEXT PRIMARY KEY,
    username  TEXT NOT NULL
);

CREATE TABLE public.friendships (
    requester   TEXT NOT NULL,
    addressee   TEXT NOT NULL,
    status      TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (requester, addressee)
);
"""


def _adapt_sql(sql):
    returning_id = bool(re.search(r"\bRETURNING\s+id\b", sql, re.IGNORECASE))
    adapted = re.sub(r"\bRETURNING\s+id\b", "", sql, flags=re.IGNORECASE)
    adapted = re.sub(r"\bFOR\s+UPDATE\b", "", adapted, flags=re.IGNORECASE)
    adapted = re.sub(
        r"LOWER\(COALESCE\(([^,]+),\s*''\)\)",
        r"LOWER(IFNULL(\1, ''))",
        adapted,
        flags=re.IGNORECASE,
    )
    adapted = re.sub(
        r"TO_CHAR\(\s*([a-zA-Z0-9_.]+)\s*,\s*'YYYY-MM'\s*\)",
        r"substr(\1, 1, 7)",
        adapted,
        flags=re.IGNORECASE,
    )
    adapted = adapted.replace("%s", "?")
    return adapted, returning_id


def _adapt_params(params):
    out = []
    for p in params:
        if isinstance(p, (datetime.date, datetime.datetime)):
            out.append(p.isoformat())
        elif isinstance(p, bool):
            out.append(int(p))
        else:
            out.append(p)
    return tuple(out)


class _FakePgCursor:
    def __init__(self, conn):
        self._conn = conn
        self._cur = conn.cursor()
        self._returning_id = False
        self._lastrowid = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._cur.close()

    def execute(self, sql, params=()):
        if "pg_advisory_xact_lock" in sql:
            self._returning_id = False
            return
        adapted, self._returning_id = _adapt_sql(sql)
        self._cur.execute(adapted, _adapt_params(params))
        self._lastrowid = self._cur.lastrowid

    def executemany(self, sql, rows):
        adapted, _ = _adapt_sql(sql)
        self._cur.executemany(adapted, [_adapt_params(r) for r in rows])

    def fetchone(self):
        if self._returning_id:
            return {"id": self._lastrowid}
        row = self._cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(r) for r in self._cur.fetchall()]

    @property
    def description(self):
        return (1,) if self._returning_id else self._cur.description

    @property
    def rowcount(self):
        return self._cur.rowcount


class _FakePgConnection:
    def __init__(self, sqlite_conn):
        self._conn = sqlite_conn

    def cursor(self):
        return _FakePgCursor(self._conn)


class FakePostgresDatabase:
    """In-memory SQLite-backed drop-in for storage.PostgresDatabase in unit tests."""

    def __init__(self):
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function(
            "now",
            0,
            lambda: datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        )
        self._conn.execute("ATTACH DATABASE ':memory:' AS public")
        self._conn.executescript(FAKE_PG_SCHEMA)
        self._schema_ready = True

    def ensure_schema(self):
        self._schema_ready = True

    def close(self):
        self._conn.close()

    @contextmanager
    def connect(self):
        with self._conn:
            yield _FakePgConnection(self._conn)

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
