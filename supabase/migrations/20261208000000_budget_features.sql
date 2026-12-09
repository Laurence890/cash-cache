-- Additions for budget transaction overrides, recurring bill detection,
-- editable/locked due dates, auto-paid/unmarked tracking, and dismissed auto-bill tracking.

alter table public.plaid_transactions
    add column if not exists budget_category text;

alter table public.subscriptions
    add column if not exists source_key text,
    add column if not exists is_auto boolean not null default false,
    add column if not exists due_date_locked boolean not null default false,
    add column if not exists frequency text not null default 'monthly';

alter table public.bill_payments
    add column if not exists is_auto boolean not null default false,
    add column if not exists unmarked boolean not null default false,
    add column if not exists transaction_id text;

create table if not exists public.dismissed_recurring_bills (
    user_key    text not null,
    source_key  text not null,
    primary key (user_key, source_key)
);

alter table public.dismissed_recurring_bills enable row level security;
