"""
api/sms_routes.py
═══════════════════════════════════════════════════════════════════════════
SMS / Twilio Endpoints

  POST /api/sms/send-otp      — send OTP to a phone number (pre-auth, no JWT)
  POST /api/sms/verify-otp    — verify OTP code (pre-auth, no JWT)
  POST /api/sms/opt-in        — save phone + opt-in for authenticated user
  GET  /api/sms/status        — get SMS opt-in status for authenticated user
  POST /api/sms/opt-out       — opt out of SMS for authenticated user
  POST /api/sms/log           — log an outbound SMS (internal/cron)
  GET  /api/sms/log           — get recent SMS log for authenticated user
  GET/POST /api/sms/preferences — when/what the user wants to be texted about
  POST /api/visit             — record an app visit; returns "since you were last here"

Twilio Verify is used for OTP (not raw SMS) so we never handle raw OTP
generation ourselves — Twilio handles delivery, retry, and expiry.

Environment variables required:
  TWILIO_ACCOUNT_SID   — Twilio account SID
  TWILIO_AUTH_TOKEN    — Twilio auth token
  TWILIO_VERIFY_SID    — Twilio Verify Service SID (e.g. VAxxxxxx)
  TWILIO_FROM_NUMBER   — Twilio phone number for outbound alerts (e.g. +15005550006)

Register in app.py:
  from api.sms_routes import sms_bp
  app.register_blueprint(sms_bp)
═══════════════════════════════════════════════════════════════════════════
"""

import hashlib
import hmac
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, request, jsonify

sms_bp = Blueprint("sms", __name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

# ── Abuse protection for the pre-login OTP endpoints ──────────────────────────
# Every text costs real money and these endpoints need no login, so bots can use
# them to run up the bill (SMS pumping). Limits are in memory: fine for a small
# number of workers, and Twilio Verify adds its own per-number limits on top.

_hits: dict = {}
_hits_lock = threading.Lock()
_day = {"d": "", "n": 0}


def _client_ip() -> str:
    """The address Render's proxy saw. It appends the real client to the END of
    X-Forwarded-For, so the last entry cannot be forged by the caller (the first can)."""
    parts = [p.strip() for p in (request.headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
    return (parts[-1] if parts else (request.remote_addr or "unknown"))[:64]


def _too_many(key: str, limit: int, window: int) -> bool:
    """Count this call; True when the key has gone over `limit` inside `window` seconds."""
    now = time.time()
    with _hits_lock:
        recent = [t for t in _hits.get(key, []) if now - t < window]
        over = len(recent) >= limit
        if not over:
            recent.append(now)
        _hits[key] = recent
        if len(_hits) > 20000:                       # keep memory bounded
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 7200][:5000]:
                _hits.pop(k, None)
    return over


def _daily_cap_reached() -> bool:
    """Hard ceiling on OTP texts per UTC day (env OTP_DAILY_CAP, default 300)."""
    try:
        cap = int(os.getenv("OTP_DAILY_CAP", "300"))
    except ValueError:
        cap = 300
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _hits_lock:
        if _day["d"] != today:
            _day["d"], _day["n"] = today, 0
        if _day["n"] >= cap:
            return True
        _day["n"] += 1
        return False


# A signed receipt that "this phone passed the code check". Lets the server (not the
# browser) mark a number as verified once the account exists.
_PROOF_TTL = 3 * 3600


def _proof_key() -> bytes:
    return (os.getenv("OTP_PROOF_SECRET") or os.getenv("TWILIO_AUTH_TOKEN") or "").encode()


def _make_proof(phone: str) -> str:
    exp = str(int(time.time()) + _PROOF_TTL)
    sig = hmac.new(_proof_key(), f"{phone}|{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _proof_ok(phone: str, proof: str) -> bool:
    try:
        exp, sig = (proof or "").split(".", 1)
        if int(exp) < time.time() or not _proof_key():
            return False
        good = hmac.new(_proof_key(), f"{phone}|{exp}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(good, sig)
    except Exception:
        return False


def _twilio():
    """Lazy-load Twilio client so app starts even if twilio not installed."""
    from twilio.rest import Client
    sid   = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    if not sid or not token:
        raise RuntimeError("TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN not set")
    return Client(sid, token)


def _verify_sid():
    sid = os.getenv("TWILIO_VERIFY_SID")
    if not sid:
        raise RuntimeError("TWILIO_VERIFY_SID not set")
    return sid


def _normalize_phone(raw: str) -> str | None:
    """
    Accept any country in E.164 (+447700900123, +919876543210, +15550001234).
    A bare 10-digit number, or 11 digits starting with 1, is treated as US/Canada
    for backward compatibility. Returns E.164 or None if invalid.
    """
    raw = (raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        # E.164: country code + subscriber number, 8–15 digits total, no leading 0
        if 8 <= len(digits) <= 15 and not digits.startswith("0"):
            # NANP (+1) numbers must be exactly 11 digits
            if digits.startswith("1") and len(digits) != 11:
                return None
            return "+" + digits
        return None
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return None


def _mask_phone(phone: str) -> str:
    """+447700900123 → +44•••••0123 (country code and last 4 digits only)."""
    if not phone or len(phone) < 8:
        return ""
    return phone[:3] + "•" * (len(phone) - 7) + phone[-4:]


def _valid_tz(name: str) -> bool:
    try:
        ZoneInfo(name)
        return bool(name)
    except Exception:
        return False


def _parse_ts(v):
    """Parse a Supabase timestamp string into an aware datetime (or None)."""
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


_ALL_TYPES = ["cliff", "labs", "protein", "weekly"]


def _sms_on() -> bool:
    from services.sms_dispatch import sms_enabled
    return sms_enabled()


def _push_on() -> bool:
    from services.notify import push_ready
    return push_ready()


def _deps():
    from app import supabase
    from services.auth import get_authenticated_user
    return supabase, get_authenticated_user


# ── Send OTP (pre-auth — called before account creation) ─────────────────────

@sms_bp.route("/api/sms/send-otp", methods=["POST"])
def send_otp():
    """
    Send a Twilio Verify OTP to the given phone number.
    Does NOT require authentication — called during signup before the
    Supabase account is created.

    Body: { "phone": "+15550001234" }
    Returns: { "success": true } or { "error": "..." }
    """
    body  = request.get_json(silent=True) or {}
    phone = body.get("phone", "").strip()

    normalized = _normalize_phone(phone)
    if not normalized:
        return jsonify({"error": "Enter a valid mobile number with country code."}), 400

    # Abuse limits: per caller, per number, and a hard daily ceiling
    if _too_many("otp-ip:" + _client_ip(), 10, 3600) or _too_many("otp-ph:" + normalized, 4, 3600):
        return jsonify({"error": "Too many code requests. Please wait a while and try again."}), 429
    if _daily_cap_reached():
        print("[SMS] OTP daily cap reached — blocking new sends")
        return jsonify({"error": "We're getting a lot of sign-ups right now. Please try again later."}), 429

    try:
        client = _twilio()
        client.verify.v2.services(_verify_sid()) \
            .verifications \
            .create(to=normalized, channel="sms")
        return jsonify({"success": True, "phone": normalized})
    except Exception as e:
        err = str(e)
        print(f"[SMS] send-otp error: {err}")
        # Twilio error 60200 = invalid phone number
        if "60200" in err or "Invalid parameter" in err.lower():
            return jsonify({"error": "That number doesn't look valid. Check it and try again."}), 400
        if "60203" in err:
            return jsonify({"error": "Max OTP attempts reached. Please wait a few minutes."}), 429
        return jsonify({"error": "Could not send verification code. Please try again."}), 500


# ── Verify OTP (pre-auth) ─────────────────────────────────────────────────────

@sms_bp.route("/api/sms/verify-otp", methods=["POST"])
def verify_otp():
    """
    Check the OTP code the user entered.
    Does NOT require authentication.

    Body: { "phone": "+15550001234", "code": "123456" }
    Returns: { "verified": true } or { "verified": false, "error": "..." }
    """
    body  = request.get_json(silent=True) or {}
    phone = body.get("phone", "").strip()
    code  = body.get("code",  "").strip()

    normalized = _normalize_phone(phone)
    if not normalized:
        return jsonify({"verified": False, "error": "Invalid phone number."}), 400
    if not code or not re.match(r"^\d{4,8}$", code):
        return jsonify({"verified": False, "error": "Enter the 6-digit code from your text."}), 400

    if _too_many("chk-ip:" + _client_ip(), 30, 3600) or _too_many("chk-ph:" + normalized, 10, 3600):
        return jsonify({"verified": False, "error": "Too many attempts. Please wait a while and try again."}), 429

    try:
        client = _twilio()
        result = client.verify.v2.services(_verify_sid()) \
            .verification_checks \
            .create(to=normalized, code=code)

        if result.status == "approved":
            return jsonify({"verified": True, "proof": _make_proof(normalized)})
        else:
            return jsonify({"verified": False, "error": "Incorrect code. Please try again."}), 400

    except Exception as e:
        err = str(e)
        print(f"[SMS] verify-otp error: {err}")
        if "60202" in err:
            return jsonify({"verified": False, "error": "Too many attempts. Request a new code."}), 429
        if "60200" in err:
            return jsonify({"verified": False, "error": "Verification expired. Request a new code."}), 400
        return jsonify({"verified": False, "error": "Verification failed. Please try again."}), 500


# ── Opt-in (post-auth — save verified phone to user_profiles) ────────────────

@sms_bp.route("/api/sms/opt-in", methods=["POST"])
def sms_opt_in():
    """
    Verify an OTP and, if correct, save the phone number + opt the user in.
    Requires authentication. Used by Google sign-up (onboarding) and by existing
    users turning on alerts — a number can never be saved without proving ownership.

    Body: { "phone_number": "+447700900123", "code": "123456" }
    """
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    body  = request.get_json(silent=True) or {}
    phone = _normalize_phone(body.get("phone_number", ""))
    code  = (body.get("code") or "").strip()
    tzname = (body.get("timezone") or "").strip()

    if not phone:
        return jsonify({"error": "Enter a valid mobile number with country code."}), 400
    if not re.match(r"^\d{4,8}$", code):
        return jsonify({"error": "Enter the 6-digit code from your text."}), 400
    if _too_many("optin-u:" + str(user.id), 15, 3600):
        return jsonify({"error": "Too many attempts. Please wait a while and try again."}), 429

    try:
        check = _twilio().verify.v2.services(_verify_sid()) \
            .verification_checks.create(to=phone, code=code)
    except Exception as e:
        err = str(e)
        print(f"[SMS] opt-in verify error: {err}")
        if "60202" in err:
            return jsonify({"error": "Too many attempts. Request a new code."}), 429
        return jsonify({"error": "Verification failed. Request a new code and try again."}), 400
    if check.status != "approved":
        return jsonify({"error": "Incorrect code. Please try again."}), 400

    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        row = {
            "user_id":           user.id,
            "phone_number":      phone,
            "sms_opt_in":        True,
            "sms_opt_in_at":     now,
            "phone_verified":    True,
            "phone_verified_at": now,
        }
        if _valid_tz(tzname):
            row["sms_timezone"] = tzname
        supabase.table("user_profiles").upsert(row, on_conflict="user_id").execute()
        return jsonify({"success": True, "phone": _mask_phone(phone)})
    except Exception as e:
        err = str(e)
        print(f"[SMS] opt-in DB error: {err}")
        if "idx_user_profiles_phone" in err or "duplicate key" in err.lower():
            return jsonify({"error": "That number is already linked to another account."}), 409
        return jsonify({"error": "Could not save your number. Please try again."}), 500


# ── Confirm a phone that was verified before the account existed ─────────────

@sms_bp.route("/api/sms/confirm-phone", methods=["POST"])
def confirm_phone():
    """
    Email sign-up verifies the number BEFORE the account exists. Once the user is
    signed in, the browser hands back the signed receipt from verify-otp and the
    server saves the number as verified. The browser can no longer claim it itself.

    Body: { "phone": "+15550001234", "proof": "<from verify-otp>", "timezone": "Asia/Kolkata" }
    """
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    body  = request.get_json(silent=True) or {}
    phone = _normalize_phone(body.get("phone", ""))
    if not phone or not _proof_ok(phone, str(body.get("proof") or "")):
        return jsonify({"error": "Verification expired. Please verify your number again."}), 400
    tzname = (body.get("timezone") or "").strip()
    now = datetime.now(timezone.utc).isoformat()
    row = {"user_id": user.id, "phone_number": phone, "sms_opt_in": True, "sms_opt_in_at": now,
           "phone_verified": True, "phone_verified_at": now}
    if _valid_tz(tzname):
        row["sms_timezone"] = tzname
    try:
        supabase.table("user_profiles").upsert(row, on_conflict="user_id").execute()
        return jsonify({"success": True, "phone": _mask_phone(phone)})
    except Exception as e:
        err = str(e)
        print(f"[SMS] confirm-phone DB error: {err}")
        if "idx_user_profiles_phone" in err or "duplicate key" in err.lower():
            return jsonify({"error": "That number is already linked to another account."}), 409
        return jsonify({"error": "Could not save your number. Please try again."}), 500


# ── Status ────────────────────────────────────────────────────────────────────

@sms_bp.route("/api/sms/status", methods=["GET"])
def sms_status():
    """Return the user's SMS opt-in status and masked phone number."""
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        res = supabase.table("user_profiles") \
            .select("phone_number,sms_opt_in,sms_opt_in_at") \
            .eq("user_id", user.id) \
            .limit(1).execute()

        if not res.data:
            return jsonify({"opted_in": False, "phone": None})

        row   = res.data[0]
        phone = row.get("phone_number") or ""
        masked = _mask_phone(phone) or None

        return jsonify({
            "opted_in":    bool(row.get("sms_opt_in")),
            "phone":       masked,
            "opted_in_at": row.get("sms_opt_in_at"),
        })
    except Exception as e:
        print(f"[SMS] status error: {e}")
        return jsonify({"opted_in": False, "phone": None})


# ── Opt-out ───────────────────────────────────────────────────────────────────

@sms_bp.route("/api/sms/opt-out", methods=["POST"])
def sms_opt_out():
    """Remove phone number and opt the user out of SMS alerts."""
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        supabase.table("user_profiles").update({
            "sms_opt_in":   False,
            "phone_number": None,
        }).eq("user_id", user.id).execute()
        return jsonify({"success": True})
    except Exception as e:
        print(f"[SMS] opt-out error: {e}")
        return jsonify({"error": "Could not update preferences."}), 500


# ── Log outbound SMS (internal / cron) ───────────────────────────────────────

@sms_bp.route("/api/sms/log", methods=["POST"])
def log_sms():
    """
    Log an outbound SMS sent by the cron/intelligence engine.
    Requires authentication.

    Body: { "message_type": "cliff_alert", "message_body": "...", "status": "sent" }
    """
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    body = request.get_json(silent=True) or {}
    try:
        supabase.table("sms_log").insert({
            "user_id":   user.id,
            "sms_type":  body.get("sms_type") or body.get("message_type", "unknown"),
            "body":      body.get("body") or body.get("message_body", ""),
            "direction": body.get("direction", "outbound"),
        }).execute()
        return jsonify({"success": True})
    except Exception as e:
        print(f"[SMS] log error: {e}")
        return jsonify({"error": "Log failed."}), 500


# ── Get SMS log ───────────────────────────────────────────────────────────────

@sms_bp.route("/api/sms/log", methods=["GET"])
def get_sms_log():
    """Return recent SMS log for the authenticated user."""
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        res = supabase.table("sms_log") \
            .select("sms_type,body,direction,sent_at") \
            .eq("user_id", user.id) \
            .order("sent_at", desc=True) \
            .limit(20).execute()
        return jsonify({"messages": res.data or []})
    except Exception as e:
        print(f"[SMS] get-log error: {e}")
        return jsonify({"messages": []})


# ── Notification preferences ──────────────────────────────────────────────────

@sms_bp.route("/api/sms/preferences", methods=["GET"])
def get_preferences():
    """Current notification settings for the signed-in user."""
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    try:
        res = supabase.table("user_profiles") \
            .select("phone_number,sms_opt_in,phone_verified,sms_pref_hour,sms_timezone,sms_types,push_opt_in") \
            .eq("user_id", user.id).limit(1).execute()
        row = (res.data or [{}])[0]
    except Exception as e:
        print(f"[SMS] prefs read error: {e}")
        row = {}
    types = row.get("sms_types")
    return jsonify({
        "has_phone":  bool(row.get("phone_number")),
        "verified":   bool(row.get("phone_verified")),
        "enabled":    bool(row.get("sms_opt_in")),
        "phone":      _mask_phone(row.get("phone_number") or "") or None,
        "hour":       8 if row.get("sms_pref_hour") is None else row.get("sms_pref_hour"),
        "timezone":   row.get("sms_timezone") or "",
        "types":      types if isinstance(types, list) else _ALL_TYPES,
        "sms_available":  _sms_on(),
        "push_available": _push_on(),
        "push_on":        bool(row.get("push_opt_in")),
    })


@sms_bp.route("/api/sms/preferences", methods=["POST"])
def save_preferences():
    """
    Update any subset of: enabled (bool), hour (0-23), timezone (IANA name),
    types (list of cliff|labs|protein|weekly). Turning alerts back on requires
    a number that was already verified by code.
    """
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    body, update = (request.get_json(silent=True) or {}), {}

    if "hour" in body:
        try:
            hour = int(body["hour"])
        except (TypeError, ValueError):
            return jsonify({"error": "Pick a valid time."}), 400
        if not 0 <= hour <= 23:
            return jsonify({"error": "Pick a valid time."}), 400
        update["sms_pref_hour"] = hour

    if "timezone" in body:
        if not _valid_tz((body.get("timezone") or "").strip()):
            return jsonify({"error": "Unknown time zone."}), 400
        update["sms_timezone"] = body["timezone"].strip()

    if "types" in body:
        t = body.get("types")
        if not isinstance(t, list) or any(x not in _ALL_TYPES for x in t):
            return jsonify({"error": "Invalid alert types."}), 400
        update["sms_types"] = sorted(set(t), key=_ALL_TYPES.index)

    if "enabled" in body:
        enabled = bool(body["enabled"])
        if enabled:
            res = supabase.table("user_profiles").select("phone_number,phone_verified") \
                .eq("user_id", user.id).limit(1).execute()
            row = (res.data or [{}])[0]
            if not (row.get("phone_number") and row.get("phone_verified")):
                return jsonify({"error": "Verify your mobile number first."}), 400
        update["sms_opt_in"] = enabled

    if not update:
        return jsonify({"error": "Nothing to update."}), 400
    try:
        supabase.table("user_profiles").update(update).eq("user_id", user.id).execute()
        return jsonify({"success": True})
    except Exception as e:
        print(f"[SMS] prefs save error: {e}")
        return jsonify({"error": "Could not save your settings."}), 500


# ── Smart landing: record a visit, report what changed since the last one ─────

@sms_bp.route("/api/visit", methods=["POST"])
def record_visit():
    """
    Called once when the app opens. Stores last_seen_at and returns what changed
    since the user's previous visit, so the home screen can lead with it.

    Body (optional): { "code": "<10-char tag from the SMS link>" }
    A visit within 30 minutes of the last one is treated as the same session, so
    refreshing the page never erases the "since you were last here" window.
    """
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    body = request.get_json(silent=True) or {}
    code = re.sub(r"[^a-z0-9]", "", str(body.get("code") or "").lower())[:16]
    now  = datetime.now(timezone.utc)

    try:
        res = supabase.table("user_profiles") \
            .select("last_seen_at,prev_seen_at,last_dose_date,medication_name,glp1_status") \
            .eq("user_id", user.id).limit(1).execute()
    except Exception as e:
        print(f"[VISIT] read error: {e}")
        return jsonify({"returning": False})
    if not res.data:
        return jsonify({"returning": False})

    row  = res.data[0]
    last = _parse_ts(row.get("last_seen_at"))
    if last is None:
        prev = None
    elif now - last > timedelta(minutes=30):
        prev = last
    else:
        prev = _parse_ts(row.get("prev_seen_at"))

    try:
        supabase.table("user_profiles").update({
            "last_seen_at": now.isoformat(),
            "prev_seen_at": prev.isoformat() if prev else None,
        }).eq("user_id", user.id).execute()
    except Exception as e:
        print(f"[VISIT] write error: {e}")

    out = {"returning": prev is not None, "from_sms": None}

    # Which text brought them here? Mark it clicked.
    if code:
        try:
            m = supabase.table("sms_log").select("id,sms_type") \
                .eq("user_id", user.id).eq("short_code", code).limit(1).execute()
            if m.data:
                out["from_sms"] = m.data[0].get("sms_type")
                supabase.table("sms_log").update({"clicked_at": now.isoformat()}) \
                    .eq("id", m.data[0]["id"]).execute()
        except Exception as e:
            print(f"[VISIT] click tag error: {e}")

    if prev is None:
        return jsonify(out)

    away = now - prev
    out["hours_away"] = int(away.total_seconds() // 3600)
    out["days_away"]  = away.days

    # Drug level then vs now (only for users with a dose date)
    try:
        from datetime import date as _date
        from services.sms_dispatch import drug_pct
        if row.get("last_dose_date") and row.get("glp1_status") in ("stopped", "tapering"):
            ld = _date.fromisoformat(str(row["last_dose_date"])[:10])
            out["drug_then"]  = drug_pct(ld, row.get("medication_name"), prev.date())
            out["drug_now"]   = drug_pct(ld, row.get("medication_name"), now.date())
            out["days_since"] = (now.date() - ld).days
    except Exception as e:
        print(f"[VISIT] drug calc error: {e}")

    # How much did they log since last visit?
    try:
        lg = supabase.table("behavioral_logs").select("id") \
            .eq("user_id", user.id).gte("created_at", prev.isoformat()).limit(50).execute()
        out["logs_since"] = len(lg.data or [])
    except Exception:
        out["logs_since"] = 0

    return jsonify(out)


# ══════════════════════════════════════════════════════════════════════════════
# PREVIEW + TEST TEXT — lets a user (and you) see exactly what an alert looks like
# ══════════════════════════════════════════════════════════════════════════════

_test_hits: dict = {}   # user_id -> [timestamps]   (max 3 test texts / hour)

_PROFILE_COLS = ("user_id,phone_number,phone_verified,first_name,last_dose_date,glp1_status,medication_name,"
                 "goal_weight_lbs,current_weight_lbs,sms_timezone,sms_types")


def _build_preview(supabase, user_id: str):
    """Return (profile, sms_type, body, is_sample). Ignores the once-a-day and time-of-day limits."""
    from services.sms_dispatch import _decide_alert, _link
    import secrets
    res = supabase.table("user_profiles").select(_PROFILE_COLS).eq("user_id", user_id).limit(1).execute()
    profile = (res.data or [None])[0]
    if not profile:
        return None, None, None, False
    alert = _decide_alert(supabase, user_id, profile)
    if alert:
        return profile, alert[0], alert[1], False
    name = profile.get("first_name") or "there"
    sample = (f"PHI: {name}, your daily plan is ready - today's protein, drug-level and cliff check in one place: "
              f"{_link(secrets.token_hex(5))} Reply STOP to opt out.")
    return profile, "daily_plan", sample, True


@sms_bp.route("/api/sms/preview", methods=["POST"])
def sms_preview():
    """Shows the text PHI would send you right now. Sends nothing."""
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    try:
        _, sms_type, body, is_sample = _build_preview(supabase, user.id)
    except Exception as e:
        print(f"[SMS] preview error: {e}")
        return jsonify({"error": "Could not build a preview right now."}), 500
    if not body:
        return jsonify({"error": "Complete your profile first."}), 400
    return jsonify({"type": sms_type, "body": body, "sample": is_sample,
                    "length": len(body), "segments": 1 if len(body) <= 160 else -(-len(body) // 153)})


def _friendly_twilio_error(e: Exception) -> str:
    code = getattr(e, "code", None)
    msg = str(e)
    if "TWILIO_FROM_NUMBER not set" in msg:
        return "Texting isn't switched on yet: the sender number isn't set on the server."
    if code == 30034 or "30034" in msg:
        return "US carriers haven't approved Curabook's number yet (registration pending). Texts will work once it's approved."
    if code == 21408 or "21408" in msg:
        return "Texting to this country isn't enabled on the Twilio account yet (Messaging → Geo permissions)."
    if code == 21608 or "21608" in msg:
        return "The Twilio account is still a trial account, which can only text verified numbers. Upgrade the account."
    if code in (21211, 21614) or "21211" in msg or "21614" in msg:
        return "That number can't receive texts. Check it in Notification settings."
    if code == 21610 or "21610" in msg:
        return "This number replied STOP earlier. Reply START to the Curabook number to turn texts back on."
    return "The text could not be sent. Please try again later."


@sms_bp.route("/api/sms/test", methods=["POST"])
def sms_test():
    """Sends the user a real text of their current alert to their verified number (3 per hour)."""
    import time
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    if not _sms_on():
        return jsonify({"sent": False, "error": "Text alerts are switched off for now. Alerts arrive in the app and as notifications."})

    now = time.time()
    hits = [t for t in _test_hits.get(user.id, []) if now - t < 3600]
    if len(hits) >= 3:
        return jsonify({"sent": False, "error": "You've sent a few test texts already. Try again in an hour."}), 429
    hits.append(now)
    _test_hits[user.id] = hits

    try:
        profile, _t, body, _s = _build_preview(supabase, user.id)
    except Exception as e:
        print(f"[SMS] test build error: {e}")
        return jsonify({"sent": False, "error": "Could not build the text right now."}), 500
    if not profile or not profile.get("phone_number") or not profile.get("phone_verified"):
        return jsonify({"sent": False, "error": "Add and verify your mobile number first."}), 400

    try:
        from services.sms_dispatch import _get_twilio, _from_number
        msg = _get_twilio().messages.create(body="[Test] " + body, from_=_from_number(), to=profile["phone_number"])
    except Exception as e:
        print(f"[SMS] test send failed for {user.id[:8]}: {e}")
        return jsonify({"sent": False, "error": _friendly_twilio_error(e)})
    # Deliberately NOT written to sms_log: a test must not use up today's real alert.
    return jsonify({"sent": True, "to": _mask_phone(profile["phone_number"]), "sid": getattr(msg, "sid", "")})


# ══════════════════════════════════════════════════════════════════════════════
# NOTIFICATION BELL + BROWSER PUSH
# ══════════════════════════════════════════════════════════════════════════════

_push_test_hits: dict = {}


@sms_bp.route("/api/push/key", methods=["GET"])
def push_key():
    """Public: the key the browser needs to subscribe. available=false until VAPID keys are set."""
    import os
    return jsonify({"available": _push_on(), "key": os.getenv("VAPID_PUBLIC_KEY") if _push_on() else None})


@sms_bp.route("/api/push/subscribe", methods=["POST"])
def push_subscribe():
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    if not _push_on():
        return jsonify({"error": "Notifications aren't switched on on the server yet."}), 503
    b = request.get_json(silent=True) or {}
    sub = b.get("subscription") or {}
    keys = sub.get("keys") or {}
    endpoint, p256dh, auth = sub.get("endpoint", ""), keys.get("p256dh", ""), keys.get("auth", "")
    if not (endpoint.startswith("https://") and p256dh and auth and len(endpoint) < 1000):
        return jsonify({"error": "That notification subscription isn't valid."}), 400
    try:
        supabase.table("push_subscriptions").upsert({
            "user_id": user.id, "endpoint": endpoint, "p256dh": p256dh, "auth": auth,
            "user_agent": (request.headers.get("User-Agent") or "")[:200],
        }, on_conflict="endpoint").execute()
        # keep at most 5 devices per user (newest win)
        rows = (supabase.table("push_subscriptions").select("id").eq("user_id", user.id)
                .order("created_at", desc=True).execute().data or [])
        for r in rows[5:]:
            supabase.table("push_subscriptions").delete().eq("id", r["id"]).execute()
        supabase.table("user_profiles").update({"push_opt_in": True}).eq("user_id", user.id).execute()
        return jsonify({"success": True})
    except Exception as e:
        print(f"[PUSH] subscribe error: {e}")
        return jsonify({"error": "Could not save your notification settings."}), 500


@sms_bp.route("/api/push/unsubscribe", methods=["POST"])
def push_unsubscribe():
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    endpoint = (request.get_json(silent=True) or {}).get("endpoint")
    try:
        q = supabase.table("push_subscriptions").delete().eq("user_id", user.id)
        (q.eq("endpoint", endpoint) if endpoint else q).execute()
        left = supabase.table("push_subscriptions").select("id").eq("user_id", user.id).limit(1).execute().data
        if not left:
            supabase.table("user_profiles").update({"push_opt_in": False}).eq("user_id", user.id).execute()
        return jsonify({"success": True})
    except Exception as e:
        print(f"[PUSH] unsubscribe error: {e}")
        return jsonify({"error": "Could not update your notification settings."}), 500


@sms_bp.route("/api/push/test", methods=["POST"])
def push_test():
    import time
    from services.notify import send_push
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    now = time.time()
    hits = [t for t in _push_test_hits.get(user.id, []) if now - t < 3600]
    if len(hits) >= 5:
        return jsonify({"sent": 0, "error": "You've sent a few test notifications already. Try again in an hour."}), 429
    hits.append(now)
    _push_test_hits[user.id] = hits
    n = send_push(supabase, user.id, "Curabook PHI", "Notifications are working. You're all set.", tag="phi-test")
    if not n:
        return jsonify({"sent": 0, "error": "No device accepted the notification. Turn notifications off and on again."})
    return jsonify({"sent": n})


@sms_bp.route("/api/notifications", methods=["GET"])
def list_notifications():
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    try:
        limit = max(1, min(int(request.args.get("limit", 30)), 50))
    except ValueError:
        limit = 30
    try:
        rows = (supabase.table("notifications").select("id,kind,title,body,url,created_at,read_at")
                .eq("user_id", user.id).order("created_at", desc=True).limit(limit).execute().data or [])
        unread = (supabase.table("notifications").select("id").eq("user_id", user.id)
                  .is_("read_at", "null").limit(100).execute().data or [])
        return jsonify({"notifications": rows, "unread": len(unread)})
    except Exception as e:
        print(f"[NOTIFY] list error: {e}")
        return jsonify({"notifications": [], "unread": 0})


@sms_bp.route("/api/notifications/read", methods=["POST"])
def mark_notifications_read():
    from datetime import datetime, timezone
    supabase, get_user = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    ids = (request.get_json(silent=True) or {}).get("ids")
    now = datetime.now(timezone.utc).isoformat()
    try:
        q = supabase.table("notifications").update({"read_at": now}).eq("user_id", user.id).is_("read_at", "null")
        if isinstance(ids, list) and ids:
            q = q.in_("id", [int(i) for i in ids[:100]])
        q.execute()
        return jsonify({"success": True})
    except Exception as e:
        print(f"[NOTIFY] mark-read error: {e}")
        return jsonify({"error": "Could not update notifications."}), 500
