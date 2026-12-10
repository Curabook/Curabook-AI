-- ══════════════════════════════════════════════════════════════════════════
-- Curabook PHI — SMS Schema Migration
-- Run this once in Supabase SQL Editor (Dashboard → SQL Editor → New Query)
-- Safe to re-run — all statements use IF NOT EXISTS / ON CONFLICT DO NOTHING
-- ══════════════════════════════════════════════════════════════════════════

-- ── 1. Add SMS columns to user_profiles ──────────────────────────────────────
ALTER TABLE user_profiles
  ADD COLUMN IF NOT EXISTS phone_number  text,
  ADD COLUMN IF NOT EXISTS sms_opt_in    boolean DEFAULT false,
  ADD COLUMN IF NOT EXISTS sms_opt_in_at timestamptz,
  -- verification (a number is only saved after a correct text code)
  ADD COLUMN IF NOT EXISTS phone_verified    boolean DEFAULT false,
  ADD COLUMN IF NOT EXISTS phone_verified_at timestamptz,
  -- notification preferences (when / what to text)
  ADD COLUMN IF NOT EXISTS sms_pref_hour     smallint DEFAULT 8,
  ADD COLUMN IF NOT EXISTS sms_timezone      text,
  ADD COLUMN IF NOT EXISTS sms_types         jsonb,
  -- smart landing: visit tracking
  ADD COLUMN IF NOT EXISTS last_seen_at      timestamptz,
  ADD COLUMN IF NOT EXISTS prev_seen_at      timestamptz;

-- Index for inbound webhook lookup (phone → user)
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_profiles_phone
  ON user_profiles (phone_number)
  WHERE phone_number IS NOT NULL;

-- ── 2. Create sms_log table ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sms_log (
  id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     uuid        NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  sms_type    text        NOT NULL,   -- cliff_alert | peak_window | weekly_brief | lab_overdue | food_noise | test | admin | inbound
  body        text        NOT NULL,
  direction   text        NOT NULL,   -- outbound | inbound
  twilio_sid  text        DEFAULT '',
  sent_at     timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sms_log_user_sent
  ON sms_log (user_id, sent_at DESC);

CREATE INDEX IF NOT EXISTS idx_sms_log_user_type
  ON sms_log (user_id, sms_type, sent_at DESC);

CREATE INDEX IF NOT EXISTS idx_sms_log_direction
  ON sms_log (direction, sent_at DESC);

-- Tagged links in texts: which message brought the user back, and when
ALTER TABLE sms_log
  ADD COLUMN IF NOT EXISTS short_code  text,
  ADD COLUMN IF NOT EXISTS clicked_at  timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS idx_sms_log_short_code
  ON sms_log (short_code) WHERE short_code IS NOT NULL;

-- ── 3. RLS for sms_log ────────────────────────────────────────────────────────
ALTER TABLE sms_log ENABLE ROW LEVEL SECURITY;

DO $$ BEGIN
  CREATE POLICY sms_log_own ON sms_log
    FOR ALL USING (auth.uid() = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- ── 4. Add sms_log to the account deletion list ───────────────────────────────
-- (compliance_routes.py _USER_DATA_TABLES already has this — just making sure
--  the table exists before that code runs)

-- ── 5. Verification query — run to confirm ───────────────────────────────────
-- SELECT column_name, data_type
-- FROM information_schema.columns
-- WHERE table_name = 'user_profiles'
--   AND column_name IN ('phone_number', 'sms_opt_in', 'sms_opt_in_at');

-- SELECT COUNT(*) FROM sms_log;
