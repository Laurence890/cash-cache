from flask import Flask, render_template, request, redirect, url_for, session, jsonify, flash
import calendar
import importlib.util
import math
import os
import re
import secrets
import threading
import time
import unicodedata
from collections import defaultdict, deque
from datetime import date, timedelta
from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash
from supabase import create_client
from supabase.client import ClientOptions
from supabase_auth.errors import AuthApiError

import charts
import plaid_service as plaid
import points
import storage

# ---------------------------------------------------------------------------
# Supabase Authentication
# ---------------------------------------------------------------------------

load_dotenv()

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]


def get_supabase_client():
    return create_client(
        SUPABASE_URL,
        SUPABASE_KEY,
        options=ClientOptions(
            persist_session=False,
            auto_refresh_token=False
        )
    )

app = Flask(__name__)

# Session cookies are signed with FLASK_SECRET_KEY. Without one, a random key is
# used, so nobody can forge a session, but everyone is logged out on restart.
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",  # browsers don't send it on cross-site POSTs (CSRF)
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",  # set to 1 behind HTTPS
)
if not os.environ.get("FLASK_SECRET_KEY"):
    app.logger.warning("FLASK_SECRET_KEY is not set; sessions will end when the server restarts.")

# ---------------------------------------------------------------------------
# Database (Supabase PostgreSQL, see storage.py) and Plaid. Plaid pieces are
# None until their env vars are set, and the app runs without them (TC-09.0.4).
# ---------------------------------------------------------------------------
postgres_db = storage.PostgresDatabase.from_env()  # DATABASE_URL
db = postgres_db                                   # alias for Postgres callers
plaid_client = plaid.PlaidClient.from_env()        # PLAID_CLIENT_ID, PLAID_SECRET, PLAID_ENV
plaid_cipher = plaid.TokenCipher.from_env()        # PLAID_TOKEN_KEY
plaid_store = plaid.PlaidStore(postgres_db)

def plaid_ready():
    return bool(plaid_client and plaid_cipher and plaid_store)


def current_user_key():
    """Return the authenticated user's Supabase UUID."""

    return session.get("user_id")


def today():
    """Today's date (one place, so tests can pin it)."""
    return date.today()


@app.context_processor
def asset_helpers():
    """asset('style.css') -> /static/style.css?v=<last change>, so browsers
    fetch a stylesheet again as soon as it changes instead of using an old copy."""
    def asset(filename):
        try:
            version = int(os.path.getmtime(os.path.join(app.static_folder, filename)))
        except OSError:
            version = 0
        return url_for("static", filename=filename, v=version)
    return {"asset": asset}


@app.template_filter("category_label")
def category_label(value):
    """'FOOD_AND_DRINK' -> 'Food and Drink'."""
    if not value:
        return "Uncategorized"
    small = {"and", "or", "of", "the"}
    words = str(value).replace("_", " ").lower().split()
    return " ".join(w if w in small and i else w.capitalize() for i, w in enumerate(words))


@app.template_filter("nice_date")
def nice_date(value):
    """'2026-12-04' -> 'Dec 4, 2026' (left as-is if it isn't a date)."""
    try:
        d = value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
    except ValueError:
        return value
    return f"{d.strftime('%b')} {d.day}, {d.year}"


# ---------------------------------------------------------------------------
# Account rules (TC-04.0.x)
# ---------------------------------------------------------------------------
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_BYTES = 72  # keeps the old bcrypt-compatible limit (TC-04.0.2)

# Checked against when a login names an unknown user, so a wrong username takes
# as long as a wrong password and doesn't reveal which accounts exist.
DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


def get_dev_account():
    """Optional local test account (TC-04.2.2: no plaintext password in code).

    Enabled only when these environment variables are set (e.g. in .env):
      DEV_LOGIN_USERNAME, DEV_LOGIN_EMAIL, DEV_LOGIN_PASSWORD_HASH
    The hash comes from werkzeug.security.generate_password_hash().
    """
    password_hash = os.environ.get("DEV_LOGIN_PASSWORD_HASH")
    if not password_hash:
        return None
    return {
        "username": os.environ.get("DEV_LOGIN_USERNAME", ""),
        "email": os.environ.get("DEV_LOGIN_EMAIL", "").lower(),
        "password_hash": password_hash,
    }



# ---------------------------------------------------------------------------
# Rate limiting (TC-04.1.2, TC-04.1.3)
# ---------------------------------------------------------------------------
class RateLimiter:
    """Allows `limit` hits per key within a sliding window of `window` seconds."""

    def __init__(self, limit, window):
        self.limit = limit
        self.window = window
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def _recent(self, key, now):
        hits = self._hits[key]
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        return hits

    def is_limited(self, key):
        with self._lock:
            return len(self._recent(key, time.monotonic())) >= self.limit

    def hit(self, key):
        with self._lock:
            now = time.monotonic()
            self._recent(key, now).append(now)

    def try_hit(self, key):
        """Record an attempt and return True, or return False if over the limit.
        Checking and recording in one locked step stops parallel requests from
        all slipping through before any of them is counted."""
        with self._lock:
            now = time.monotonic()
            hits = self._recent(key, now)
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True

    def retry_after(self, key):
        """Seconds until the next attempt is allowed."""
        with self._lock:
            hits = self._recent(key, time.monotonic())
            if len(hits) < self.limit:
                return 0
            return max(1, int(self.window - (time.monotonic() - hits[0])))

    def reset(self, key=None):
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


login_limiter = RateLimiter(limit=5, window=15 * 60)      # 5 failed logins / 15 min
register_limiter = RateLimiter(limit=10, window=60 * 60)  # 10 sign-up attempts / hour


def client_ip():
    return request.remote_addr or "unknown"


def wait_message(seconds):
    minutes = max(1, round(seconds / 60))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"

# Pages anyone can open. Everything else needs a login (TC-04.2.6, SRS 12.3.3).
PUBLIC_ENDPOINTS = {"login", "register", "logout", "static"}


@app.before_request
def require_login():
    if request.endpoint is None or request.endpoint in PUBLIC_ENDPOINTS:
        return None

    if not session.get("logged_in") or not session.get("user_id"):
        session.clear()
        return redirect(url_for("login"))

    expires_at = session.get("expires_at")

    if not expires_at or time.time() >= expires_at:
        session.clear()
        return redirect(url_for("login"))

    if hasattr(db, "ensure_schema"):
        db.ensure_schema()


# ---------------------------------------------------------------------------
# CSRF protection (TC-08.1.2). Every POST must carry the session's token, as a
# hidden csrf_token form field or an X-CSRF-Token header (the Plaid fetch calls).
# A page on another site can't read the token, so it can't forge a request.
# ---------------------------------------------------------------------------
CSRF_SESSION_KEY = "_csrf_token"
CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def csrf_token():
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def check_csrf():
    if request.method in CSRF_SAFE_METHODS:
        return None
    expected = session.get(CSRF_SESSION_KEY)
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    if expected and secrets.compare_digest(sent, expected):
        return None
    app.logger.warning("Rejected %s %s: missing or wrong CSRF token", request.method, request.path)
    if request.is_json or request.path.startswith("/plaid/"):
        return jsonify(error="This page expired. Reload it and try again."), 400
    return render_template("csrf_error.html"), 400



def authenticate(username_or_email, password):
    """Authenticate using a username or email through Supabase Auth."""

    if not username_or_email or not password:
        return None

    identifier = username_or_email.strip()

    try:
        profile = None

        # If the user entered an email
        if "@" in identifier:
            email = identifier.lower()

            if not EMAIL_PATTERN.match(email):
                return None

        # If the user entered a username
        else:
            profile = storage.find_postgres_user_by_username(
                postgres_db,
                identifier
            )

            if profile is None:
                return None

            email = profile["email"]

        # Authenticate through Supabase Auth
        client = get_supabase_client()

        response = client.auth.sign_in_with_password({
            "email": email,
            "password": password
        })

        if response.user is None or response.session is None:
            return None

        user = response.user

        # Verify that the authenticated UUID matches the profile
        if profile is not None:
            if str(profile["id"]) != str(user.id):
                return None

        # Retrieve the username from the profiles table
        verified_profile = postgres_db.one(
            """
            SELECT username
            FROM public.profiles
            WHERE id = %s
            """,
            (str(user.id),)
        )

        metadata = user.user_metadata or {}

        username = (
            verified_profile["username"]
            if verified_profile
            else metadata.get("username") or user.email
        )

        return {
            "username": username,
            "user_id": str(user.id),
            "email": user.email,
            "expires_at": response.session.expires_at
        }

    except Exception as exc:
        app.logger.warning(
            "Authentication failed: %s",
            type(exc).__name__
        )

        return None



@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""

    if request.method == "POST":
        ip = client_ip()

        if not login_limiter.try_hit(ip):
            error = (
                "Too many failed login attempts. Please try again in "
                f"{wait_message(login_limiter.retry_after(ip))}."
            )

            return render_template(
                "login.html",
                error=error
            ), 429

        username_or_email = request.form.get(
            "username_or_email", ""
        ).strip()

        password = request.form.get("password", "")

        user = authenticate(username_or_email, password)

        if user:
            login_limiter.reset(ip)

            session.clear()

            session["logged_in"] = True
            session["username"] = user["username"]
            session["user_id"] = user["user_id"]
            session["email"] = user["email"]
            session["expires_at"] = user["expires_at"]

            return redirect(url_for("home"))

        error = "Invalid username/email or password."

    return render_template("login.html", error=error)

# ---------------------------------------------------------------------------
# Shared page data
# ---------------------------------------------------------------------------

def budget_rows(user, transactions):
    """The user's budgets with 'spent' filled in. With a linked bank, spent is
    this month's expenses in the matching category (FR-8, TC-09.7.7)."""
    rows = storage.list_postgres_budgets(postgres_db, user)
    from_bank = bool(transactions)
    month = today().strftime("%Y-%m")
    for row in rows:
        if from_bank:
            row["spent"] = plaid.spending_in_month(transactions, month, row["category"])
        row["percentage"] = min(row["spent"] / row["limit"] * 100, 100) if row["limit"] else 0
    return rows, from_bank


def budget_totals(rows):
    total_limit = sum(r["limit"] for r in rows)
    total_spent = sum(r["spent"] for r in rows)
    return total_limit, total_spent, total_limit - total_spent


ACCOUNT_GROUPS = (
    ("depository", "Cash", 1),
    ("investment", "Investments", 1),
    ("credit", "Credit Cards", -1),
    ("loan", "Loans", -1),
)


def account_summary(accounts):
    """Balances grouped like a bank's account overview. Credit cards and loans
    count against the total; anything else counts toward it."""
    groups = []
    seen = set()
    for kind, label, sign in ACCOUNT_GROUPS:
        rows = [a for a in accounts if (a.get("type") or "") == kind]
        seen.update(id(a) for a in rows)
        if rows:
            groups.append({"label": label, "sign": sign, "accounts": rows,
                           "total": sum(float(a["balance_current"] or 0) for a in rows)})
    other = [a for a in accounts if id(a) not in seen]
    if other:
        groups.append({"label": "Other", "sign": 1, "accounts": other,
                       "total": sum(float(a["balance_current"] or 0) for a in other)})
    assets = sum(g["total"] for g in groups if g["sign"] > 0)
    debts = sum(g["total"] for g in groups if g["sign"] < 0)
    return {"groups": groups, "assets": assets, "debts": debts, "net": assets - debts}


def upcoming_bills(user, now, limit=4):
    """The next bills by due date, soonest (and overdue) first."""
    bills = []
    for sub in storage.list_postgres_subscriptions(postgres_db, user):
        due = date.fromisoformat(sub["due_date"])
        bills.append({"name": sub["name"], "cost": sub["cost"], "due": due,
                      "days": (due - now).days, "category": sub["category_label"],
                      "icon": sub["category_icon"]})
    bills.sort(key=lambda b: (b["due"], b["name"].lower()))
    return bills[:limit]


def friends_leaderboard(user):
    return points.leaderboard_postgres(postgres_db, user, storage.postgres_friends_of(postgres_db, user))


@app.route("/")
def home():
    user = current_user_key()
    months = []
    spending = []

    # Linked bank: sync on load, then chart real monthly spending (TC-09.7.1, TC-09.7.2).
    bank = load_bank_data(sync=True)
    comparison = None
    if bank["transactions"]:
        months, spending = plaid.monthly_spending(bank["transactions"])
        comparison = plaid.compare_months(bank["transactions"], today())  # FR-4

    budgets, from_bank = budget_rows(user, bank["transactions"])
    total_limit, total_spent, remaining = budget_totals(budgets)
    points.check_budget_postgres(postgres_db, user, budgets, bank["transactions"], today())

    # Drawn per request into the page: no shared image file (see charts.py).
    chart = charts.spending_chart(months, spending)

    board = friends_leaderboard(user)
    top = board[:5]
    me = next((row for row in board if row["is_you"]), None)
    if me is not None and me not in top:
        top.append(me)

    now = today()
    top_budgets = sorted(budgets, key=lambda b: b["percentage"], reverse=True)[:4]

    return render_template("dashboard.html", bank=bank, comparison=comparison,
                           chart=chart, total_limit=total_limit,
                           total_spent=total_spent, remaining=remaining,
                           budget_from_bank=from_bank, leaderboard=top,
                           summary=account_summary(bank["accounts"]),
                           budgets=top_budgets, budget_count=len(budgets),
                           bills=upcoming_bills(user, now), now=now)


# ---------------------------------------------------------------------------
# Subscriptions and bills
# ---------------------------------------------------------------------------
BILL_PAY_WINDOW_DAYS = 30


def parse_amount(text):
    """A positive, finite number, or None (TC-05.0.4, TC-06.0.2)."""
    try:
        value = float(str(text).strip())
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def parse_date(text):
    try:
        return date.fromisoformat(str(text).strip())
    except ValueError:
        return None


    except Exception as e:
        print(f"Error loading dashboard: {e}")
        flash("An error occurred loading your dashboard.", "error")
        return redirect(url_for('login'))

BILL_FREQUENCY_MULTIPLIER = {"weekly": 4, "biweekly": 2, "monthly": 1}


def sync_bills_budget_to_subscriptions(user, detected_by_key=None):
    """Ensure every expense source in the user's 'Bills' budget appears on Recurring Bills."""
    budgets = storage.list_postgres_budgets(postgres_db, user)
    bills_budget = next((b for b in budgets if b["category"].lower() == "bills"), None)
    if bills_budget is None:
        return 0

    detected_by_key = detected_by_key or {}
    transactions = plaid_store.get_transactions(user, limit=None)
    grouped = defaultdict(list)
    for t in transactions:
        if not plaid.is_budgetable_transaction(t):
            continue
        if not plaid.transaction_matches_budget(t, bills_budget["category"]):
            continue
        source_key = plaid._normalize_source(t.get("merchant_name") or t.get("name")) or t["transaction_id"]
        grouped[source_key].append(t)

    synced = 0
    for source_key, group in grouped.items():
        group.sort(key=lambda tx: (str(tx["date"])[:10], str(tx["transaction_id"])))
        latest = group[-1]
        det = detected_by_key.get(source_key)
        display_name = (det["name"] if det else str(latest.get("merchant_name") or latest.get("name") or source_key))[:100]
        frequency = det["frequency"] if det else "monthly"
        bill_cat = det["category"] if det else plaid._infer_bill_category(display_name, latest.get("category"))
        if storage.upsert_auto_recurring_bill(
            postgres_db,
            user,
            source_key=source_key,
            name=display_name,
            cost=round(float(latest["amount"]), 2),
            due_date=str(latest["date"])[:10],
            category=bill_cat,
            frequency=frequency,
        ):
            synced += 1
    return synced


def auto_mark_bills_paid_from_transactions(user, now):
    """Automatically mark bills paid when a matching transaction appears in their current cycle.
    Never overrides rows where the user manually clicked Unmark Paid (unmarked=TRUE).
    """
    subscriptions = storage.list_postgres_subscriptions(postgres_db, user)
    if not subscriptions:
        return 0
    transactions = plaid_store.get_transactions(user, limit=None)
    if not transactions:
        return 0
    payments = storage.list_postgres_bill_payments(postgres_db, user)

    known_cycle_keys = {(p["subscription_id"], p["due_date"]) for p in payments}
    active_paid_months = {
        (p["subscription_id"], p["due_date"][:7])
        for p in payments
        if not p["unmarked"]
    }

    marked = 0
    for sub in subscriptions:
        due_str = sub["due_date"]
        if (sub["id"], due_str) in known_cycle_keys:
            continue
        if (sub["id"], due_str[:7]) in active_paid_months:
            continue

        due_d = date.fromisoformat(due_str[:10])
        freq = sub.get("frequency") or "monthly"
        sub_key = (sub.get("source_key") or plaid._normalize_source(sub["name"])).lower()
        sub_ref = {"merchant_name": sub["name"], "name": sub["name"]}

        matching_tx = None
        for t in transactions:
            if t.get("pending") or float(t["amount"]) <= 0:
                continue
            try:
                tx_d = date.fromisoformat(str(t["date"])[:10])
            except ValueError:
                continue

            if freq == "weekly":
                in_window = abs((tx_d - due_d).days) <= 3
            elif freq == "biweekly":
                in_window = abs((tx_d - due_d).days) <= 6
            else:
                in_window = (tx_d.year, tx_d.month) == (due_d.year, due_d.month) or abs((tx_d - due_d).days) <= 10

            if not in_window:
                continue

            tx_key = plaid._normalize_source(t.get("merchant_name") or t.get("name"))
            if (sub_key and tx_key and sub_key == tx_key) or plaid.is_similar_source(sub_ref, t):
                if matching_tx is None or str(t["date"]) > str(matching_tx["date"]):
                    matching_tx = t

        if matching_tx is not None:
            if storage.auto_mark_postgres_bill_paid(
                postgres_db,
                user,
                sub["id"],
                due_str,
                str(matching_tx["date"])[:10],
                transaction_id=matching_tx["transaction_id"],
            ):
                marked += 1
    return marked


def sync_recurring_bills_and_budget(user, ensure_bills_budget=True):
    """Detect recurring bill-category expenses (Rent & Utilities, Loan Payments),
    record/update bills, create 'Bills' budget if needed, tag unassigned recurring
    transactions to 'Bills', sync any other 'Bills' budget expenses, and auto-mark
    matching bills as paid. Never overrides user-entered due dates, user-selected
    transaction budgets, or manually unmarked payments.
    """
    transactions = plaid_store.get_transactions(user, limit=None)
    detected = plaid.detect_recurring_expenses(transactions)
    detected_by_key = {item["source_key"]: item for item in detected}

    bills_budget_created = False
    tagged_count = 0
    if detected:
        for item in detected:
            storage.upsert_auto_recurring_bill(
                postgres_db,
                user,
                source_key=item["source_key"],
                name=item["name"],
                cost=item["cost"],
                due_date=item["due_date"],
                category=item["category"],
                frequency=item["frequency"],
            )

        budgets = storage.list_postgres_budgets(postgres_db, user)
        bills_budget = next((b for b in budgets if b["category"].lower() == "bills"), None)
        bills_name = None

        if bills_budget is None and ensure_bills_budget:
            monthly_total = round(
                sum(item["cost"] * BILL_FREQUENCY_MULTIPLIER.get(item["frequency"], 1) for item in detected),
                2,
            )
            storage.add_postgres_budget(postgres_db, user, "Bills", max(monthly_total, 1.0))
            bills_name = "Bills"
            bills_budget_created = True
        elif bills_budget is not None:
            bills_name = bills_budget["category"]

        if bills_name:
            tx_ids = [tx_id for item in detected for tx_id in item["transaction_ids"]]
            tagged_count = plaid_store.assign_untagged_transactions_budget(user, tx_ids, bills_name)

    sync_bills_budget_to_subscriptions(user, detected_by_key=detected_by_key)
    auto_mark_bills_paid_from_transactions(user, today())

    return {
        "detected_count": len(detected),
        "tagged_count": tagged_count,
        "bills_budget_created": bills_budget_created,
    }


@app.route("/subscriptions", methods=["GET", "POST"])
@app.route("/bills", methods=["GET", "POST"])
def subscriptions():
    """Recurring bills and subscriptions."""

    user = current_user_key()
    error, form = "", {}

    if request.method == "POST":
        form = {
            key: request.form.get(key, "").strip()
            for key in ("name", "cost", "billing_date", "category")
        }

        cost = parse_amount(form["cost"])
        due = parse_date(form["billing_date"])
        category = form["category"] or storage.DEFAULT_BILL_CATEGORY

        if (
            form["name"]
            and cost is not None
            and due is not None
            and category in storage.BILL_CATEGORIES
        ):
            storage.add_postgres_subscription(
                postgres_db,
                user,
                form["name"][:100],
                round(cost, 2),
                due.isoformat(),
                category=category,
                source_key=plaid._normalize_source(form["name"]),
                is_auto=False,
                due_date_locked=True,
            )

            return redirect(
                url_for(
                    "subscriptions",
                    type=request.args.get("type") or None
                )
            )

        if not form["name"]:
            error = "Enter a name for the bill."
        elif cost is None:
            error = "Enter a cost above $0, like 15.49."
        elif due is None:
            error = "Enter a valid due date."
        else:
            error = "Choose a bill type."

    sync_bills_budget_to_subscriptions(user)
    auto_mark_bills_paid_from_transactions(user, today())

    rows = storage.list_postgres_subscriptions(
        postgres_db, user
    )
    payments = storage.list_postgres_bill_payments(postgres_db, user)
    this_month = today().strftime("%Y-%m")
    for row in rows:
        sub_payments = [p for p in payments if p["subscription_id"] == row["id"] and not p["unmarked"]]
        active_pay = next((p for p in sub_payments if p["due_date"] == row["due_date"]), None)
        if active_pay is None:
            active_pay = next(
                (p for p in sub_payments if p["due_date"].startswith(this_month) or p["paid_on"].startswith(this_month)),
                None,
            )
        row["is_paid"] = active_pay is not None
        row["paid_on"] = active_pay["paid_on"] if active_pay else None
        row["paid_due_date"] = active_pay["due_date"] if active_pay else None
        row["paid_auto"] = active_pay["is_auto"] if active_pay else False

    total_cost = sum(
        item["cost"] * BILL_FREQUENCY_MULTIPLIER.get(item.get("frequency"), 1)
        for item in rows
    )

    groups = []

    for key, (label, icon) in storage.BILL_CATEGORIES.items():
        items = sorted(
            (r for r in rows if r["category"] == key),
            key=lambda r: r["due_date"]
        )

        if items:
            groups.append({
                "key": key,
                "label": label,
                "icon": icon,
                "bills": items,
                "total": sum(
                    r["cost"] * BILL_FREQUENCY_MULTIPLIER.get(r.get("frequency"), 1)
                    for r in items
                )
            })

    selected = request.args.get("type", "")

    if selected not in storage.BILL_CATEGORIES:
        selected = ""

    shown = [
        g for g in groups
        if not selected or g["key"] == selected
    ]

    return render_template(
        "subscriptions.html",
        subscriptions=rows,
        total_cost=total_cost,
        groups=groups,
        shown_groups=shown,
        selected=selected,
        categories=storage.BILL_CATEGORIES,
        error=error,
        form=form
    ), 400 if error else 200

@app.route("/subscriptions/remove/<int:subscription_id>", methods=["POST"])
def remove_subscription(subscription_id):
    user = current_user_key()

    removed = storage.remove_postgres_subscription(
        postgres_db,
        user,
        subscription_id
    )

    if removed:
        target_key = (removed.get("source_key") or plaid._normalize_source(removed.get("name"))).lower()
        target_ref = {"merchant_name": removed.get("name"), "name": removed.get("name")}
        clear_ids = []
        exclude_ids = []
        for t in plaid_store.get_transactions(user, limit=None):
            tx_key = plaid._normalize_source(t.get("merchant_name") or t.get("name"))
            in_source = (target_key and tx_key and target_key == tx_key) or plaid.is_similar_source(target_ref, t)
            if not in_source:
                continue
            cur_budget = (t.get("budget_category") or "").strip()
            is_bills_tagged = cur_budget.lower() == "bills"
            is_bills_auto = (not cur_budget) and plaid.category_matches("Bills", t.get("category"))
            if is_bills_tagged or is_bills_auto:
                if plaid.category_matches("Bills", t.get("category")):
                    exclude_ids.append(t["transaction_id"])
                else:
                    clear_ids.append(t["transaction_id"])
        if clear_ids:
            plaid_store.set_transactions_budget_category(user, clear_ids, None)
        if exclude_ids:
            plaid_store.set_transactions_budget_category(user, exclude_ids, plaid.EXCLUDED_BUDGET_VALUE)
        flash("Subscription successfully removed.")
    else:
        flash("Subscription not found.")

    return redirect(url_for("subscriptions"))


@app.route("/subscriptions/<int:sub_id>/unpaid", methods=["POST"])
def unmark_bill_paid(sub_id):
    """Manually unmark a bill as paid (e.g., if auto-detected or marked in error)."""
    user = current_user_key()
    expected_due = parse_date(request.form.get("due_date", ""))
    if expected_due is None:
        flash("Invalid billing date.")
        return redirect(url_for("subscriptions"))
    if not storage.unmark_postgres_bill_paid(postgres_db, user, sub_id, expected_due.isoformat()):
        flash("Payment record not found.")
    else:
        flash("Bill unmarked as paid.")
    return redirect(url_for("subscriptions"))


@app.route("/subscriptions/<int:sub_id>/due-date", methods=["POST"])
def update_bill_due_date(sub_id):
    """Let a user edit a bill's due date (locking it against auto-detection overrides)."""
    user = current_user_key()
    due = parse_date(request.form.get("due_date", ""))
    if due is None:
        flash("Enter a valid due date.")
        return redirect(url_for("subscriptions"))
    if not storage.update_postgres_subscription_due_date(postgres_db, user, sub_id, due.isoformat()):
        return "Bill not found.", 404
    flash("Due date updated.")
    return redirect(url_for("subscriptions"))


@app.route("/subscriptions/<int:sub_id>/paid", methods=["POST"])
def mark_bill_paid(sub_id):

    user = current_user_key()
    now = today()

    expected_due = parse_date(
        request.form.get("due_date", "")
    )

    if expected_due is None:
        flash("Invalid billing date.")
        return redirect(url_for("subscriptions"))

    result = storage.record_postgres_bill_payment(
        postgres_db,
        user,
        sub_id,
        expected_due,
        now,
        BILL_PAY_WINDOW_DAYS
    )

    if result == "not_found":
        return "Bill not found.", 404

    elif result == "too_early":
        flash(
            f"You can mark a bill paid up to "
            f"{BILL_PAY_WINDOW_DAYS} days before it's due."
        )

    elif result == "already_processed":
        flash("This bill has already been processed or updated.")

    elif result == "on_time_rewarded":
        flash("Bill successfully paid on time! You earned 50 points!")

    elif result == "on_time":
        flash("Bill successfully marked paid on time!")

    elif result == "late":
        flash("Bill marked paid after its due date.")

    return redirect(url_for("subscriptions"))


# ---------------------------------------------------------------------------
# Budgets and savings goals
# ---------------------------------------------------------------------------

@app.route("/budgeting", methods=["GET", "POST"])
def budgeting():
    user = current_user_key()
    if request.method == "POST":
        category = request.form.get("category", "").strip()
        limit = parse_amount(request.form.get("limit", ""))

        if not category or limit is None:
            flash("Please enter a category name and a limit above $0.")
        elif (storage.postgres_budget_exists(postgres_db, user, category)  # TC-06.0.3
              or not storage.add_postgres_budget(postgres_db, user, category[:60], round(limit, 2))):
            flash(f"You already have a budget called {category}.")

        return redirect(url_for("budgeting"))

    bank = load_bank_data(sync=False)
    rows, from_bank = budget_rows(user, bank["transactions"])
    total_limit, total_spent, remaining = budget_totals(rows)

    return render_template(
        "budgeting.html",
        budgets=rows,
        budget_from_bank=from_bank,
        total_limit=total_limit,
        total_spent=total_spent,
        remaining=remaining,
        goals=storage.list_postgres_goals(postgres_db, user),
        today=today().isoformat(),
    )


@app.route("/budgeting/edit/<int:budget_id>", methods=["POST"])
def edit_budget(budget_id):
    """Update a budget's name and spending limit."""
    user = current_user_key()
    category = request.form.get("category", "").strip()[:60]
    limit = parse_amount(request.form.get("limit", ""))

    if not category or limit is None:
        flash("Please enter a category name and a limit above $0.")
        return redirect(url_for("budgeting"))

    result = storage.update_postgres_budget(
        postgres_db, user, budget_id, category, round(limit, 2)
    )
    if result == "not_found":
        return "Budget not found.", 404
    if result == "duplicate":
        flash(f"You already have a budget called {category}.")
    else:
        flash(f"Updated budget {category} (${limit:.2f}).")
    return redirect(url_for("budgeting"))


@app.route("/budgeting/remove/<int:budget_index>", methods=["POST"])
def remove_budget(budget_index):
    storage.remove_postgres_budget_at(postgres_db, current_user_key(), budget_index)
    return redirect(url_for("budgeting"))


@app.route("/goals", methods=["POST"])
def add_goal():
    name = request.form.get("name", "").strip()
    target = parse_amount(request.form.get("target", ""))
    deadline_text = request.form.get("deadline", "").strip()
    deadline = parse_date(deadline_text) if deadline_text else None

    if not name or target is None:
        flash("Please enter a goal name and a target above $0.")
    elif deadline_text and (deadline is None or deadline < today()):
        flash("Please pick a target date that hasn't passed.")
    else:
        storage.add_postgres_goal(postgres_db, current_user_key(), name[:60], round(target, 2),
                                  deadline, today())
    return redirect(url_for("budgeting"))


@app.route("/goals/<int:goal_id>/add", methods=["POST"])
def add_to_goal(goal_id):
    user = current_user_key()
    amount = parse_amount(request.form.get("amount", ""))
    if amount is None:
        flash("Please enter an amount above $0.")
        return redirect(url_for("budgeting"))
    goal = storage.add_to_postgres_goal(postgres_db, user, goal_id, round(amount, 2), today())
    if goal is None:
        return "Goal not found.", 404
    if goal["just_completed"]:
        if goal["awarded"]:  # awarded in the same transaction as the update
            flash(f"Goal complete: {goal['name']}! +{points.RULES['goal']['points']} points.")
        else:
            flash(f"Goal complete: {goal['name']}! (Goal points are limited to one per month.)")
    return redirect(url_for("budgeting"))


@app.route("/goals/<int:goal_id>/delete", methods=["POST"])
def delete_goal(goal_id):
    if request.form.get("confirm") != "yes":  # SRS 12.2.3
        flash("Please confirm that you want to delete this goal.")
        return redirect(url_for("budgeting"))
    if not storage.delete_postgres_goal(postgres_db, current_user_key(), goal_id):
        return "Goal not found.", 404
    flash("Goal deleted.")
    return redirect(url_for("budgeting"))


def parse_month(text, default):
    """'YYYY-MM' -> first day of that month, or default."""
    try:
        year, month = (int(part) for part in str(text).split("-"))
        return date(year, month, 1)
    except (TypeError, ValueError):
        return default


def bills_for_month(user, first, now):
    """Each subscription's bill in the month starting at first."""

    days_in_month = calendar.monthrange(first.year, first.month)[1]

    # Retrieve paid bills from Supabase PostgreSQL.
    paid_dates = {
        (row["subscription_id"], str(row["due_date"]))
        for row in postgres_db.query(
            """
            SELECT subscription_id, due_date
            FROM public.bill_payments
            WHERE user_key = %s AND COALESCE(unmarked, FALSE) = FALSE
            """,
            (user,)
        )
    }

    bills = []

    # Retrieve subscriptions from the same database as the bills page.
    subscriptions = storage.list_postgres_subscriptions(
        postgres_db, user
    )

    for sub in subscriptions:
        next_due = date.fromisoformat(sub["due_date"])

        due = first.replace(
            day=min(next_due.day, days_in_month)
        )

        if (sub["id"], due.isoformat()) in paid_dates:
            status = "paid"

        elif due < next_due:
            continue

        elif due == next_due and due < now:
            status = "overdue"

        else:
            status = "upcoming"

        bills.append({
            "name": sub["name"],
            "cost": sub["cost"],
            "due": due,
            "status": status,
            "category": sub["category_label"],
            "icon": sub["category_icon"]
        })

    bills.sort(
        key=lambda b: (b["due"], b["name"].lower())
    )

    return bills


@app.route("/reminders")
def reminders():
    user = current_user_key()
    now = today()
    auto_mark_bills_paid_from_transactions(user, now)
    first = parse_month(request.args.get("month"), now.replace(day=1))
    bills = bills_for_month(user, first, now)
    days_in_month = calendar.monthrange(first.year, first.month)[1]
    by_day = defaultdict(list)
    for bill in bills:
        by_day[bill["due"].day].append(bill)
    leading_blanks = (first.weekday() + 1) % 7          # grid starts on Sunday
    trailing_blanks = (-(leading_blanks + days_in_month)) % 7
    prev_month = (first - timedelta(days=1)).replace(day=1)
    next_month = storage.add_months(first)
    unpaid = [b for b in bills if b["status"] != "paid"]

    return render_template(
        "reminders.html",
        month_label=first.strftime("%B %Y"),
        days=[{"day": d, "bills": by_day.get(d, []),
               "is_today": first.replace(day=d) == now} for d in range(1, days_in_month + 1)],
        leading_blanks=leading_blanks,
        trailing_blanks=trailing_blanks,
        bills=bills,
        upcoming_count=sum(1 for b in bills if b["status"] == "upcoming"),
        overdue_count=sum(1 for b in bills if b["status"] == "overdue"),
        total_due=sum(b["cost"] for b in unpaid),
        prev_month=prev_month.strftime("%Y-%m"),
        next_month=next_month.strftime("%Y-%m"),
        this_month=now.strftime("%Y-%m"),
        viewing_this_month=first == now.replace(day=1),
    )


# ---------------------------------------------------------------------------
# Social: friends and the leaderboard (FR-7, 11.1.5)
# ---------------------------------------------------------------------------

def lookup_username(name):
    """Retrieve a Supabase user's profile by username."""
    return storage.find_postgres_profile(
        postgres_db, name
    )


@app.route("/social")
def social():
    user = current_user_key()

    friend_ids = storage.postgres_friends_of(
        postgres_db, user
    )

    board = points.leaderboard_postgres(
        postgres_db,
        user,
        friend_ids
    )

    me = next(
        (row for row in board if row["is_you"]),
        None
    )

    if me is None:
        return "User profile not found.", 404

    friends = sorted(
        (row for row in board if not row["is_you"]),
        key=lambda r: r["username"].lower()
    )

    return render_template(
        "social.html",
        friends=friends,
        current_user=me,
        leaderboard=board,
        incoming=storage.postgres_incoming_requests(
            postgres_db, user
        ),
        outgoing=storage.postgres_outgoing_requests(
            postgres_db, user
        ),
        rules=points.RULES,
        awards=points.recent_awards_postgres(
            postgres_db, user
        ),
        month_points=points.monthly_points_postgres(
            postgres_db, user, today()
        ),
    )


@app.route("/social/friends/add", methods=["POST"])
def add_friend():
    user = current_user_key()

    name = request.form.get("username", "").strip()

    other = lookup_username(name) if name else None

    if not name:
        flash("Enter a username to send a friend request.")

    elif other is None:
        flash(f"No user called {name[:30]} was found.")

    elif str(other["id"]) == str(user):
        flash("You can't add yourself as a friend.")

    else:
        result = storage.send_postgres_friend_request(
            postgres_db,
            user,
            str(other["id"])
        )

        username = other["username"]

        flash({
            "sent": f"Friend request sent to {username}.",
            "accepted": f"You and {username} are now friends.",
            "exists": f"You already have a request or friendship with {username}.",
            "self": "You can't add yourself as a friend."
        }[result])

    return redirect(url_for("social"))


@app.route("/social/friends/<username>/accept", methods=["POST"])
def accept_friend(username):
    user = current_user_key()

    other = lookup_username(username)

    if other is None:
        flash("User not found.")

    elif storage.accept_postgres_friend_request(
        postgres_db,
        user,
        str(other["id"])
    ):
        flash(f"You and {other['username']} are now friends.")

    else:
        flash("That friend request no longer exists.")

    return redirect(url_for("social"))

@app.route("/social/friends/<username>/remove", methods=["POST"])
def remove_friend(username):
    """Decline, cancel, or remove a friendship."""

    user = current_user_key()

    other = lookup_username(username)

    if other is None:
        flash("User not found.")

    elif storage.remove_postgres_friendship(
        postgres_db,
        user,
        str(other["id"])
    ):
        flash(f"{other['username']} removed.")

    else:
        flash("Friendship or friend request not found.")

    return redirect(url_for("social"))


# ---------------------------------------------------------------------------
# Registration (accounts live in the local database; replaces Supabase)
# ---------------------------------------------------------------------------

REGISTER_SUCCESS = (
    "Registration submitted! Check your email if confirmation is required."
)


@app.route("/register", methods=["GET", "POST"])
def register():
    error = ""
    success = ""

    if request.method == "POST":
        ip = client_ip()

        if not register_limiter.try_hit(ip):
            error = (
                "Too many sign-up attempts. Please try again in "
                f"{wait_message(register_limiter.retry_after(ip))}."
            )
            return render_template(
                "register.html",
                error=error,
                success=success
            ), 429

        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        error = validate_registration(
            username, email, password, confirm_password
        )

        if not error and storage.find_postgres_profile(postgres_db, username):
            error = "That username is taken. Try a different one."

        if not error:
            try:
                client = get_supabase_client()

                response = client.auth.sign_up({
                    "email": email,
                    "password": password,
                    "options": {
                        "data": {
                            "username": username
                        }
                    }
                })

                if response.user is not None:
                    success = REGISTER_SUCCESS
                else:
                    error = "Registration failed. Please try again."

            except AuthApiError as exc:
                app.logger.warning(
                    "Supabase registration failed: %s (status=%s, code=%s): %s",
                    type(exc).__name__, exc.status, exc.code, exc.message
                )
                error = SIGNUP_ERRORS.get(
                    exc.code or "", "Registration failed. Please try again later."
                )
            except Exception as exc:
                app.logger.warning(
                    "Supabase registration failed: %s: %s",
                    type(exc).__name__, exc
                )
                error = "Registration failed. Please try again later."

    return render_template(
        "register.html",
        error=error,
        success=success
    )


# What the person sees for each Supabase sign-up error code. The raw message
# only goes to the server log.
SIGNUP_ERRORS = {
    "user_already_exists": "An account with that email already exists. Try logging in instead.",
    "email_exists": "An account with that email already exists. Try logging in instead.",
    "email_address_invalid": "Please use a real email address you can receive mail at.",
    "email_address_not_authorized": "Sign-up emails can't be sent to that address yet. Try another email.",
    "over_email_send_rate_limit": "Too many sign-up emails were sent recently. Please try again in an hour.",
    "over_request_rate_limit": "Too many sign-up attempts. Please wait a few minutes and try again.",
    "weak_password": "That password is too weak. Use a longer one with a mix of letters, numbers and symbols.",
    "signup_disabled": "New sign-ups are turned off right now.",
    "unexpected_failure": "That username may already be taken. Try a different one.",
}


def validate_registration(username, email, password, confirm_password):
    """Return an error message, or "" if the registration form is valid."""

    if not username or not email or not password or not confirm_password:
        return "Please fill out all fields."

    if not USERNAME_PATTERN.match(username):
        return (
            "Username must be 3-30 characters and use only letters, numbers, "
            "dots, dashes or underscores."
        )

    if not EMAIL_PATTERN.match(email):
        return "Please enter a valid email address."

    if password != confirm_password:
        return "Passwords do not match."

    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must contain at least {MIN_PASSWORD_LENGTH} characters."

    if not password.strip():
        return "Password cannot be only spaces."

    if any(unicodedata.category(ch) == "Cc" for ch in password):
        return "Password cannot contain control characters such as tabs or line breaks."

    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        return "Password is too long (maximum 72 characters, fewer if it uses emoji or accents)."

    return ""

@app.route("/logout")
def logout():
    session.clear()
    flash("You have been successfully logged out.", "success")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Plaid routes (sequence diagram steps 1-35). All need a login (require_login).
# The access token never appears in a response, cookie or session (TC-09.2.2).
# ---------------------------------------------------------------------------
PLAID_DISABLED_MESSAGE = "Bank linking isn't set up on this server yet."


def load_bank_data(sync):
    """Accounts and transactions for the current user, syncing first if asked.
    On a Plaid failure the last saved data is still returned (SRS 12.2.2).
    Manual/cash transactions stored in plaid_transactions are always loaded even
    when Plaid is disabled or no bank is linked."""
    data = {"enabled": plaid_ready(), "items": [], "accounts": [], "transactions": [],
            "errors": [], "relink": []}
    user = current_user_key()
    try:
        if data["enabled"]:
            if sync:
                result = plaid.sync_user(plaid_client, plaid_store, plaid_cipher, user)
                data["errors"], data["relink"] = result["errors"], result["relink"]
            data["items"] = [{"item_id": i["item_id"], "institution_name": i.get("institution_name")}
                             for i in plaid_store.get_items(user)]
            data["accounts"] = plaid_store.get_accounts(user)
            if sync and data["items"] and not data["errors"]:
                sync_recurring_bills_and_budget(user, ensure_bills_budget=False)
        data["transactions"] = plaid_store.get_transactions(user, limit=None)
    except Exception:
        app.logger.exception("Loading bank data failed")
        data["errors"].append(plaid.DEFAULT_ERROR)
        return data
    if data["enabled"] and sync and data["items"] and not data["errors"]:
        try:
            points.record_sync_day_postgres(postgres_db, user, today())  # "Track expenses for 7 days"
        except Exception:
            app.logger.exception("Recording the sync day failed")
    return data


def public_account(a):
    """Fields safe to send to the browser: no tokens, mask only (TC-09.3.5)."""
    keys = ("account_id", "item_id", "institution_name", "name", "mask", "type",
            "subtype", "balance_current", "balance_available", "iso_currency_code",
            "last_updated")
    return {k: a.get(k) for k in keys}


def public_transaction(t):
    keys = ("transaction_id", "account_id", "amount", "date", "name", "merchant_name",
            "category", "pending")
    return {k: t.get(k) for k in keys}


def plaid_error_response(exc, status=502):
    app.logger.warning("Plaid error %s (request_id=%s): %s",
                       exc.error_code, exc.request_id, exc.message)
    if exc.error_code == "RATE_LIMIT_EXCEEDED":
        status = 429
    return jsonify({"error": plaid.friendly_message(exc), "code": exc.error_code}), status


def _suggestion_items(user, reference_tx, budget_category):
    """Build serializable similar-expense suggestions for a newly assigned transaction."""
    if not reference_tx or not budget_category:
        return []
    all_tx = plaid_store.get_transactions(user, limit=None)
    similar = plaid.find_similar_transactions(reference_tx, all_tx, budget_category)
    return [
        {
            "transaction_id": t["transaction_id"],
            "name": t.get("merchant_name") or t.get("name") or "Expense",
            "date": str(t["date"]),
            "date_display": nice_date(t["date"]),
            "amount": float(t["amount"]),
            "category": category_label(t.get("category")),
        }
        for t in similar
    ]


@app.route("/accounts")
def accounts():
    user = current_user_key()
    bank = load_bank_data(sync=True)
    budgets = storage.list_postgres_budgets(postgres_db, user)
    for t in bank["transactions"]:
        t["is_expense"] = plaid.is_budgetable_transaction(t)
        t["matched_budgets"] = plaid.matching_budgets(t, budgets)

    valid_budget_map = {b["category"].lower(): b["category"] for b in budgets}

    selected_budgets = []
    for raw in request.args.getlist("budget"):
        cleaned = raw.strip()
        if cleaned == plaid.UNTAGGED_FILTER:
            if plaid.UNTAGGED_FILTER not in selected_budgets:
                selected_budgets.append(plaid.UNTAGGED_FILTER)
        elif cleaned.lower() in valid_budget_map:
            canonical = valid_budget_map[cleaned.lower()]
            if canonical not in selected_budgets:
                selected_budgets.append(canonical)

    selected_types = []
    for raw in request.args.getlist("type"):
        cleaned = raw.strip().lower()
        if cleaned in plaid.TX_TYPE_FILTER_KEYS and cleaned not in selected_types:
            selected_types.append(cleaned)

    filtered_transactions = plaid.filter_transactions(
        bank["transactions"], budgets, selected_budgets, selected_types
    )

    pending_suggestions = None
    saved = session.get("budget_suggestions")
    if isinstance(saved, dict) and saved.get("budget_category") and saved.get("transaction_ids"):
        tx_by_id = {t["transaction_id"]: t for t in bank["transactions"]}
        items = []
        for tx_id in saved["transaction_ids"]:
            t = tx_by_id.get(tx_id)
            if t and t["is_expense"] and not t.get("budget_category"):
                items.append({
                    "transaction_id": t["transaction_id"],
                    "name": t.get("merchant_name") or t.get("name") or "Expense",
                    "date": str(t["date"]),
                    "date_display": nice_date(t["date"]),
                    "amount": float(t["amount"]),
                    "category": category_label(t.get("category")),
                })
        if items:
            pending_suggestions = {
                "budget_category": saved["budget_category"],
                "source_name": saved.get("source_name") or "",
                "items": items,
            }
        else:
            session.pop("budget_suggestions", None)

    summary = account_summary(bank["accounts"])
    cash_total = sum(g["total"] for g in summary["groups"] if g["label"] == "Cash")
    return render_template("accounts.html", bank=bank, summary=summary, cash_total=cash_total,
                           budgets=budgets,
                           filtered_transactions=filtered_transactions,
                           selected_budgets=selected_budgets,
                           selected_types=selected_types,
                           tx_type_filters=plaid.TX_TYPE_FILTERS,
                           untagged_filter=plaid.UNTAGGED_FILTER,
                           filters_active=bool(selected_budgets or selected_types),
                           expense_categories=plaid.MANUAL_EXPENSE_CATEGORIES,
                           today=today().isoformat(),
                           suggestions=pending_suggestions,
                           disabled_message=PLAID_DISABLED_MESSAGE)


@app.route("/transactions/add", methods=["POST"])
def add_manual_transaction():
    """Add a custom cash or manual expense mirroring Plaid's transaction format."""
    user = current_user_key()
    payload = request.get_json(silent=True) if request.is_json else None
    source = payload if isinstance(payload, dict) else request.form

    name = str(source.get("name") or "").strip()
    amount = parse_amount(source.get("amount", ""))
    tx_date = parse_date(source.get("date", "")) or (today() if not str(source.get("date") or "").strip() else None)
    raw_category = str(source.get("category") or "OTHER").strip().upper()
    raw_budget = str(source.get("budget_category") or "").strip()

    error = ""
    if not name:
        error = "Enter a description or merchant name for the expense."
    elif amount is None:
        error = "Enter an expense amount above $0, like 12.50."
    elif tx_date is None:
        error = "Enter a valid expense date."
    elif raw_category not in plaid.MANUAL_EXPENSE_CATEGORY_KEYS:
        error = "Choose a valid expense category."

    assigned_budget = None
    if not error and raw_budget:
        budgets = storage.list_postgres_budgets(postgres_db, user)
        matched = next((b for b in budgets if b["category"].lower() == raw_budget.lower()), None)
        if matched is None:
            error = "Selected budget category was not found."
        else:
            assigned_budget = matched["category"]

    if error:
        if request.is_json:
            return jsonify(error=error), 400
        flash(error)
        return redirect(url_for("accounts") + "#add-expense")

    tx_id = plaid_store.add_manual_transaction(
        user,
        round(amount, 2),
        tx_date.isoformat(),
        name[:100],
        category=raw_category,
        budget_category=assigned_budget,
    )
    if assigned_budget and assigned_budget.lower() == "bills":
        storage.undismiss_recurring_bill(postgres_db, user, plaid._normalize_source(name[:100]))
        sync_bills_budget_to_subscriptions(user)
    suggestions = []
    if assigned_budget:
        created_tx = plaid_store.get_transaction(user, tx_id)
        suggestions = _suggestion_items(user, created_tx, assigned_budget)

    if request.is_json:
        return jsonify(ok=True, transaction_id=tx_id, suggestions=suggestions), 201
    if suggestions:
        session["budget_suggestions"] = {
            "budget_category": assigned_budget,
            "source_name": name[:100],
            "transaction_ids": [s["transaction_id"] for s in suggestions],
        }
    else:
        session.pop("budget_suggestions", None)
    flash(f"Added expense: {name[:100]} (${amount:.2f}).")
    return redirect(url_for("accounts"))


@app.route("/transactions/<transaction_id>/delete", methods=["POST"])
def delete_manual_transaction(transaction_id):
    """Delete a user-created cash/manual expense (synced Plaid rows cannot be deleted here)."""
    user = current_user_key()
    if not plaid_store.delete_manual_transaction(user, transaction_id):
        if request.is_json:
            return jsonify(error="Manual expense not found."), 404
        return "Manual expense not found.", 404
    if request.is_json:
        return jsonify(ok=True)
    flash("Manual expense deleted.")
    return redirect(url_for("accounts"))


@app.route("/transactions/<transaction_id>/budget", methods=["POST"])
def assign_transaction_budget(transaction_id):
    """Assign or clear a custom budget category override on a Plaid transaction."""
    user = current_user_key()
    tx = plaid_store.get_transaction(user, transaction_id)
    if tx is None:
        if request.is_json:
            return jsonify(error="Transaction not found."), 404
        return "Transaction not found.", 404

    payload = request.get_json(silent=True) if request.is_json else None
    raw_category = (payload.get("budget_category") if isinstance(payload, dict)
                    else request.form.get("budget_category", ""))
    budget_category = str(raw_category or "").strip()

    if budget_category == plaid.EXCLUDED_BUDGET_VALUE:
        if not plaid.is_budgetable_transaction(tx):
            msg = "Only posted expense transactions can be updated."
            if request.is_json:
                return jsonify(error=msg), 400
            flash(msg)
            return redirect(url_for("accounts"))
        assigned = plaid.EXCLUDED_BUDGET_VALUE
    elif budget_category:
        if not plaid.is_budgetable_transaction(tx):
            msg = "Only posted expense transactions can be assigned to a budget."
            if request.is_json:
                return jsonify(error=msg), 400
            flash(msg)
            return redirect(url_for("accounts"))

        budgets = storage.list_postgres_budgets(postgres_db, user)
        matched = next(
            (b for b in budgets if b["category"].lower() == budget_category.lower()),
            None,
        )
        if matched is None:
            msg = "Selected budget category was not found."
            if request.is_json:
                return jsonify(error=msg), 400
            flash(msg)
            return redirect(url_for("accounts"))

        assigned = matched["category"]
    else:
        assigned = None

    plaid_store.set_transaction_budget_category(user, transaction_id, assigned)
    if assigned and assigned.lower() == "bills":
        storage.undismiss_recurring_bill(
            postgres_db, user, plaid._normalize_source(tx.get("merchant_name") or tx.get("name"))
        )
        sync_bills_budget_to_subscriptions(user)
    should_suggest = bool(assigned and assigned != plaid.EXCLUDED_BUDGET_VALUE)
    suggestions = _suggestion_items(user, tx, assigned) if should_suggest else []
    source_name = tx.get("merchant_name") or tx.get("name") or ""

    if request.is_json:
        session.pop("budget_suggestions", None)
        user_budgets = storage.list_postgres_budgets(postgres_db, user)
        tx_after = dict(tx, budget_category=assigned)
        return jsonify(
            ok=True,
            budget_category=assigned,
            excluded=(assigned == plaid.EXCLUDED_BUDGET_VALUE),
            in_budget=bool(plaid.matching_budgets(tx_after, user_budgets)),
            source_name=source_name,
            suggestions=suggestions,
        )
    if suggestions:
        session["budget_suggestions"] = {
            "budget_category": assigned,
            "source_name": source_name,
            "transaction_ids": [s["transaction_id"] for s in suggestions],
        }
    else:
        session.pop("budget_suggestions", None)
    if assigned == plaid.EXCLUDED_BUDGET_VALUE:
        flash("Removed transaction from budgets.")
    elif assigned:
        flash(f"Assigned transaction to {assigned}.")
    else:
        flash("Transaction reset to automatic category.")
    return redirect(url_for("accounts"))


@app.route("/transactions/budget/bulk", methods=["POST"])
def bulk_assign_transaction_budget():
    """Assign a custom budget category to multiple suggested transactions at once."""
    user = current_user_key()
    payload = request.get_json(silent=True) if request.is_json else None
    if isinstance(payload, dict):
        budget_category = str(payload.get("budget_category") or "").strip()
        raw_ids = payload.get("transaction_ids") or []
    else:
        budget_category = request.form.get("budget_category", "").strip()
        raw_ids = request.form.getlist("transaction_ids")

    budgets = storage.list_postgres_budgets(postgres_db, user)
    matched = next(
        (b for b in budgets if b["category"].lower() == budget_category.lower()),
        None,
    ) if budget_category else None

    if matched is None:
        msg = "Selected budget category was not found."
        if request.is_json:
            return jsonify(error=msg), 400
        flash(msg)
        return redirect(url_for("accounts"))

    valid_ids = []
    for tx_id in raw_ids:
        tx = plaid_store.get_transaction(user, str(tx_id))
        if tx is not None and plaid.is_budgetable_transaction(tx):
            valid_ids.append(tx["transaction_id"])

    updated_count = plaid_store.set_transactions_budget_category(
        user, valid_ids, matched["category"]
    )
    if matched["category"].lower() == "bills":
        for tx_id in valid_ids:
            tx = plaid_store.get_transaction(user, tx_id)
            if tx:
                storage.undismiss_recurring_bill(
                    postgres_db, user, plaid._normalize_source(tx.get("merchant_name") or tx.get("name"))
                )
        sync_bills_budget_to_subscriptions(user)
    session.pop("budget_suggestions", None)

    if request.is_json:
        return jsonify(
            ok=True,
            budget_category=matched["category"],
            updated_ids=valid_ids,
            updated_count=updated_count,
        )
    if updated_count:
        flash(f"Added {updated_count} similar expense{'s' if updated_count != 1 else ''} to {matched['category']}.")
    else:
        flash("No expenses were selected.")
    return redirect(url_for("accounts"))


@app.route("/transactions/budget/dismiss", methods=["POST"])
def dismiss_budget_suggestions():
    """Clear any pending similar-expense suggestions stored in the session."""
    session.pop("budget_suggestions", None)
    if request.is_json:
        return jsonify(ok=True)
    return redirect(url_for("accounts"))


@app.route("/plaid/link_token", methods=["POST"])
def plaid_link_token():
    if not plaid_ready():
        return jsonify({"error": PLAID_DISABLED_MESSAGE}), 503
    user = current_user_key()
    payload = request.get_json(silent=True) or {}
    access_token = None
    item_id = payload.get("item_id")
    try:
        if item_id:  # update mode: reconnect a bank that needs a new login
            item = plaid_store.get_item(user, str(item_id))
            if not item:
                return jsonify({"error": "Bank connection not found."}), 404
            access_token = plaid_cipher.decrypt(item["access_token_enc"])
        token = plaid_client.create_link_token(user, access_token=access_token)
    except plaid.PlaidError as exc:
        return plaid_error_response(exc)
    return jsonify({"link_token": token})


@app.route("/plaid/exchange_token", methods=["POST"])
def plaid_exchange_token():
    if not plaid_ready():
        return jsonify({"error": PLAID_DISABLED_MESSAGE}), 503
    payload = request.get_json(silent=True) or {}
    public_token = str(payload.get("public_token") or "").strip()
    if not public_token:
        return jsonify({"error": "Missing public_token."}), 400
    institution = payload.get("institution") if isinstance(payload.get("institution"), dict) else {}
    user = current_user_key()
    try:
        plaid.link_bank(plaid_client, plaid_store, plaid_cipher, user, public_token, institution)
    except plaid.PlaidError as exc:
        return plaid_error_response(exc, status=400)
    result = plaid.sync_user(plaid_client, plaid_store, plaid_cipher, user)
    recurring = sync_recurring_bills_and_budget(user, ensure_bills_budget=True)
    return jsonify({"ok": True, "errors": result["errors"], "recurring": recurring})


@app.route("/plaid/accounts")
def plaid_accounts():
    bank = load_bank_data(sync=False)
    return jsonify({"accounts": [public_account(a) for a in bank["accounts"]],
                    "errors": bank["errors"]})


@app.route("/plaid/transactions")
def plaid_transactions():
    bank = load_bank_data(sync=True)
    return jsonify({"transactions": [public_transaction(t) for t in bank["transactions"]],
                    "errors": bank["errors"], "relink": bank["relink"]})


@app.route("/plaid/disconnect", methods=["POST"])
def plaid_disconnect():
    if not plaid_ready():
        flash(PLAID_DISABLED_MESSAGE)
        return redirect(url_for("accounts"))
    item_id = request.form.get("item_id", "")
    if request.form.get("confirm") != "yes":  # SRS 12.2.3
        flash("Please confirm that you want to disconnect this bank.")
        return redirect(url_for("accounts"))
    if plaid.disconnect_item(plaid_client, plaid_store, plaid_cipher, current_user_key(), item_id):
        flash("Bank disconnected. We will no longer retrieve its activity.")
        return redirect(url_for("accounts"))
    return "Bank connection not found.", 404

# ---------------------------------------------------------------------------
# Optional dev tools (devtools/ folder): leaderboard demo page at /dev.
# Nothing else in the app depends on it. Leave DEV_TOOLS_USERS empty and it
# isn't registered; delete the folder and this block does nothing.
# ---------------------------------------------------------------------------
if importlib.util.find_spec("devtools") is not None:
    import devtools
    devtools.init_app(app, get_db=lambda: db, today=lambda: today(),
                      current_user=lambda: current_user_key(),
                      leaderboard=lambda user: friends_leaderboard(user),
                      username_pattern=USERNAME_PATTERN)


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
