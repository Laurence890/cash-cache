-- Budgets and savings goals for Ca$h Cache (moved from the local SQLite file).
--
-- Same conventions as subscriptions and point_awards: user_key is the Supabase
-- auth UUID, rows go away when the user is deleted, money is exact numeric,
-- and RLS is on with no policies, so only the Flask server (DATABASE_URL)
-- can read or write them.

-- ---------------------------------------------------------------------------
-- budgets: one row per spending category per user
-- ---------------------------------------------------------------------------
create table if not exists public.budgets (
    id            bigint generated always as identity primary key,
    user_key      uuid not null references auth.users (id) on delete cascade,
    category      text not null,
    amount_limit  numeric(12, 2) not null check (amount_limit > 0),
    spent         numeric(12, 2) not null default 0 check (spent >= 0),  -- used only when no bank is linked
    created_at    timestamptz not null default now()
);

-- A user can't have two budgets for the same category, in any letter case.
create unique index if not exists budgets_user_category_idx
    on public.budgets (user_key, lower(category));

-- ---------------------------------------------------------------------------
-- savings_goals
-- ---------------------------------------------------------------------------
create table if not exists public.savings_goals (
    id            bigint generated always as identity primary key,
    user_key      uuid not null references auth.users (id) on delete cascade,
    name          text not null,
    target        numeric(12, 2) not null check (target > 0),
    saved         numeric(12, 2) not null default 0 check (saved >= 0),
    deadline      date,                          -- the goal's time frame (FR-8)
    completed_on  date,
    created_on    date not null default current_date
);

create index if not exists savings_goals_user_idx on public.savings_goals (user_key);

-- ---------------------------------------------------------------------------
-- Row level security (server-only, like subscriptions)
-- ---------------------------------------------------------------------------
alter table public.budgets       enable row level security;
alter table public.savings_goals enable row level security;
