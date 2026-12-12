-- In-app notifications (the bell) + browser push subscriptions. Run once in the Supabase SQL editor. Safe to re-run.

create table if not exists notifications (
  id          bigserial primary key,
  user_id     uuid not null,
  kind        text not null,              -- peak_window | cliff_alert | lab_anomaly | protein_gap | weekly_brief | daily_plan
  title       text not null,
  body        text not null,
  url         text not null default '/app',
  created_at  timestamptz not null default now(),
  read_at     timestamptz
);
create index if not exists idx_notifications_user_created on notifications(user_id, created_at desc);

create table if not exists push_subscriptions (
  id          bigserial primary key,
  user_id     uuid not null,
  endpoint    text not null unique,
  p256dh      text not null,
  auth        text not null,
  user_agent  text,
  created_at  timestamptz not null default now(),
  last_ok_at  timestamptz
);
create index if not exists idx_push_subscriptions_user on push_subscriptions(user_id);

alter table user_profiles add column if not exists push_opt_in boolean not null default false;

-- Only the backend (service role) reads or writes these.
alter table notifications      enable row level security;
alter table push_subscriptions enable row level security;
