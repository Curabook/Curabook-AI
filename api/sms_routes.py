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

import os
import re
from flask import Blueprint, request, jsonify

sms_bp = Blueprint("sms", __name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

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

    try:
        client = _twilio()
        result = client.verify.v2.services(_verify_sid()) \
            .verification_checks \
            .create(to=normalized, code=code)

        if result.status == "approved":
            return jsonify({"verified": True})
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

    if not phone:
        return jsonify({"error": "Enter a valid mobile number with country code."}), 400
    if not re.match(r"^\d{4,8}$", code):
        return jsonify({"error": "Enter the 6-digit code from your text."}), 400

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
        supabase.table("user_profiles").upsert({
            "user_id":           user.id,
            "phone_number":      phone,
            "sms_opt_in":        True,
            "sms_opt_in_at":     now,
            "phone_verified":    True,
            "phone_verified_at": now,
        }, on_conflict="user_id").execute()
        return jsonify({"success": True, "phone": _mask_phone(phone)})
    except Exception as e:
        err = str(e)
        print(f"[SMS] opt-in DB error: {err}")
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
