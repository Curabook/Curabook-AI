-- Partner (dietitian) codes — run once in the Supabase SQL editor. Safe to re-run.

create table if not exists partner_codes (
  code           text primary key,                 -- e.g. SARAH20 (upper-case, letters/numbers)
  partner_name   text,
  partner_email  text,
  notes          text,
  active         boolean not null default true,
  created_at     timestamptz not null default now()
);

-- One row per user who came through a code (a user can only ever have one).
create table if not exists partner_redemptions (
  id             bigserial primary key,
  user_id        uuid not null unique,
  code           text not null references partner_codes(code) on update cascade,
  attached_at    timestamptz not null default now(),
  discount_used  boolean not null default false,   -- true if the discounted PayPal plan was used
  first_paid_at  timestamptz,                      -- set when the user's first payment goes through
  plan           text,
  amount         numeric                           -- what they actually paid on the first payment
);
create index if not exists idx_partner_redemptions_code on partner_redemptions(code);

alter table user_profiles add column if not exists partner_code text;

-- Only the backend (service role) touches these tables.
alter table partner_codes       enable row level security;
alter table partner_redemptions enable row level security;
