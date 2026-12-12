"""
services/sms_dispatch.py
═══════════════════════════════════════════════════════════════════════════
Proactive SMS Dispatch Engine

Called HOURLY by /api/cron/sms-alerts (Render Cron Job, schedule "0 * * * *",
header X-Cron-Secret). Each run only handles users for whom it is currently
their chosen send time in their own time zone, so every person is texted when
THEY asked to be — not at one fixed hour for everybody.

Per eligible user it:
  1. Checks the user's notification preferences (on/off, hour, time zone,
     which alert types they want)
  2. Computes cliff risk from last_dose_date + medication
  3. Checks protein-log gap and recent lab flags
  4. Picks the single most urgent signal (max ONE text per user per local day)
  5. Adds a tagged link (?s=<code>) so the app knows which text brought them in
  6. Sends via Twilio and writes to sms_log

SMS is not a secure channel, so messages never contain lab values or other
health measurements — only a prompt to open the app.

Alert priority:  cliff (peak/high/entering) > labs > protein > weekly
Type keys used in user_profiles.sms_types:  cliff | labs | protein | weekly

Environment variables:
  TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER
  APP_BASE_URL   (optional, default https://curabook.com)
═══════════════════════════════════════════════════════════════════════════
"""

import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# ── Constants ─────────────────────────────────────────────────────────────────
DEFAULT_HOUR     = 8
DEFAULT_TZ       = "America/New_York"
ALL_TYPES        = ["cliff", "labs", "protein", "weekly"]
SEND_WINDOW_HRS  = 2          # tolerate a late/missed cron tick within this window

_HALF_LIVES = {               # days — mirrors health_routes._HALF_LIVES
    "semaglutide": 7.0,
    "tirzepatide": 5.0,
}

_PHASES = [                   # mirrors health_routes ghrelin phases
    (0,  7,    "active"),
    (7,  14,   "cliff_high"),
    (14, 21,   "cliff_peak"),
    (21, 28,   "cliff_high"),
    (28, 42,   "moderate"),
    (42, 9999, "stable"),
]

_CODE_RE = re.compile(r"\?s=([a-z0-9]+)")


def _phase(days_since: int) -> str:
    for start, end, label in _PHASES:
        if start <= days_since < end:
            return label
    return "stable"


def drug_pct(last_dose: date, medication: str, on_day: date) -> float:
    """Estimated % of drug remaining on `on_day` (exponential decay by half-life)."""
    hl   = _HALF_LIVES.get((medication or "semaglutide").lower(), 7.0)
    days = max((on_day - last_dose).days, 0)
    return round(100 * (0.5 ** (days / hl)), 1)


# ── Time zone helpers ─────────────────────────────────────────────────────────

def _tz(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)


def _local_midnight_utc(tz: ZoneInfo) -> str:
    """ISO timestamp (UTC) of the start of the user's current local day."""
    now_local = datetime.now(tz)
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat()


def _is_send_time(profile: dict) -> bool:
    """True if it is currently the user's chosen send hour (or within the grace window)."""
    pref = profile.get("sms_pref_hour")
    pref = DEFAULT_HOUR if pref is None else int(pref)
    hour = datetime.now(_tz(profile.get("sms_timezone"))).hour
    return pref <= hour < pref + SEND_WINDOW_HRS


def _allowed_types(profile: dict) -> set:
    t = profile.get("sms_types")
    if isinstance(t, list):
        return {x for x in t if x in ALL_TYPES}
    return set(ALL_TYPES)


# ── Twilio ────────────────────────────────────────────────────────────────────

def _get_twilio():
    from twilio.rest import Client
    sid, token = os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN")
    if not sid or not token:
        raise RuntimeError("Twilio credentials not set")
    return Client(sid, token)


def _from_number() -> str:
    n = os.getenv("TWILIO_FROM_NUMBER", "")
    if not n:
        raise RuntimeError("TWILIO_FROM_NUMBER not set")
    return n


def _link(code: str) -> str:
    base = os.getenv("APP_BASE_URL", "https://curabook.com").rstrip("/")
    return f"{base}/app?s={code}"


# ── Log helpers ───────────────────────────────────────────────────────────────

def _already_sent_today(supabase, user_id: str, tz: ZoneInfo) -> bool:
    """True if we already texted this user during their current LOCAL day."""
    try:
        res = supabase.table("sms_log") \
            .select("id") \
            .eq("user_id", user_id) \
            .eq("direction", "outbound") \
            .gte("sent_at", _local_midnight_utc(tz)) \
            .limit(1).execute()
        return bool(res.data)
    except Exception:
        return False


def _log(supabase, user_id: str, sms_type: str, body: str, sid: str = "", code: str = "") -> None:
    try:
        row = {
            "user_id":    user_id,
            "sms_type":   sms_type,
            "body":       body,
            "direction":  "outbound",
            "twilio_sid": sid or "",
        }
        if code:
            row["short_code"] = code
        supabase.table("sms_log").insert(row).execute()
    except Exception as e:
        print(f"[SMS_DISPATCH] sms_log write failed for {user_id[:8]}: {e}")


def _send(supabase, user_id: str, phone: str, message_type: str, body: str) -> bool:
    """Send via Twilio, then log. Returns True only if Twilio accepted the message."""
    try:
        msg = _get_twilio().messages.create(body=body, from_=_from_number(), to=phone)
    except Exception as e:
        print(f"[SMS_DISPATCH] Send failed for {user_id[:8]}: {e}")
        return False
    m = _CODE_RE.search(body)
    _log(supabase, user_id, message_type, body, getattr(msg, "sid", ""), m.group(1) if m else "")
    print(f"[SMS_DISPATCH] Sent {message_type} to {user_id[:8]}…")
    return True


# ── Per-user decision engine ──────────────────────────────────────────────────

def _decide_alert(supabase, user_id: str, profile: dict,
                  today: Optional[date] = None,
                  allowed: Optional[set] = None) -> Optional[tuple]:
    """
    Inspect the user's state and return (sms_type, body) or None.
    `today` is the user's LOCAL date; `allowed` limits which alert kinds may fire.
    """
    tz      = _tz(profile.get("sms_timezone"))
    today   = today or datetime.now(tz).date()
    allowed = set(ALL_TYPES) if allowed is None else allowed

    name        = profile.get("first_name") or "there"
    last_dose   = profile.get("last_dose_date")
    status      = profile.get("glp1_status") or ""
    medication  = profile.get("medication_name") or "semaglutide"
    goal_weight = profile.get("goal_weight_lbs")
    cur_weight  = profile.get("current_weight_lbs")

    code = secrets.token_hex(5)          # 10-char tag for this message's link
    link = _link(code)
    stop = "Reply STOP to opt out."

    protein_target = None
    if goal_weight:
        try:
            protein_target = round(float(goal_weight) * 0.545, 1)
        except (TypeError, ValueError):
            pass

    # 1 ── Cliff alerts (stopped / tapering users with a dose date) ───────────
    if "cliff" in allowed and status in ("stopped", "tapering") and last_dose:
        try:
            ld    = date.fromisoformat(str(last_dose)[:10])
            days  = (today - ld).days
            pct   = drug_pct(ld, medication, today)
            phase = _phase(days)
            ptxt  = f" Aim for {protein_target}g protein today." if protein_target else ""

            if phase == "cliff_peak":
                return ("peak_window", (
                    f"PHI: {name}, day {days} since your last dose. Drug level is about {pct}% "
                    f"and appetite signals peak around now - it's the hardest stretch.{ptxt} "
                    f"Your daily plan: {link} {stop}"))
            if phase == "cliff_high":
                return ("cliff_alert", (
                    f"PHI: {name}, day {days} since your last dose. Drug level is about {pct}%, "
                    f"so rebound risk is elevated.{ptxt} See what changed today: {link} {stop}"))
            if days == 7:
                return ("cliff_alert", (
                    f"PHI: {name}, you're entering your cliff window (day 7). Food noise "
                    f"often rises as the drug clears.{ptxt} Your 7-day outlook: {link} {stop}"))
        except (ValueError, TypeError):
            pass

    # 2 ── Lab flag (no values in the text - SMS is not a secure channel) ─────
    if "labs" in allowed:
        try:
            res = supabase.table("health_markers") \
                .select("marker_name,value,date,created_at") \
                .eq("user_id", user_id) \
                .in_("marker_name", ["HbA1c", "fasting_glucose", "glucose"]) \
                .order("created_at", desc=True).limit(5).execute()
            for lab in (res.data or []):
                try:
                    when = date.fromisoformat(str(lab.get("date") or lab.get("created_at") or "")[:10])
                    val  = float(lab.get("value"))
                except (TypeError, ValueError):
                    continue
                if (today - when).days > 14:
                    continue
                flagged = (lab.get("marker_name") == "HbA1c" and val >= 5.7) or \
                          (lab.get("marker_name") in ("fasting_glucose", "glucose") and val >= 100)
                if flagged:
                    return ("lab_anomaly", (
                        f"PHI: {name}, a recent lab result needs a look. Open Curabook to review "
                        f"it and get questions ready for your doctor: {link} {stop}"))
        except Exception as e:
            print(f"[SMS_DISPATCH] Lab check error for {user_id[:8]}: {e}")

    # 3 ── Protein gap (nothing logged for 2 days) ────────────────────────────
    if "protein" in allowed and protein_target:
        try:
            res = supabase.table("behavioral_logs").select("id") \
                .eq("user_id", user_id).ilike("metric_name", "protein") \
                .gte("date", (today - timedelta(days=2)).isoformat()) \
                .limit(1).execute()
            if not res.data:
                to_go = ""
                try:
                    lbs = round(float(cur_weight) - float(goal_weight), 1)
                    if lbs > 0:
                        to_go = f" You're {lbs} lbs from your goal."
                except (TypeError, ValueError):
                    pass
                return ("protein_gap", (
                    f"PHI: {name}, no protein logged in 2 days. Your muscle-defense target is "
                    f"{protein_target}g/day.{to_go} Log it in 10 seconds: {link} {stop}"))
        except Exception as e:
            print(f"[SMS_DISPATCH] Protein check error for {user_id[:8]}: {e}")

    # 4 ── Sunday check-in ────────────────────────────────────────────────────
    if "weekly" in allowed and today.weekday() == 6:
        return ("weekly_brief", (
            f"PHI weekly check-in, {name}: take a minute to log weight, protein and symptoms "
            f"so your plan stays accurate: {link} {stop}"))

    return None


# ── Main dispatch (called by the hourly cron endpoint) ────────────────────────

def sms_enabled() -> bool:
    """Master switch for text alerts. OFF unless SMS_ALERTS_ENABLED=true in the environment.
    (Signup phone verification uses Twilio Verify and is NOT affected by this switch.)"""
    return os.getenv("SMS_ALERTS_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


def dispatch_alerts(supabase) -> dict:
    """
    Hourly job. For every user whose chosen hour is now, decide today's alert once and deliver it to:
      - the in-app bell        (everyone)
      - browser push           (users who turned it on)
      - text message           (only if SMS_ALERTS_ENABLED=true AND the user opted in with a verified number)
    One alert per user per local day.
    """
    from services.notify import (create_notification, already_notified_today, send_push, clean_body,
                                 push_ready, PUSH_TEXT, TITLES)
    stats = {"bell": 0, "push": 0, "sms": 0, "skipped": 0, "errors": 0}
    use_sms = sms_enabled()
    total = 0
    cols = ("user_id,phone_number,phone_verified,sms_opt_in,push_opt_in,first_name,last_dose_date,glp1_status,"
            "medication_name,goal_weight_lbs,current_weight_lbs,sms_pref_hour,sms_timezone,sms_types")
    try:
        start = 0
        while True:
            res = supabase.table("user_profiles").select(cols).range(start, start + 499).execute()
            rows = res.data or []
            for profile in rows:
                total += 1
                user_id = profile.get("user_id")
                if not user_id:
                    continue
                try:
                    if not _is_send_time(profile):
                        stats["skipped"] += 1
                        continue
                    tz = _tz(profile.get("sms_timezone"))
                    if already_notified_today(supabase, user_id, _local_midnight_utc(tz)):
                        stats["skipped"] += 1
                        continue
                    alert = _decide_alert(supabase, user_id, profile, today=datetime.now(tz).date(),
                                          allowed=_allowed_types(profile))
                    if alert is None:
                        stats["skipped"] += 1
                        continue
                    kind, sms_body = alert
                    if create_notification(supabase, user_id, kind, clean_body(sms_body)):
                        stats["bell"] += 1
                    if profile.get("push_opt_in") and push_ready():
                        n = send_push(supabase, user_id, TITLES.get(kind, "Curabook PHI"),
                                      PUSH_TEXT.get(kind, PUSH_TEXT["daily_plan"]))
                        stats["push"] += 1 if n else 0
                    if (use_sms and profile.get("sms_opt_in") and profile.get("phone_verified")
                            and profile.get("phone_number") and not _already_sent_today(supabase, user_id, tz)):
                        if _send(supabase, user_id, profile["phone_number"], kind, sms_body):
                            stats["sms"] += 1
                        else:
                            stats["errors"] += 1
                except Exception as e:
                    stats["errors"] += 1
                    print(f"[ALERTS] Error for {str(user_id)[:8]}: {e}")
            if len(rows) < 500:
                break
            start += 500
    except Exception as e:
        print(f"[ALERTS] Fatal: {e}")
        return {**stats, "sent": stats["sms"], "total_eligible": total,
                "run_at": datetime.now(timezone.utc).isoformat(), "fatal_error": str(e)}

    # "sent"/"total_eligible" keep the older cron response shape
    return {**stats, "sent": stats["sms"], "total_eligible": total, "sms_enabled": use_sms,
            "run_at": datetime.now(timezone.utc).isoformat()}


# Older name still imported by api/cron_routes.py
dispatch_sms_alerts = dispatch_alerts
