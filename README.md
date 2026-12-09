# Cash-Cache (Ca$h Cache)

**CPSC 362 — Software Engineering**

## 1. Project Overview

Cash-Cache is a Python Flask web application designed to help
users monitor personal finances, track expenses, manage budgets
and recurring bills, and establish savings goals. It integrates
Supabase authentication and Plaid bank-data retrieval, and uses
achievement points and friend leaderboards to encourage positive
financial habits.

Cash-Cache is a financial tracking tool, not a payment processor.
It does not transfer money, execute bill payments, or deposit
money into savings accounts.

## 2. Features

- Account registration, login by username or email, and logout.
- Financial dashboard with spending charts, monthly comparisons,
  account balances, budgets, upcoming bills, and rankings.
- Optional read-only Plaid bank linking, account retrieval,
  transaction synchronization, reconnection, and disconnection.
- Budget creation, category-based spending, and remaining funds.
- Recurring bills and subscriptions, payment-status recording,
  and a calendar of upcoming, overdue, and paid bills.
- Savings goals with target amounts, optional deadlines, and
  manually recorded contributions.
- Friend requests, friendships, achievement points, and rankings.

## 3. Technology Stack

| Technology | Purpose |
|---|---|
| Python 3 | Application programming language |
| Flask / Jinja | Web framework and HTML templates |
| Supabase Auth | Registration and authentication |
| PostgreSQL | Intended primary application database |
| SQLite | Local database and older storage workflows |
| Plaid REST API | Read-only financial data integration |
| httpx | HTTP client for Plaid requests |
| cryptography | Fernet encryption of Plaid access tokens |
| python-dotenv | Environment variable loading |
| Werkzeug | Password-hash utilities |
| SVG / JavaScript | Spending charts and browser interaction |
| Render | Intended cloud hosting platform |

## 4. Source Files

### `app.py`

Main Flask application. Handles routes, authentication, session
validation, CSRF protection, rate limiting, user input, and
coordination of financial and social workflows.

### `storage.py`

Database access and persistence functions for users, budgets,
subscriptions, bill payments, savings goals, and friendships.
The supplied version declares Database (SQLite) and DuplicateUser.

### `charts.py`

Generates SVG chart geometry, axis labels, spending points,
line and area paths, and percentage changes for the dashboard.
The template renders the chart per request without a shared file.

### `points.py`

Defines achievement rules, awards, levels, budget checks,
synchronization-day tracking, and friend leaderboards.

### `plaid_service.py`

Defines PlaidClient, TokenCipher, PlaidStore, and PlaidError.
Provides bank linking, synchronization, disconnection, and
spending analysis functions.

### `templates/ and static/`

Flask templates and browser assets, including chart interaction
referenced by the supplied code. Full contents were not supplied.

## 5. Setup And Local Execution

Prerequisites: Python 3, pip, the complete matching project source,
configured Supabase services, and the corresponding database schema.

From the project directory, create a virtual environment:

```bash
python -m venv .venv
```

Activate it:

```text
Windows PowerShell: .venv\Scripts\Activate.ps1
macOS/Linux:       source .venv/bin/activate
```

If the repository contains a `requirements.txt` file, install it:

```bash
python -m pip install -r requirements.txt
```

Otherwise, the supplied imports identify these external packages:

```bash
python -m pip install flask python-dotenv supabase httpx cryptography
```

Additional dependencies, including a PostgreSQL driver, may be
required by the complete storage implementation. Versions and
requirements.txt contents have not been verified.

Create a local `.env` file with your own configuration. Do not commit
this file or real credentials to source control.

```dotenv
SUPABASE_URL=<your Supabase project URL>
SUPABASE_KEY=<your appropriate server-side project key>
FLASK_SECRET_KEY=<random persistent secret>
SESSION_COOKIE_SECURE=0
CASHCACHE_DB=instance/cashcache.db
```

Optional Plaid configuration:

```dotenv
PLAID_CLIENT_ID=<your client ID>
PLAID_SECRET=<your secret>
PLAID_ENV=sandbox
PLAID_TOKEN_KEY=<valid Fernet key>
```

Generate a Flask secret or Fernet key locally if needed:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

The PostgreSQL connection variables and schema must be obtained
from the matching PostgreSQL storage implementation. They cannot
be determined from the supplied older storage.py file.

Once the matching source files and database are configured, run:

```bash
python app.py
```

Open [http://127.0.0.1:5000/](http://127.0.0.1:5000/) in your browser (Flask default).
For HTTPS deployment, set SESSION_COOKIE_SECURE=1 and configure
persistent secrets and the production database. The exact Render
build/start configuration was not supplied.

## 6. Security And Data Handling

- Supabase Auth verifies user credentials; the application uses
  the authenticated UUID to identify user-specific records.
- Protected routes check login state and session expiration.
- CSRF tokens are checked for non-safe HTTP methods.
- Session cookies use HTTPOnly and SameSite=Lax; Secure is
  configurable for HTTPS.
- In-memory rate limiters allow five login attempts per 15 minutes
  (reset after successful login) and ten registration attempts
  per hour per client IP. Limits are local to the process.
- Plaid access tokens are encrypted with Fernet before storage.
- Plaid endpoint allowlisting prevents payment/transfer requests.
- Public bank responses expose selected account/transaction fields,
  not access tokens.
- Plaid failures are intended to allow access to previously saved
  financial data when storage remains available.

## 7. Achievement System

| Achievement | Points | Limit / condition |
|---|---:|---|
| Complete a savings goal | 200 | Once per month |
| Stay within monthly budget | 150 | Once per qualifying month |
| Track expenses | 100 | Every 7 distinct sync days |
| Pay a bill on time | 50 | Up to 4 awards per month |

**Level formula:** `1 + floor(total points / 250)`

The supplied points.py uses a unique user/rule/period award key
and monthly caps for self-reported actions. Equal leaderboard
scores share a rank (for example, 1, 1, 3). The updated app calls
PostgreSQL-specific reward functions whose bodies were not supplied.

## 8. Software Design Documentation

### `Cash-Cache_CRC_All.png`

Class-responsibility-collaborator cards for actual classes and
conceptual functional components.

### `Cash-Cache_CRC_Images.zip`

Individual PNG pages of the CRC cards.

### `Cash-Cache_Activity_Diagram.png`

UML activity diagram representing request processing, security,
and the major application workflows.

The source uses modular functions and independent classes rather
than extensive inheritance. Explicit application inheritance is
shown by PlaidError(Exception) and DuplicateUser(Exception).
Conceptual CRC cards do not represent declared Python classes.

## 9. Known Source Version Limitations

The supplied app.py references storage.PostgresDatabase and
PostgreSQL-specific storage/points functions, such as
list_postgres_budgets and leaderboard_postgres. These are absent
from the supplied storage.py and points.py versions, which use
SQLite-style SQL. The supplied PlaidStore also uses SQLite-style
question-mark placeholders while app.py passes postgres_db to it;
compatibility depends on the missing database adapter.

As supplied, the files cannot be assumed to run together. Obtain
matching module versions, verify the PostgreSQL adapter and schema,
and test the application before deployment. The setup instructions
above are conditional on resolving these discrepancies. No live
execution, database migration, or deployment has been verified.
