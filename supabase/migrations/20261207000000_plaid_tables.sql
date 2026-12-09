-- Plaid (bank linking) tables for Ca$h Cache.
--
-- One row in plaid_items per bank login, its accounts in plaid_accounts and
-- their activity in plaid_transactions. Every row belongs to one Supabase user
-- (user_key = auth.users.id, the same value the app keeps in session["user_id"]).
--
-- Deleting an item removes its accounts and transactions (SRS 12.2.4), and
-- deleting a user removes all of their bank data.
--
-- The Flask server reads and writes these tables over DATABASE_URL (a role that
-- bypasses RLS). RLS is on so nothing is reachable through the public Supabase
-- API: plaid_items has no policies at all because it holds the encrypted access
-- token; accounts and transactions are readable by their owner only.

-- ---------------------------------------------------------------------------
-- plaid_items
-- ---------------------------------------------------------------------------
create table if not exists public.plaid_items (
    item_id           text primary key,
    user_key          uuid not null references auth.users (id) on delete cascade,
    access_token_enc  text not null,          -- Fernet-encrypted with PLAID_TOKEN_KEY
    institution_id    text,
    institution_name  text,
    cursor            text,                   -- /transactions/sync cursor
    created_at        timestamptz not null default now(),
    updated_at        timestamptz not null default now()
);

create index if not exists plaid_items_user_idx on public.plaid_items (user_key);

-- ---------------------------------------------------------------------------
-- plaid_accounts
-- ---------------------------------------------------------------------------
create table if not exists public.plaid_accounts (
    account_id         text primary key,
    item_id            text not null references public.plaid_items (item_id) on delete cascade,
    user_key           uuid not null references auth.users (id) on delete cascade,
    institution_name   text,
    name               text not null default '',
    mask               text,
    type               text,
    subtype            text,
    balance_current    numeric(18, 2),
    balance_available  numeric(18, 2),
    iso_currency_code  text,
    last_updated       timestamptz
);

create index if not exists plaid_accounts_user_idx on public.plaid_accounts (user_key);
create index if not exists plaid_accounts_item_idx on public.plaid_accounts (item_id);

-- ---------------------------------------------------------------------------
-- plaid_transactions
-- ---------------------------------------------------------------------------
create table if not exists public.plaid_transactions (
    transaction_id          text primary key,
    account_id              text not null references public.plaid_accounts (account_id) on delete cascade,
    user_key                uuid not null references auth.users (id) on delete cascade,
    amount                  numeric(18, 2) not null,   -- Plaid sign: positive = money out
    date                    date not null,
    name                    text not null default '',
    merchant_name           text,
    category                text,
    pending                 boolean not null default false,
    pending_transaction_id  text
);

create index if not exists plaid_tx_user_date_idx on public.plaid_transactions (user_key, date desc);
create index if not exists plaid_tx_account_idx on public.plaid_transactions (account_id);

-- ---------------------------------------------------------------------------
-- Row level security
-- ---------------------------------------------------------------------------
alter table public.plaid_items        enable row level security;
alter table public.plaid_accounts     enable row level security;
alter table public.plaid_transactions enable row level security;

drop policy if exists "Owners can read their accounts" on public.plaid_accounts;
create policy "Owners can read their accounts"
    on public.plaid_accounts for select
    to authenticated
    using ((select auth.uid()) = user_key);

drop policy if exists "Owners can read their transactions" on public.plaid_transactions;
create policy "Owners can read their transactions"
    on public.plaid_transactions for select
    to authenticated
    using ((select auth.uid()) = user_key);
