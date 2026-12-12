-- Stops signed-in users (browser / anon key) from editing money and verification
-- columns on their own row. Only your server (service role) and the SQL editor can.
-- Safe to run more than once. To undo:  DROP TRIGGER IF EXISTS protect_profile_columns ON user_profiles;

CREATE OR REPLACE FUNCTION protect_profile_columns() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  protected text[] := ARRAY['plan','pa_credits','subscription_end_date','paypal_subscription_id',
                            'cancel_at_period_end','phone_verified','phone_verified_at','reports_remaining'];
  col text;
  patch jsonb := '{}'::jsonb;
BEGIN
  -- the server uses the service role and the SQL editor has no JWT role: both pass through
  IF coalesce(auth.role(), '') NOT IN ('authenticated', 'anon') THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'UPDATE' THEN
    FOREACH col IN ARRAY protected LOOP
      patch := patch || jsonb_build_object(col, to_jsonb(OLD) -> col);   -- keep the old value
    END LOOP;
  ELSE
    -- a brand-new row created from the browser always starts as an unverified free user
    patch := jsonb_build_object('plan', 'free', 'pa_credits', 0, 'subscription_end_date', NULL,
                                'paypal_subscription_id', NULL, 'cancel_at_period_end', false,
                                'phone_verified', false, 'phone_verified_at', NULL);
  END IF;

  -- keys for columns that do not exist are ignored by jsonb_populate_record
  NEW := jsonb_populate_record(NEW, patch);
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS protect_profile_columns ON user_profiles;
CREATE TRIGGER protect_profile_columns
  BEFORE INSERT OR UPDATE ON user_profiles
  FOR EACH ROW EXECUTE FUNCTION protect_profile_columns();

-- Also make sure the SQL runner used by /setup-tables is not callable from the browser
-- (this errors harmlessly if the function does not exist):
DO $$ BEGIN
  REVOKE ALL ON FUNCTION exec_sql(text) FROM PUBLIC, anon, authenticated;
EXCEPTION WHEN undefined_function THEN NULL; END $$;
