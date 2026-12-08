"""Points, levels and the friends leaderboard (SRS 8 FR-7, 11.1.2, 11.1.5).

Each award is stored once per (user, rule, period), so reloading a page never
pays out twice. Self-reported actions (savings goals, bills) also have a
monthly cap, so points can't be farmed by adding fake goals or bills.
"""
from datetime import timedelta
from decimal import Decimal

import plaid_service as plaid

RULES = {
    "goal":   {"label": "Complete a Savings Goal",         "points": 200, "monthly_cap": 1},
    "budget": {"label": "Stay Within Your Monthly Budget", "points": 150, "monthly_cap": None},
    "streak": {"label": "Track Expenses for 7 Days",       "points": 100, "monthly_cap": None},
    "bill":   {"label": "Pay a Bill on Time",              "points": 50,  "monthly_cap": 4},
}
POINTS_PER_LEVEL = 250
STREAK_DAYS = 7


def award(db, user, rule, period, today):
    """Gives the rule's points once for this period. Returns True if awarded."""
    info = RULES[rule]
    cap = info["monthly_cap"]
    if cap is not None:
        month = today.strftime("%Y-%m")
        used = db.one("SELECT count(*) AS n FROM point_awards WHERE user_key = ? AND rule = ? "
                      "AND substr(awarded_on, 1, 7) = ?", (user, rule, month))["n"]
        if used >= cap:
            return False
    _, count = db.execute(
        "INSERT OR IGNORE INTO point_awards (user_key, rule, period, points, awarded_on) "
        "VALUES (?, ?, ?, ?, ?)", (user, rule, period, info["points"], today.isoformat()))
    return count > 0


def total_points(db, user):
    return db.one("SELECT coalesce(sum(points), 0) AS n FROM point_awards WHERE user_key = ?", (user,))["n"]


def level_for(points):
    return 1 + points // POINTS_PER_LEVEL


def recent_awards(db, user, limit=5):
    rows = db.query("SELECT rule, points, awarded_on FROM point_awards WHERE user_key = ? "
                    "ORDER BY awarded_on DESC, rowid DESC LIMIT ?", (user, limit))
    for row in rows:
        row["label"] = RULES.get(row["rule"], {}).get("label", "Other points")
    return rows


# ---- automatic rules ---------------------------------------------------

def record_sync_day(db, user, today):
    """Called after a successful bank sync. +100 for every 7 different days."""
    db.execute("INSERT OR IGNORE INTO sync_days (user_key, day) VALUES (?, ?)", (user, today.isoformat()))
    days = db.one("SELECT count(*) AS n FROM sync_days WHERE user_key = ?", (user,))["n"]
    awarded = False
    for block in range(STREAK_DAYS, days + 1, STREAK_DAYS):
        awarded |= award(db, user, "streak", f"{block}-days", today)
    return awarded


def record_sync_day_postgres(db, user, today):
    """record_sync_day, stored in Supabase (public.sync_days / point_awards)."""
    db.execute("INSERT INTO public.sync_days (user_key, day) VALUES (%s, %s) "
               "ON CONFLICT (user_key, day) DO NOTHING", (user, today))
    days = db.one("SELECT count(*) AS n FROM public.sync_days WHERE user_key = %s", (user,))["n"]
    awarded = False
    for block in range(STREAK_DAYS, days + 1, STREAK_DAYS):
        awarded |= award_postgres(db, user, "streak", f"{block}-days", today)
    return awarded


def previous_month(today):
    return (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def budget_month_earned(budgets, transactions, today):
    """Last month (YYYY-MM) if its bank spending stayed within the total budget,
    else None. Needs a budget and bank data for that month, so there's
    something to judge."""
    limit = sum(float(b["amount_limit"]) for b in budgets)
    if limit <= 0:
        return None
    month = previous_month(today)
    in_month = [t for t in transactions if str(t["date"]).startswith(month)]
    if not in_month:
        return None
    spent = sum(float(t["amount"]) for t in in_month if plaid.is_expense(t))
    return month if spent <= limit else None


def check_budget(db, user, budgets, transactions, today):
    """+150 if last month's bank spending stayed within the total budget."""
    month = budget_month_earned(budgets, transactions, today)
    return award(db, user, "budget", month, today) if month else False


def check_budget_postgres(db, user, budgets, transactions, today):
    """check_budget, with the points stored in Supabase."""
    month = budget_month_earned(budgets, transactions, today)
    return award_postgres(db, user, "budget", month, today) if month else False


# ---- leaderboard -------------------------------------------------------

def leaderboard(db, user, friends):
    """You and your accepted friends, most points first. Equal points share a
    rank (1, 1, 3) (TC-07.2.1). Friends see only names, points and levels."""
    rows = []
    for name in [user] + list(friends):
        pts = total_points(db, name)
        rows.append({"username": name, "points": pts, "level": level_for(pts), "is_you": name == user})
    rows.sort(key=lambda r: (-r["points"], r["username"].lower()))
    for i, row in enumerate(rows):
        row["rank"] = rows[i - 1]["rank"] if i and row["points"] == rows[i - 1]["points"] else i + 1
    return rows

def award_postgres(db, user, rule, period, today):
    """Award points using Supabase PostgreSQL."""

    with db.connect() as conn:
        with conn.cursor() as cur:
            return award_postgres_cursor(
                cur, user, rule, period, today
            )


def award_postgres_cursor(cur, user, rule, period, today):
    """Award points within an existing database transaction."""

    info = RULES[rule]
    cap = info["monthly_cap"]

    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"points:{user}:{rule}",)
    )

    if cap is not None:
        month = today.strftime("%Y-%m")

        cur.execute(
            """
            SELECT COUNT(*) AS n
            FROM public.point_awards
            WHERE user_key = %s
            AND rule = %s
            AND TO_CHAR(awarded_on, 'YYYY-MM') = %s
            """,
            (user, rule, month)
        )

        used = cur.fetchone()["n"]

        if used >= cap:
            return False

    cur.execute(
        """
        INSERT INTO public.point_awards
            (user_key, rule, period, points, awarded_on)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (user_key, rule, period)
        DO NOTHING
        """,
        (user, rule, period, info["points"], today)
    )

    return cur.rowcount > 0

def total_points_postgres(db, user):
    return db.one(
        """
        SELECT COALESCE(SUM(points), 0) AS n
        FROM public.point_awards
        WHERE user_key = %s
        """,
        (user,)
    )["n"]

def recent_awards_postgres(db, user, limit=5):
    rows = db.query(
        """
        SELECT rule, points, awarded_on
        FROM public.point_awards
        WHERE user_key = %s
        ORDER BY awarded_on DESC, rule, period
        LIMIT %s
        """,
        (user, limit)
    )

    for row in rows:
        row["awarded_on"] = row["awarded_on"].isoformat()
        row["label"] = RULES.get(
            row["rule"], {}
        ).get("label", "Other points")

    return rows

def monthly_points_postgres(db, user, today):
    return db.one(
        """
        SELECT COALESCE(SUM(points), 0) AS n
        FROM public.point_awards
        WHERE user_key = %s
        AND TO_CHAR(awarded_on, 'YYYY-MM') = %s
        """,
        (user, today.strftime("%Y-%m"))
    )["n"]

def leaderboard_postgres(db, user, friends):
    rows = []

    for user_id in [user] + list(friends):

        profile = db.one(
            """
            SELECT username
            FROM public.profiles
            WHERE id = %s
            """,
            (user_id,)
        )

        if profile is None:
            continue

        pts = total_points_postgres(db, user_id)

        rows.append({
            "user_id": str(user_id),
            "username": profile["username"],
            "points": pts,
            "level": level_for(pts),
            "is_you": str(user_id) == str(user)
        })

    rows.sort(
        key=lambda r: (-r["points"], r["username"].lower())
    )

    for i, row in enumerate(rows):
        row["rank"] = (
            rows[i - 1]["rank"]
            if i and row["points"] == rows[i - 1]["points"]
            else i + 1
        )

    return rows

def record_sync_day_postgres(db, user, today):
    """Award 100 points for every 7 unique bank sync days."""

    with db.connect() as conn:
        with conn.cursor() as cur:

            cur.execute(
                """
                SELECT pg_advisory_xact_lock(
                    hashtextextended(%s, 0)
                )
                """,
                (f"sync-days:{user}",)
            )

            cur.execute(
                """
                INSERT INTO public.sync_days (user_key, day)
                VALUES (%s, %s)
                ON CONFLICT (user_key, day) DO NOTHING
                """,
                (user, today)
            )

            cur.execute(
                """
                SELECT COUNT(*) AS n
                FROM public.sync_days
                WHERE user_key = %s
                """,
                (user,)
            )

            days = cur.fetchone()["n"]

            awarded = False

            for block in range(
                STREAK_DAYS,
                days + 1,
                STREAK_DAYS
            ):
                awarded |= award_postgres_cursor(
                    cur,
                    user,
                    "streak",
                    f"{block}-days",
                    today
                )

            return awarded

def check_budget_postgres(db, user, budgets, transactions, today):
    """Award 150 points for staying within last month's budget."""

    limit = sum(
        (Decimal(str(b["amount_limit"])) for b in budgets),
        Decimal("0")
    )

    if limit <= 0:
        return False

    month = previous_month(today)

    in_month = [
        t for t in transactions
        if str(t["date"]).startswith(month)
    ]

    if not in_month:
        return False

    spent = sum(
        (
            Decimal(str(t["amount"]))
            for t in in_month
            if plaid.is_expense(t)
        ),
        Decimal("0")
    )

    if spent <= limit:
        return award_postgres(
            db,
            user,
            "budget",
            month,
            today
        )

    return False