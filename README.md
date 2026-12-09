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

The project documentation includes six diagram artifacts that describe
Cash-Cache from structural, behavioral, and architectural perspectives.
Together, they explain how the system is organized, what the user can do,
how external services are involved, and how the application behaves over time.

### 8.1 UML Class Diagram

The UML Class Diagram presents the system's conceptual domain model and the
main data-oriented relationships in Cash-Cache.

It includes the following classes and service abstractions:

- `User`
- `PlaidItem`
- `FinancialAccount`
- `Transaction`
- `Budget`
- `SpendingReport`
- `FinancialGoal`
- `Subscription`
- `BillPayment`
- `Points / Leaderboard`
- `PlaidAPI` (external service)

The diagram shows that a user may be associated with multiple Plaid items,
financial goals, and subscriptions, while a Plaid item contains one or more
financial accounts, and accounts contain zero or more transactions. It also
shows how transactions feed into spending reports, how subscriptions relate to
bill payments, and how account/transaction data connects to budgeting and
gamification features.

This diagram is best interpreted as a **conceptual class model** rather than a
strict one-to-one rendering of the Python source files, because some classes
represent domain concepts and service abstractions instead of literal declared
Python classes.

### 8.2 CRC Cards

The CRC card document summarizes the responsibilities and collaborators of both
implementation classes and conceptual software components.

The implementation-class cards cover the concrete classes identified in the
source, including:

- `RateLimiter`
- `Database`
- `PlaidClient`
- `TokenCipher`
- `PlaidStore`
- `PlaidError`
- `DuplicateUser`
- `PostgresDatabase` (listed as unverified because its definition was not in the supplied `storage.py`)

The conceptual-component cards cover higher-level application roles, including:

- `CashCacheApp`
- `Authentication`
- `UserProfile`
- `SecurityManager`
- `Dashboard`
- `BudgetManager`
- `SavingsGoal`
- `SubscriptionManager`
- `ReminderCalendar`
- `SocialManager`
- `PointsManager`
- `PlaidService`
- `ChartGenerator`

Each card records the class or component name, source context, superclass /
subclass information when applicable, its main responsibilities, and its key
collaborators.

### 8.3 UML Use Case Diagram

The UML Use Case Diagram describes the system from the user's perspective.
It organizes the application's functionality into major feature groups and
shows the actors that interact with Cash-Cache.

**Primary actor:**
- `Customer`

**Secondary actors:**
- `Supabase Auth`
- `Plaid API`

The diagram groups the use cases into four major subsystems:

1. **Authentication**
   - Register Account
   - Log In
   - Log Out
   - Verify Credentials
   - Display Login Error

2. **Bank & Transactions**
   - Connect Bank Account
   - Disconnect Bank Account
   - View Accounts & Transactions
   - Add Manual Expense
   - Categorize Transaction
   - Bulk-Assign Similar Expenses
   - Sync Bank Activity

3. **Budgets, Bills & Insights**
   - View Spending Dashboard
   - Detect Recurring Bills
   - Manage Category Budgets
   - Manage Savings Goals
   - Manage Recurring Bills
   - Mark Bill as Paid
   - View Bill Calendar Reminders

4. **Gamification & Social**
   - View Leaderboard & Points
   - Manage Friends
   - Award Activity Points

The diagram also uses UML `<<include>>` and `<<extend>>` relationships to show
functional dependencies, such as logging in requiring credential verification,
bank-connection workflows including bank synchronization, and financial actions
feeding the points system.

### 8.4 Conceptual System Data Flow / Architecture Diagram

The architecture diagram shows the high-level system deployment and the flow of
data between the browser, the hosted application, and external services.

The major layers shown are:

- **User / Browser** — interacts with the financial dashboard.
- **Render — Web Hosting** — hosts the deployed web application.
- **Python Web App** — user interface and request handling.
- **Python Backend** — business logic and API coordination.
- **Supabase Authentication** — login and session support.
- **Supabase PostgreSQL** — storage of accounts and transaction-related data.
- **Plaid API** — bank-data retrieval.
- **Financial Institutions** — upstream providers of banking information.

The arrows indicate that login flows through Supabase Authentication, data is
read from and written to PostgreSQL, and bank data requests move through the
Plaid API to financial institutions. The diagram emphasizes separation between
hosting, application logic, persistence, and third-party integrations.

### 8.5 UML Sequence Diagram

The UML Sequence Diagram models the order of interactions among:

- `User`
- `Ca$h Cache / Flask`
- `Supabase`
- `Plaid API`

The sequence begins with a login attempt. The Flask application sends a
credential-verification request to Supabase and receives an authentication
result.

- If the login is valid, the application loads records, returns the dashboard,
  and enters a loop in which the user selects features while the session is
  active.
- Within that loop, the diagram separates **banking** behavior from **other
  feature** behavior.
- Banking operations request bank data from the Plaid API and then save or load
  data records.
- Other application actions read or update records through the application.
- An optional reward fragment records points when a qualifying action earns a
  reward.
- When the user logs out, the session ends.
- If the login is invalid, the application displays a login error.

The diagram uses UML combined fragments:

- `alt` for valid vs. invalid login and for banking vs. other feature paths
- `loop` for repeated feature usage during an active session
- `opt` for optional reward processing

### 8.6 UML Activity Diagram

The UML Activity Diagram provides a workflow-oriented view of the application
using swimlanes for:

- `User`
- `Ca$h Cache / Flask`
- `Supabase`
- `Plaid API`

The activity starts when the user enters credentials. Supabase verifies the
credentials, and the application evaluates the decision **Valid login?**

- If the answer is **No**, the user sees a login error.
- If the answer is **Yes**, the application starts a session, loads records,
  and shows the dashboard.

After the dashboard is displayed, the user chooses the next action and may
continue using the system until deciding to log out.

The workflow then branches on two key decisions:

- **Log out?** — if yes, the application clears the session and terminates.
- **Banking?** — if yes, the system retrieves bank data through the Plaid API;
  if no, the flow continues without contacting Plaid.

After either path, the application reads or updates records, processes the
result, and displays the result and any rewards before the user continues or
ends the session.

This diagram complements the sequence diagram by emphasizing control flow,
decision nodes, and responsibility partitions rather than message ordering.

### 8.7 Documentation Interpretation Notes

These six diagram artifacts should be interpreted together:

- The **Class Diagram** explains the conceptual structure of the financial
  domain.
- The **CRC Cards** explain responsibilities and collaborations.
- The **Use Case Diagram** defines the application's externally visible
  behavior.
- The **Architecture Diagram** shows deployment context and integration flow.
- The **Sequence Diagram** shows time-ordered interactions.
- The **Activity Diagram** shows control flow and workflow decisions.

Some diagrams, especially the Class Diagram and several CRC cards, use
**conceptual modeling** to explain the system at a design level. They are not
always exact mirrors of the currently supplied Python declarations. This is
intentional and useful for software engineering documentation, but it should be
kept in mind when comparing the diagrams directly to the raw source code.

## 9. Known Source Version Limitations

The supplied app.py references storage. PostgresDatabase and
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
