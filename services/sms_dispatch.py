"""
services/sms_dispatch.py
═══════════════════════════════════════════════════════════════════════════
Proactive SMS Dispatch Engine

Called by /api/cron/sms-alerts every morning (via Render Cron Jobs or
an external scheduler hitting the endpoint with X-Cron-Secret).

For each opted-in user it:
  1. Computes their cliff risk from last_dose_date + medication type
  2. Checks protein log gap (last log vs target)
  3. Checks for lab anomalies (HbA1c, glucose drift)
  4. Decides which single most-urgent alert to send (never floods)
  5. Sends via Twilio, logs to sms_log table

One SMS per user per day maximum — the engine picks the highest priority
signal and sends that one message, keeping it personal and not spammy.

Alert priority order:
  CLIFF_PEAK   → days 14-21 post-cessation (ghrelin peak window)
  CLIFF_HIGH   → days 7-14 or 21-28 (elevated risk)
  CLIFF_ENTER  → day 7 exactly (entering danger window)
  LAB_ANOMALY  → HbA1c > 5.7 or fasting glucose > 100 flagged
  PROTEIN_GAP  → no protein log in 48h + user has goal weight set
  WEEKLY_CHECK → Sunday check-in nudge for stable users
  NONE         → nothing to send today

Environment variables required (same as sms_routes.py):
  TWILIO_ACCOUNT_SID
  TWILIO_AUTH_TOKEN
  TWILIO_FROM_NUMBER   — your Twilio number (e.g. +15005550006)
═══════════════════════════════════════════════════════════════════════════
"""

import os
from datetime import date, datetime, timedelta, timezone
from typing import Optional

# ── Half-lives (days) — mirrors health_routes._HALF_LIVES ────────────────────
_HALF_LIVES = {
    "semaglutide": 7.0,
    "tirzepatide": 5.0,
}

# ── Ghrelin phase map — mirrors health_routes._GHRELIN_PHASES ────────────────
_PHASES = [
    (0,  7,   "active"),
    (7,  14,  "cliff_high"),
    (14, 21,  "cliff_peak"),
    (21, 28,  "cliff_high"),
    (28, 42,  "moderate"),
    (42, 9999, "stable"),
]


def _phase(days_since: int) -> str:
    for start, end, label in _PHASES:
        if start <= days_since < end:
            return label
    return "stable"


# ── Twilio client ─────────────────────────────────────────────────────────────

def _get_twilio():
    from twilio.rest import Client
    sid   = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    if not sid or not token:
        raise RuntimeError("Twilio credentials not set")
    return Client(sid, token)


def _from_number() -> str:
    n = os.getenv("TWILIO_FROM_NUMBER", "")
    if not n:
        raise RuntimeError("TWILIO_FROM_NUMBER not set")
    return n


# ── Already sent today? ───────────────────────────────────────────────────────

def _already_sent_today(supabase, user_id: str) -> bool:
    """Return True if we already sent an SMS to this user today."""
    today_str = date.today().isoformat()
    try:
        res = supabase.table("sms_log") \
            .select("id") \
            .eq("user_id", user_id) \
            .eq("direction", "outbound") \
            .gte("sent_at", today_str + "T00:00:00+00:00") \
            .limit(1).execute()
        return bool(res.data)
    except Exception:
        return False


# ── Send one SMS + log it ────────────────────────────────────────────────────

def _log(supabase, user_id: str, sms_type: str, body: str, sid: str = "") -> None:
    """Write to sms_log using the migration's schema (sms_type/body/direction/twilio_sid)."""
    try:
        supabase.table("sms_log").insert({
            "user_id":    user_id,
            "sms_type":   sms_type,
            "body":       body,
            "direction":  "outbound",
            "twilio_sid": sid or "",
        }).execute()
    except Exception as e:
        print(f"[SMS_DISPATCH] sms_log write failed for {user_id[:8]}: {e}")


def _send(supabase, user_id: str, phone: str, message_type: str, body: str) -> bool:
    """Send an SMS via Twilio and log it. Returns True only if Twilio accepted it."""
    try:
        msg = _get_twilio().messages.create(body=body, from_=_from_number(), to=phone)
    except Exception as e:
        print(f"[SMS_DISPATCH] Send failed for {user_id[:8]}: {e}")
        return False
    _log(supabase, user_id, message_type, body, getattr(msg, "sid", ""))
    print(f"[SMS_DISPATCH] Sent {message_type} to {user_id[:8]}…")
    return True


# ── Per-user alert decision engine ───────────────────────────────────────────

def _decide_alert(supabase, user_id: str, profile: dict) -> Optional[tuple[str, str]]:
    """
    Inspect the user's state and return (message_type, body) or None.

    Priority: cliff_peak > cliff_high > cliff_enter > lab_anomaly >
              protein_gap > weekly_check
    """
    first_name    = profile.get("first_name") or "there"
    last_dose     = profile.get("last_dose_date")
    glp1_status   = profile.get("glp1_status") or ""
    medication    = profile.get("medication_name") or "semaglutide"
    goal_weight   = profile.get("goal_weight_lbs")
    current_weight= profile.get("current_weight_lbs")

    today = date.today()

    # ── 1. Cliff alerts (only for stopped/tapering users with last_dose_date) ──
    if glp1_status in ("stopped", "tapering") and last_dose:
        try:
            last_dose_date = date.fromisoformat(str(last_dose)[:10])
            days_since     = (today - last_dose_date).days
            hl             = _HALF_LIVES.get(medication.lower(), 7.0)
            drug_pct       = round(100 * (0.5 ** (days_since / hl)), 1)
            phase          = _phase(days_since)

            protein_line = ""
            if goal_weight:
                try:
                    target = round(float(goal_weight) * 0.545, 1)
                    protein_line = f" Aim for {target}g protein today."
                except (ValueError, TypeError):
                    pass

            if phase == "cliff_peak":
                body = (
                    f"🚨 PHI Alert, {first_name}: Day {days_since} — you're in your peak rebound window. "
                    f"Drug at {drug_pct}%. Ghrelin is 2-3x normal right now — this is the hardest week."
                    f"{protein_line} You've got this. Reply STOP to opt out."
                )
                return ("peak_window", body)

            if phase == "cliff_high":
                body = (
                    f"⚠️ PHI Alert, {first_name}: Day {days_since} post-GLP-1. "
                    f"Drug level {drug_pct}% — elevated rebound risk."
                    f"{protein_line} Log today in PHI to track your progress. Reply STOP to opt out."
                )
                return ("cliff_alert", body)

            if days_since == 7:
                body = (
                    f"📉 PHI: {first_name}, you're entering your Cliff Window (Day 7). "
                    f"Food noise will increase as GLP-1 clears.{protein_line} "
                    f"Open PHI to see your 7-day forecast. Reply STOP to opt out."
                )
                return ("cliff_alert", body)

        except (ValueError, TypeError):
            pass

    # ── 2. Lab anomaly alert ──────────────────────────────────────────────────
    try:
        lab_res = supabase.table("health_markers") \
            .select("marker_name,value,unit,date,created_at") \
            .eq("user_id", user_id) \
            .in_("marker_name", ["HbA1c", "fasting_glucose", "glucose"]) \
            .order("created_at", desc=True) \
            .limit(5).execute()

        if lab_res.data:
            for lab in lab_res.data:
                name  = lab.get("marker_name", "")
                value = lab.get("value")
                # Only alert if lab is recent (within 14 days) and not yet alerted
                try:
                    lab_date = date.fromisoformat(str(lab.get("date") or lab.get("created_at") or "")[:10])
                    if (today - lab_date).days > 14:
                        continue
                except (ValueError, TypeError):
                    continue

                try:
                    val = float(value)
                except (TypeError, ValueError):
                    continue

                flagged = False
                detail  = ""
                if name == "HbA1c" and val >= 5.7:
                    flagged = True
                    detail  = f"HbA1c {val}% (above 5.7% threshold)"
                elif name in ("fasting_glucose", "glucose") and val >= 100:
                    flagged = True
                    detail  = f"Fasting glucose {val} mg/dL (above 100 threshold)"

                if flagged:
                    body = (
                        f"🔬 PHI Lab Flag, {first_name}: {detail}. "
                        f"This may be an early metabolic drift signal. "
                        f"Open PHI to review and generate a doctor brief. Reply STOP to opt out."
                    )
                    return ("lab_anomaly", body)
    except Exception as e:
        print(f"[SMS_DISPATCH] Lab check error for {user_id[:8]}: {e}")

    # ── 3. Protein gap alert ──────────────────────────────────────────────────
    if goal_weight:
        try:
            protein_target = round(float(goal_weight) * 0.545, 1)
            cutoff = (date.today() - timedelta(days=2)).isoformat()
            log_res = supabase.table("behavioral_logs") \
                .select("id") \
                .eq("user_id", user_id) \
                .ilike("metric_name", "protein") \
                .gte("date", cutoff) \
                .limit(1).execute()

            if not log_res.data:
                # No protein log in 48h
                weight_line = ""
                if current_weight and goal_weight:
                    try:
                        lbs_to_go = round(float(current_weight) - float(goal_weight), 1)
                        if lbs_to_go > 0:
                            weight_line = f" {lbs_to_go} lbs to your goal."
                    except (TypeError, ValueError):
                        pass
                body = (
                    f"💪 PHI Reminder, {first_name}: Haven't seen a protein log from you in 2 days. "
                    f"Your Muscle Defense target is {protein_target}g/day.{weight_line} "
                    f"Log today in PHI to keep your shield score up. Reply STOP to opt out."
                )
                return ("protein_gap", body)
        except Exception as e:
            print(f"[SMS_DISPATCH] Protein check error for {user_id[:8]}: {e}")

    # ── 4. Sunday weekly check-in ─────────────────────────────────────────────
    if today.weekday() == 6:  # Sunday
        body = (
            f"📊 PHI Weekly, {first_name}: How's your week been? "
            f"Open PHI to log your weight, protein, and any symptoms — "
            f"it keeps your Metabolic Shield accurate. Reply STOP to opt out."
        )
        return ("weekly_brief", body)

    return None  # Nothing urgent today


# ── Main dispatch function (called by cron endpoint) ─────────────────────────

def dispatch_sms_alerts(supabase) -> dict:
    """
    Loop through all SMS-opted-in users, decide what to send each one,
    send it, and return a summary dict.

    Returns:
        {
          "sent": int,
          "skipped": int,
          "errors": int,
          "total_eligible": int,
          "run_at": str (ISO timestamp)
        }
    """
    sent    = 0
    skipped = 0
    errors  = 0

    try:
        # Fetch all users opted in to SMS with a valid phone number
        opted_in = supabase.table("user_profiles") \
            .select(
                "user_id,phone_number,first_name,last_dose_date,"
                "glp1_status,medication_name,goal_weight_lbs,current_weight_lbs"
            ) \
            .eq("sms_opt_in", True) \
            .not_.is_("phone_number", "null") \
            .execute()

        users = opted_in.data or []
        print(f"[SMS_DISPATCH] {len(users)} opted-in users to process")

        for profile in users:
            user_id = profile.get("user_id")
            phone   = profile.get("phone_number")

            if not user_id or not phone:
                skipped += 1
                continue

            try:
                # Skip if already sent something today
                if _already_sent_today(supabase, user_id):
                    skipped += 1
                    continue

                # Decide what (if anything) to send
                alert = _decide_alert(supabase, user_id, profile)
                if alert is None:
                    skipped += 1
                    continue

                message_type, body = alert
                ok = _send(supabase, user_id, phone, message_type, body)
                if ok:
                    sent += 1
                else:
                    errors += 1

            except Exception as e:
                errors += 1
                print(f"[SMS_DISPATCH] Error processing {user_id[:8] if user_id else '?'}: {e}")

    except Exception as e:
        print(f"[SMS_DISPATCH] Fatal: {e}")
        return {
            "sent": sent, "skipped": skipped, "errors": errors,
            "total_eligible": 0,
            "run_at": datetime.now(timezone.utc).isoformat(),
            "fatal_error": str(e),
        }

    return {
        "sent":            sent,
        "skipped":         skipped,
        "errors":          errors,
        "total_eligible":  len(users) if "users" in dir() else 0,
        "run_at":          datetime.now(timezone.utc).isoformat(),
    }
