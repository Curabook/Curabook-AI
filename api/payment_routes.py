"""
api/payment_routes.py — PayPal Subscriptions Payment System
═══════════════════════════════════════════════════════════════════════════
Migrated from Razorpay → PayPal Subscriptions API.

PRICING:
  Free            — $0, limited        (plan key: "free")
                    3 lifetime lab report uploads, 15 chats/day
  Shield Monthly  — $24.99/mo          (plan key: "monthly")
  Shield Annual   — $249/yr ($20.75/mo — 2 months free)  (plan key: "annual")
  Partner code    — $20 off first year / $10 off first month (dietitian codes, e.g. SARAH20)
  Shield (admin)  — founder/admin-granted, full access (plan key: "pro")

HOW PAYPAL SUBSCRIPTIONS WORK:
  1. Frontend calls POST /api/payment/paypal/create-subscription
     → Backend creates subscription via PayPal API
     → Returns { subscription_id, approve_url }
  2. Frontend redirects user to approve_url (PayPal hosted checkout)
  3. User approves → PayPal redirects to FRONTEND_URL/payment/success
     with ?subscription_id=xxx
  4. Frontend calls POST /api/payment/paypal/capture with { subscription_id, plan }
     → Backend verifies subscription ACTIVE via PayPal API
     → Upgrades user plan in DB
  5. PayPal sends webhook events for renewals / cancellations
     → POST /api/payment/paypal/webhook

REQUIRED ENV VARS:
  PAYPAL_CLIENT_ID          — from PayPal Developer dashboard
  PAYPAL_CLIENT_SECRET      — from PayPal Developer dashboard
  PAYPAL_WEBHOOK_ID         — from PayPal Developer dashboard
  PAYPAL_PLAN_MONTHLY_ID    — Billing Plan ID P-xxx for $24.99/mo
  PAYPAL_PLAN_ANNUAL_ID     — Billing Plan ID P-xxx for $249/yr
  PAYPAL_PLAN_MONTHLY_CODE_ID — Plan: first month $14.99, then $24.99/mo   (partner code)
  PAYPAL_PLAN_ANNUAL_CODE_ID  — Plan: first year $229, then $249/yr        (partner code)
                              (create all four with scripts/create_paypal_plans.py)
  PAYPAL_ENV                — "sandbox" (default) or "live"
  FRONTEND_URL              — e.g. https://curabook.com
  ADMIN_SECRET              — for admin endpoints

DB MIGRATION NOTE:
  Run /api/payment/setup-tables once after deploying — adds
  paypal_subscription_id column to user_profiles.
═══════════════════════════════════════════════════════════════════════════
"""

import os
import json
import logging
import requests
from datetime import datetime, timezone, timedelta
from flask import Blueprint, request, jsonify

payment_bp = Blueprint("payment", __name__)
logger = logging.getLogger("phi.payment")

# ── Env vars ──────────────────────────────────────────────────────────────────
PAYPAL_CLIENT_ID        = os.getenv("PAYPAL_CLIENT_ID", "")
PAYPAL_CLIENT_SECRET    = os.getenv("PAYPAL_CLIENT_SECRET", "")
PAYPAL_WEBHOOK_ID       = os.getenv("PAYPAL_WEBHOOK_ID", "")
PAYPAL_PLAN_MONTHLY_ID  = os.getenv("PAYPAL_PLAN_MONTHLY_ID", "")
PAYPAL_PLAN_ANNUAL_ID   = os.getenv("PAYPAL_PLAN_ANNUAL_ID", "")
PAYPAL_PLAN_MONTHLY_CODE_ID = os.getenv("PAYPAL_PLAN_MONTHLY_CODE_ID", "")
PAYPAL_PLAN_ANNUAL_CODE_ID  = os.getenv("PAYPAL_PLAN_ANNUAL_CODE_ID", "")
PAYPAL_ENV              = os.getenv("PAYPAL_ENV", "sandbox")   # "sandbox" | "live"
FRONTEND_URL            = os.getenv("FRONTEND_URL", "https://curabook.com")
ADMIN_SECRET            = os.getenv("ADMIN_SECRET", "")
CRON_SECRET             = os.getenv("CRON_SECRET", "")
FREE_REPORT_LIMIT       = 3

_PAYPAL_BASE = (
    "https://api-m.sandbox.paypal.com"
    if PAYPAL_ENV == "sandbox"
    else "https://api-m.paypal.com"
)

# ── Plan config ───────────────────────────────────────────────────────────────
PLAN_PRICING = {
    "monthly":  {
        "amount":        24.99,
        "currency":      "USD",
        "description":   "Curabook PHI Shield — $24.99/mo",
        "interval_days": 31,
        "paypal_plan":   PAYPAL_PLAN_MONTHLY_ID,
    },
    "annual":   {
        "amount":        249.00,
        "currency":      "USD",
        "description":   "Curabook PHI Shield — $249/yr (2 months free)",
        "interval_days": 365,
        "paypal_plan":   PAYPAL_PLAN_ANNUAL_ID,
    },
}

PLAN_DISPLAY = {
    "free":      "PHI Free",
    "monthly":   "Shield Monthly",
    "annual":    "Shield Annual",
    "pro":       "Shield",
}

_PRO_PLANS = {"monthly", "annual", "pro"}

# Partner (dietitian) code: fixed dollar discount on the FIRST payment only.
PARTNER_DISCOUNT = {"monthly": 10.00, "annual": 20.00}
PARTNER_PAYPAL_PLAN = {
    "monthly": PAYPAL_PLAN_MONTHLY_CODE_ID,
    "annual":  PAYPAL_PLAN_ANNUAL_CODE_ID,
}

# One-time PA Appeal purchase
PA_APPEAL_PRICE = 79.00  # USD per appeal packet
PA_APPEAL_CURRENCY = "USD"


# ── Shared helpers ────────────────────────────────────────────────────────────

def _deps():
    from app import supabase
    from services.auth import get_authenticated_user
    from services.compliance import audit_log
    return supabase, get_authenticated_user, audit_log


def _is_pro(plan: str) -> bool:
    return (plan or "").lower() in _PRO_PLANS


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── PayPal API ────────────────────────────────────────────────────────────────

def _paypal_access_token() -> str:
    """OAuth2 client credentials token. Valid ~9 hours."""
    if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
        raise RuntimeError("PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET must be set in .env")
    resp = requests.post(
        f"{_PAYPAL_BASE}/v1/oauth2/token",
        headers={"Accept": "application/json"},
        data={"grant_type": "client_credentials"},
        auth=(PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def _paypal_headers() -> dict:
    return {
        "Content-Type":  "application/json",
        "Authorization": f"Bearer {_paypal_access_token()}",
    }


def _paypal_get_subscription(subscription_id: str) -> dict:
    resp = requests.get(
        f"{_PAYPAL_BASE}/v1/billing/subscriptions/{subscription_id}",
        headers=_paypal_headers(),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def _paypal_cancel_subscription(subscription_id: str, reason: str = "User requested cancellation") -> bool:
    try:
        resp = requests.post(
            f"{_PAYPAL_BASE}/v1/billing/subscriptions/{subscription_id}/cancel",
            headers=_paypal_headers(),
            json={"reason": reason},
            timeout=10,
        )
        return resp.status_code == 204
    except Exception as e:
        logger.warning(f"[PAY] PayPal cancel API call failed (non-fatal): {e}")
        return False


def _paypal_verify_webhook(headers: dict, body: bytes) -> bool:
    """
    Verify PayPal webhook using PayPal's own verification API.
    PayPal does not use HMAC — it uses a cert-based system verified server-side.
    """
    if not PAYPAL_WEBHOOK_ID:
        logger.error("[PAY] PAYPAL_WEBHOOK_ID not set — cannot verify webhook")
        return False
    try:
        payload = {
            "auth_algo":         headers.get("PAYPAL-AUTH-ALGO", ""),
            "cert_url":          headers.get("PAYPAL-CERT-URL", ""),
            "transmission_id":   headers.get("PAYPAL-TRANSMISSION-ID", ""),
            "transmission_sig":  headers.get("PAYPAL-TRANSMISSION-SIG", ""),
            "transmission_time": headers.get("PAYPAL-TRANSMISSION-TIME", ""),
            "webhook_id":        PAYPAL_WEBHOOK_ID,
            "webhook_event":     json.loads(body),
        }
        resp = requests.post(
            f"{_PAYPAL_BASE}/v1/notifications/verify-webhook-signature",
            headers=_paypal_headers(),
            json=payload,
            timeout=10,
        )
        return resp.json().get("verification_status") == "SUCCESS"
    except Exception as e:
        logger.error(f"[PAY] Webhook verification error: {e}")
        return False


# ── DB helpers ────────────────────────────────────────────────────────────────

def _activate_pro(supabase, user_id: str, plan: str, subscription_id: str = "") -> None:
    now             = datetime.now(timezone.utc)
    normalized_plan = plan if plan in _PRO_PLANS else "monthly"
    interval_days   = PLAN_PRICING.get(normalized_plan, {}).get("interval_days", 31)
    end_date        = (now + timedelta(days=interval_days)).isoformat()

    update_data = {
        "user_id":               user_id,
        "plan":                  normalized_plan,
        "reports_remaining":     9999,
        "subscription_end_date": end_date,
        "cancel_at_period_end":  False,
        "updated_at":            now.isoformat(),
    }
    if subscription_id:
        update_data["paypal_subscription_id"] = subscription_id

    supabase.table("user_profiles").upsert(update_data, on_conflict="user_id").execute()
    logger.info(f"[PAY] Activated {normalized_plan} for {user_id[:8]}, ends {end_date[:10]}")
    _mark_partner_paid(supabase, user_id, normalized_plan)


def _downgrade_to_free(supabase, user_id: str) -> None:
    supabase.table("user_profiles").upsert({
        "user_id":               user_id,
        "plan":                  "free",
        "reports_remaining":     FREE_REPORT_LIMIT,
        "paypal_subscription_id": None,
        "subscription_end_date": None,
        "cancel_at_period_end":  False,
        "updated_at":            _now_iso(),
    }, on_conflict="user_id").execute()
    logger.info(f"[PAY] Downgraded to free: {user_id[:8]}")


def _paid_time_left(supabase, user_id: str) -> bool:
    """True when the user's paid period has not ended yet."""
    try:
        res = (supabase.table("user_profiles").select("subscription_end_date")
               .eq("user_id", user_id).limit(1).execute())
        end = ((res.data or [{}])[0].get("subscription_end_date") or "")
        if not end:
            return False
        dt = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt > datetime.now(timezone.utc)
    except Exception:
        return False


def sweep_expired_plans(supabase, grace_days: int = 3) -> int:
    """
    Move people to free once their paid period is over. Runs from the hourly cron.
    Only touches (a) people who cancelled and (b) plans with no PayPal subscription
    behind them (manual grants). An active PayPal subscriber is never downgraded here,
    even if a renewal webhook was late; PayPal's own events handle those.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=grace_days)).isoformat()
    n = 0
    try:
        res = (supabase.table("user_profiles")
               .select("user_id,plan,paypal_subscription_id,cancel_at_period_end,subscription_end_date")
               .neq("plan", "free").lt("subscription_end_date", cutoff).limit(500).execute())
        for r in (res.data or []):
            if r.get("cancel_at_period_end") or not r.get("paypal_subscription_id"):
                _downgrade_to_free(supabase, r["user_id"])
                _log_payment_event(supabase, r["user_id"], "PLAN_EXPIRED", f"was:{r.get('plan')}")
                n += 1
    except Exception as e:
        logger.warning(f"[PAY] expiry sweep failed: {e}")
    return n


def _user_id_from_subscription(supabase, subscription_id: str) -> str:
    try:
        res = (supabase.table("user_profiles")
               .select("user_id")
               .eq("paypal_subscription_id", subscription_id)
               .limit(1)
               .execute())
        if res.data:
            return res.data[0]["user_id"]
    except Exception:
        pass
    return ""


def _log_payment_event(supabase, user_id: str, event: str, detail: str) -> None:
    try:
        supabase.table("audit_logs").insert({
            "user_id":    user_id,
            "action":     f"PAYMENT_{event}",
            "detail":     detail[:1000],
            "category":   "PAYMENT",
            "created_at": _now_iso(),
        }).execute()
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════════════════════
# CONFIG
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/config", methods=["GET"])
def payment_config():
    """Public config for frontend PayPal JS SDK initialization."""
    return jsonify({
        "paypal_configured": bool(PAYPAL_CLIENT_ID),
        "paypal_client_id":  PAYPAL_CLIENT_ID,
        "paypal_env":        PAYPAL_ENV,
        "plans": {
            "monthly":   {"amount": 24.99, "currency": "USD", "label": "Shield — $24.99/mo",           "interval": "monthly"},
            "annual":    {"amount": 249,   "currency": "USD", "label": "Shield — $249/yr",             "interval": "annual",  "saves": "2 months free"},
        },
        "free_report_limit": FREE_REPORT_LIMIT,
        "pa_appeal_price": PA_APPEAL_PRICE,
    })


# ══════════════════════════════════════════════════════════════════════════════
# FEATURE ACCESS CHECK  ← NEW
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/feature-access", methods=["GET"])
def check_feature_access():
    """
    Check if the authenticated user has access to a specific feature.
    Used by frontend to show/hide gated features like PA Architect.

    Query param: ?feature=pa_architect
    Response: { allowed: bool, reason: str, required_plan: str|null }
    """
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    feature = request.args.get("feature", "").strip()
    if not feature:
        return jsonify({"error": "feature parameter required"}), 400

    from services.payment_feature_access import check_user_feature_access, get_required_plan
    allowed, reason = check_user_feature_access(supabase, user.id, feature)

    return jsonify({
        "feature":          feature,
        "allowed":          allowed,
        "reason":           reason if not allowed else "",
        "required_plan":    get_required_plan(feature) if not allowed else None,
        "upgrade_required": not allowed,
        "upgrade_url":      f"/app?upgrade={get_required_plan(feature)}" if not allowed else None,
    })


# ══════════════════════════════════════════════════════════════════════════════
# PAYMENT STATUS
# ══════════════════════════════════════════════════════════════════════════════

def _is_free_all_enabled(supabase) -> bool:
    """Returns True if founder has toggled free-all on in app_config."""
    try:
        res = (supabase.table("app_config")
               .select("value")
               .eq("key", "free_all_enabled")
               .limit(1)
               .execute())
        return bool(res.data and res.data[0].get("value") == "true")
    except Exception as e:
        logger.warning(f"[PAY] free_all check error (defaulting False): {e}")
        return False


@payment_bp.route("/api/payment/status", methods=["GET"])
def payment_status():
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        # FIX: check free-all FIRST
        if _is_free_all_enabled(supabase):
            return jsonify({
                "plan":                 "pro",
                "plan_display":         "PHI Free (All Access)",
                "is_pro":               True,
                "is_free_all":          True,
                "reports_remaining":    9999,
                "subscription_end":     None,
                "cancel_at_period_end": False,
                "has_billing":          False,
                "paypal_configured":    bool(PAYPAL_CLIENT_ID),
            })

        res = (supabase.table("user_profiles")
               .select("plan,reports_remaining,paypal_subscription_id,"
                       "subscription_end_date,cancel_at_period_end")
               .eq("user_id", user.id)
               .limit(1)
               .execute())

        if not res.data:
            return jsonify({
                "plan":              "free",
                "plan_display":      "PHI Free",
                "is_pro":            False,
                "reports_remaining": FREE_REPORT_LIMIT,
                "paypal_configured": bool(PAYPAL_CLIENT_ID),
            })

        row  = res.data[0]
        plan = (row.get("plan") or "free").lower()
        is_pro = _is_pro(plan)

        # Always return a valid integer — never None
        # Pro users get unlimited (9999), free users get their remaining count
        if is_pro:
            reports_remaining = 9999
        else:
            raw = row.get("reports_remaining")
            if raw is None:
                # Column exists but NULL — self-heal by setting to FREE_REPORT_LIMIT
                try:
                    supabase.table("user_profiles").update({
                        "reports_remaining": FREE_REPORT_LIMIT
                    }).eq("user_id", user.id).execute()
                except Exception:
                    pass
                reports_remaining = FREE_REPORT_LIMIT
            else:
                reports_remaining = max(0, int(raw))

        return jsonify({
            "plan":                 plan,
            "plan_display":         PLAN_DISPLAY.get(plan, plan.title()),
            "is_pro":               is_pro,
            "reports_remaining":    reports_remaining,
            "subscription_end":     row.get("subscription_end_date", ""),
            "cancel_at_period_end": row.get("cancel_at_period_end", False),
            "has_billing":          bool(row.get("paypal_subscription_id")),
            "paypal_configured":    bool(PAYPAL_CLIENT_ID),
        })

    except Exception as e:
        logger.error(f"[PAY] Status error: {e}")
        return jsonify({"plan": "free", "is_pro": False, "paypal_configured": bool(PAYPAL_CLIENT_ID)})


# ══════════════════════════════════════════════════════════════════════════════
# PARTNER (DIETITIAN) CODES
# ══════════════════════════════════════════════════════════════════════════════
# A partner code gives the new subscriber a fixed discount on their FIRST payment
# ($20 off annual, $10 off monthly). Every signup/payment is recorded against the code so
# partner payouts can be agreed later from real numbers. Tables: migrations/partner_codes.sql

import re as _re
import hmac as _hmac
import time as _time

_code_hits: dict = {}   # ip -> [timestamps]  (tiny in-memory brute-force limiter)


def _norm_code(raw) -> str:
    return _re.sub(r"[^A-Za-z0-9]", "", str(raw or "")).upper()[:20]


def _rate_limited(ip: str, limit: int = 12, window: int = 60) -> bool:
    now = _time.time()
    hits = [t for t in _code_hits.get(ip, []) if now - t < window]
    hits.append(now)
    _code_hits[ip] = hits
    if len(_code_hits) > 5000:          # keep the dict from growing forever
        _code_hits.clear()
    return len(hits) > limit


def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd else request.remote_addr) or "?"


def _lookup_code(supabase, code: str):
    if not code or len(code) < 3:
        return None
    try:
        res = (supabase.table("partner_codes").select("code,partner_name,active")
               .eq("code", code).limit(1).execute())
        if res.data and res.data[0].get("active", True):
            return res.data[0]
    except Exception as e:
        logger.warning(f"[PARTNER] lookup failed: {e}")
    return None


def _discount_summary() -> dict:
    """What the user will pay on the first payment, per plan. 'available' is False until the
    matching PayPal plan exists, so the UI never promises a discount PayPal can't charge."""
    out = {}
    for plan, off in PARTNER_DISCOUNT.items():
        full = PLAN_PRICING[plan]["amount"]
        out[plan] = {
            "off":           off,
            "full_price":    full,
            "first_payment": round(full - off, 2),
            "available":     bool(PARTNER_PAYPAL_PLAN.get(plan)),
        }
    return out


def _get_redemption(supabase, user_id: str):
    try:
        res = (supabase.table("partner_redemptions").select("*")
               .eq("user_id", user_id).limit(1).execute())
        return res.data[0] if res.data else None
    except Exception:
        return None


def _attach_code(supabase, user_id: str, code: str):
    """Record that this user came through a partner code. Returns (ok, error_message)."""
    existing = _get_redemption(supabase, user_id)
    if existing and existing.get("first_paid_at"):
        return False, "A code can only be used on your first subscription."
    try:
        supabase.table("partner_redemptions").upsert({
            "user_id":     user_id,
            "code":        code,
            "attached_at": _now_iso(),
        }, on_conflict="user_id").execute()
        supabase.table("user_profiles").upsert(
            {"user_id": user_id, "partner_code": code}, on_conflict="user_id").execute()
        return True, ""
    except Exception as e:
        logger.error(f"[PARTNER] attach failed: {e}")
        return False, "Could not apply the code right now. Please try again."


def _mark_partner_paid(supabase, user_id: str, plan: str) -> None:
    """Called whenever a plan is activated. Stamps the user's first paid conversion on their code."""
    try:
        red = _get_redemption(supabase, user_id)
        if not red or red.get("first_paid_at"):
            return
        full = PLAN_PRICING.get(plan, {}).get("amount", 0)
        paid = round(full - PARTNER_DISCOUNT.get(plan, 0), 2) if red.get("discount_used") else full
        supabase.table("partner_redemptions").update({
            "first_paid_at": _now_iso(), "plan": plan, "amount": paid,
        }).eq("user_id", user_id).execute()
    except Exception as e:
        logger.warning(f"[PARTNER] mark paid failed (non-fatal): {e}")


@payment_bp.route("/api/partner/validate", methods=["POST"])
def partner_validate():
    """Public (used on the signup page before an account exists)."""
    if _rate_limited(_client_ip()):
        return jsonify({"valid": False, "error": "Too many attempts. Please wait a minute."}), 429
    from app import supabase
    code = _norm_code((request.json or {}).get("code"))
    row = _lookup_code(supabase, code)
    if not row:
        return jsonify({"valid": False, "error": "That code isn't valid."})
    return jsonify({
        "valid":        True,
        "code":         row["code"],
        "partner_name": row.get("partner_name") or "",
        "discounts":    _discount_summary(),
    })


@payment_bp.route("/api/partner/attach", methods=["POST"])
def partner_attach():
    """Authed: remember that this account used a partner code."""
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    code = _norm_code((request.json or {}).get("code"))
    if not _lookup_code(supabase, code):
        return jsonify({"error": "That code isn't valid."}), 400
    ok, err = _attach_code(supabase, user.id, code)
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"success": True, "code": code, "discounts": _discount_summary()})


@payment_bp.route("/api/partner/mine", methods=["GET"])
def partner_mine():
    """Authed: the code attached to this account (if it can still be used) and its prices."""
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    red = _get_redemption(supabase, user.id)
    if not red or red.get("first_paid_at"):
        return jsonify({"code": None})
    row = _lookup_code(supabase, red["code"])
    if not row:
        return jsonify({"code": None})
    return jsonify({"code": row["code"], "partner_name": row.get("partner_name") or "",
                    "discounts": _discount_summary()})


def _admin_ok() -> bool:
    given = request.headers.get("X-Admin-Secret", "")
    return bool(ADMIN_SECRET) and _hmac.compare_digest(given, ADMIN_SECRET)


@payment_bp.route("/api/payment/admin/partner-codes", methods=["POST"])
def admin_create_partner_code():
    """Body: {code, partner_name, partner_email?, notes?}   Header: X-Admin-Secret"""
    if not _admin_ok():
        return jsonify({"error": "Forbidden"}), 403
    from app import supabase
    b = request.json or {}
    code = _norm_code(b.get("code"))
    if len(code) < 3:
        return jsonify({"error": "code must be 3-20 letters/numbers"}), 400
    supabase.table("partner_codes").upsert({
        "code":          code,
        "partner_name":  (b.get("partner_name") or "")[:120],
        "partner_email": (b.get("partner_email") or "")[:200],
        "notes":         (b.get("notes") or "")[:500],
        "active":        bool(b.get("active", True)),
    }, on_conflict="code").execute()
    return jsonify({"success": True, "code": code})


@payment_bp.route("/api/payment/admin/partner-report", methods=["GET"])
def admin_partner_report():
    """Per-partner funnel: signups with the code -> paying customers. Header: X-Admin-Secret"""
    if not _admin_ok():
        return jsonify({"error": "Forbidden"}), 403
    from app import supabase
    codes = supabase.table("partner_codes").select("*").execute().data or []
    reds  = supabase.table("partner_redemptions").select("*").execute().data or []
    by_code: dict = {}
    for r in reds:
        by_code.setdefault(r["code"], []).append(r)
    report = []
    for c in codes:
        rows = by_code.get(c["code"], [])
        paid = [r for r in rows if r.get("first_paid_at")]
        report.append({
            "code":          c["code"],
            "partner":       c.get("partner_name"),
            "active":        c.get("active", True),
            "signups":       len(rows),
            "paid":          len(paid),
            "annual":        sum(1 for r in paid if r.get("plan") == "annual"),
            "monthly":       sum(1 for r in paid if r.get("plan") == "monthly"),
            "first_payments_total": round(sum(float(r.get("amount") or 0) for r in paid), 2),
            "conversion_pct": round(100 * len(paid) / len(rows), 1) if rows else 0,
        })
    report.sort(key=lambda x: (-x["paid"], -x["signups"]))
    return jsonify({"partners": report})


# ══════════════════════════════════════════════════════════════════════════════
# CREATE PAYPAL SUBSCRIPTION — Step 1 of checkout
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/paypal/create-subscription", methods=["POST"])
def create_paypal_subscription():
    """
    Creates a PayPal subscription and returns the approval URL.
    Frontend redirects user to approve_url for PayPal hosted checkout.

    Request:  { "plan": "monthly" | "annual" | "clinical" }
    Response: { "subscription_id": "I-xxx", "approve_url": "https://paypal.com/..." }
    """
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    body = request.json or {}
    plan = body.get("plan", "monthly").lower()

    if plan not in PLAN_PRICING:
        return jsonify({"error": f"Invalid plan: {plan}"}), 400

    pricing = PLAN_PRICING[plan]
    plan_id = pricing["paypal_plan"]

    # Partner code: attach any code sent with this request, then use the discounted PayPal plan
    # (first payment only) if this user has a code, has never paid before, and that plan exists.
    discount_applied = False
    code_in = _norm_code(body.get("code"))
    if code_in and _lookup_code(supabase, code_in):
        _attach_code(supabase, user.id, code_in)
    red = _get_redemption(supabase, user.id)
    if red and not red.get("first_paid_at") and PARTNER_PAYPAL_PLAN.get(plan):
        plan_id = PARTNER_PAYPAL_PLAN[plan]
        discount_applied = True
    try:
        if red:
            supabase.table("partner_redemptions").update(
                {"discount_used": discount_applied}).eq("user_id", user.id).execute()
    except Exception:
        pass

    if not plan_id:
        return jsonify({
            "error": f"PayPal billing plan for '{plan}' is not configured. "
                     f"Set PAYPAL_PLAN_{plan.upper()}_ID in your .env"
        }), 503

    if not PAYPAL_CLIENT_ID:
        return jsonify({"error": "PayPal is not configured on this server"}), 503

    try:
        payload = {
            "plan_id":    plan_id,
            "quantity":   "1",
            "subscriber": {"email_address": user.email or ""},
            "application_context": {
                "brand_name":          "Curabook PHI",
                "locale":              "en-US",
                "shipping_preference": "NO_SHIPPING",
                "user_action":         "SUBSCRIBE_NOW",
                "payment_method": {
                    "payer_selected":  "PAYPAL",
                    "payee_preferred": "IMMEDIATE_PAYMENT_REQUIRED",
                },
                "return_url": f"{FRONTEND_URL}/payment/success?plan={plan}",
                "cancel_url": f"{FRONTEND_URL}/payment/cancel",
            },
            # custom_id lets webhook identify the user without a DB lookup
            "custom_id": f"{user.id}|{plan}",
        }

        resp = requests.post(
            f"{_PAYPAL_BASE}/v1/billing/subscriptions",
            headers=_paypal_headers(),
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        subscription_id = data.get("id", "")
        approve_url = next(
            (link["href"] for link in data.get("links", []) if link.get("rel") == "approve"),
            None,
        )

        if not approve_url:
            raise ValueError("PayPal did not return an approval URL")

        logger.info(f"[PAY] Created subscription {subscription_id} for {user.id[:8]}, plan={plan}")

        return jsonify({
            "subscription_id":  subscription_id,
            "approve_url":      approve_url,
            "plan":             plan,
            "discount_applied": discount_applied,
        })

    except requests.HTTPError as e:
        error_body = {}
        try:
            error_body = e.response.json()
        except Exception:
            pass
        logger.error(f"[PAY] PayPal subscription creation failed: {e} — {error_body}")
        return jsonify({
            "error":  "Payment setup failed. Please try again.",
            "detail": error_body.get("message", str(e)),
        }), 500
    except Exception as e:
        logger.error(f"[PAY] create-subscription error: {e}")
        return jsonify({"error": "Payment setup failed. Please try again."}), 500


# ══════════════════════════════════════════════════════════════════════════════
# CAPTURE SUBSCRIPTION — Step 2 after PayPal redirect
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/paypal/capture", methods=["POST"])
def capture_paypal_subscription():
    """
    Called after user returns from PayPal approval page.
    Verifies subscription is ACTIVE, then upgrades user plan.

    Request:  { "subscription_id": "I-xxx", "plan": "monthly" }
    Response: { "success": true, "plan": "monthly", "message": "..." }
    """
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    body            = request.json or {}
    subscription_id = body.get("subscription_id", "").strip()
    plan            = body.get("plan", "monthly").lower()

    if not subscription_id:
        return jsonify({"error": "subscription_id is required"}), 400
    if plan not in PLAN_PRICING:
        return jsonify({"error": f"Invalid plan: {plan}"}), 400

    try:
        sub_data = _paypal_get_subscription(subscription_id)
        status   = sub_data.get("status", "")

        if status not in ("ACTIVE", "APPROVED"):
            return jsonify({
                "error":  f"Subscription is not active (status: {status}). "
                          "Please complete the PayPal approval and try again.",
                "status": status,
            }), 400

        # Prevent substitution attacks — verify custom_id matches this user
        custom_id = sub_data.get("custom_id", "")
        if custom_id and not custom_id.startswith(user.id):
            logger.warning(f"[PAY] custom_id mismatch for {user.id[:8]}")
            return jsonify({"error": "Subscription does not belong to this account"}), 403

        # The plan comes from the subscription we created (custom_id = "<user>|<plan>"), never from the URL
        if custom_id and "|" in custom_id:
            real_plan = custom_id.split("|", 1)[1]
            if real_plan in PLAN_PRICING:
                plan = real_plan

        _activate_pro(supabase, user.id, plan, subscription_id=subscription_id)
        _log_payment_event(supabase, user.id, "SUBSCRIPTION_ACTIVATED",
                           f"plan:{plan} sub:{subscription_id}")

        return jsonify({
            "success":  True,
            "plan":     plan,
            "message":  f"Welcome to PHI {PLAN_DISPLAY.get(plan, 'Shield')}! Your plan is now active.",
            "amount":   PLAN_PRICING[plan]["amount"],
            "currency": PLAN_PRICING[plan]["currency"],
        })

    except requests.HTTPError as e:
        logger.error(f"[PAY] PayPal subscription verification failed: {e}")
        return jsonify({"error": "Could not verify payment with PayPal. Contact support@curabook.com"}), 500
    except Exception as e:
        logger.error(f"[PAY] Capture error: {e}")
        return jsonify({"error": "Payment activation failed. Contact support@curabook.com"}), 500


# ══════════════════════════════════════════════════════════════════════════════
# CANCEL SUBSCRIPTION
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/cancel", methods=["POST"])
def cancel_subscription():
    """
    Cancel subscription. Default: cancel at period end (user keeps access).
    Pass { "immediate": true } to downgrade immediately.
    """
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    body      = request.json or {}
    immediate = body.get("immediate", False)

    try:
        res = (supabase.table("user_profiles")
               .select("plan,paypal_subscription_id,subscription_end_date")
               .eq("user_id", user.id)
               .limit(1)
               .execute())

        if not res.data:
            return jsonify({"error": "No subscription found"}), 404

        row      = res.data[0]
        plan     = row.get("plan", "free")
        sub_id   = row.get("paypal_subscription_id", "")
        end_date = row.get("subscription_end_date", "")

        if plan == "free":
            return jsonify({"error": "No active subscription to cancel"}), 400

        if sub_id:
            _paypal_cancel_subscription(sub_id)

        if immediate:
            _downgrade_to_free(supabase, user.id)
            _log_payment_event(supabase, user.id, "CANCELLED_IMMEDIATE", f"plan:{plan}")
            return jsonify({
                "success": True,
                "message": "Subscription cancelled. You've been moved to the free plan.",
                "plan":    "free",
            })
        else:
            supabase.table("user_profiles").upsert({
                "user_id":              user.id,
                "cancel_at_period_end": True,
                "updated_at":           _now_iso(),
            }, on_conflict="user_id").execute()
            _log_payment_event(supabase, user.id, "CANCELLED_AT_PERIOD_END",
                               f"plan:{plan} ends:{end_date}")
            return jsonify({
                "success":    True,
                "message":    (
                    f"Subscription cancelled. You keep full access until "
                    f"{end_date[:10] if end_date else 'your renewal date'}."
                ),
                "plan":       plan,
                "ends":       end_date,
                "cancel_eop": True,
            })

    except Exception as e:
        logger.error(f"[PAY] Cancel error: {e}")
        return jsonify({"error": "Could not cancel. Contact support@curabook.com"}), 500


# ══════════════════════════════════════════════════════════════════════════════
# BILLING HISTORY
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/billing", methods=["GET"])
def billing_history():
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        res = (supabase.table("user_profiles")
               .select("plan,paypal_subscription_id,subscription_end_date,cancel_at_period_end")
               .eq("user_id", user.id)
               .limit(1)
               .execute())

        if not res.data:
            return jsonify({"payments": [], "plan": "free"})

        row    = res.data[0]
        plan   = row.get("plan", "free")
        sub_id = row.get("paypal_subscription_id", "")
        payments = []

        if sub_id and PAYPAL_CLIENT_ID:
            try:
                now       = datetime.now(timezone.utc)
                start_iso = (now - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
                end_iso   = now.strftime("%Y-%m-%dT%H:%M:%SZ")

                resp = requests.get(
                    f"{_PAYPAL_BASE}/v1/billing/subscriptions/{sub_id}/transactions",
                    headers=_paypal_headers(),
                    params={"start_time": start_iso, "end_time": end_iso},
                    timeout=10,
                )
                if resp.ok:
                    for tx in resp.json().get("transactions", []):
                        amt = tx.get("amount_with_breakdown", {}).get("gross_amount", {})
                        payments.append({
                            "id":         tx.get("id", ""),
                            "amount":     float(amt.get("value", 0)),
                            "currency":   amt.get("currency_code", "USD"),
                            "status":     tx.get("status", ""),
                            "created_at": tx.get("time", ""),
                        })
            except Exception as e:
                logger.warning(f"[PAY] Billing history fetch error (non-fatal): {e}")

        return jsonify({
            "plan":                 plan,
            "plan_display":         PLAN_DISPLAY.get(plan, plan.title()),
            "subscription_id":      sub_id,
            "subscription_end":     row.get("subscription_end_date", ""),
            "cancel_at_period_end": row.get("cancel_at_period_end", False),
            "payments":             payments,
        })

    except Exception as e:
        logger.error(f"[PAY] Billing error: {e}")
        return jsonify({"payments": [], "plan": "free"})


# ══════════════════════════════════════════════════════════════════════════════
# PAYPAL WEBHOOK
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/paypal/webhook", methods=["POST"])
def paypal_webhook():
    """
    Handles PayPal subscription lifecycle events.
    Register this URL in PayPal dashboard for these events:
      BILLING.SUBSCRIPTION.ACTIVATED
      BILLING.SUBSCRIPTION.RENEWED / RE-ACTIVATED
      BILLING.SUBSCRIPTION.SUSPENDED   (treated like cancelled)
      BILLING.SUBSCRIPTION.CANCELLED
      BILLING.SUBSCRIPTION.EXPIRED
      BILLING.SUBSCRIPTION.PAYMENT.FAILED
      PAYMENT.SALE.COMPLETED
    """
    payload = request.get_data()
    headers = dict(request.headers)

    if not _paypal_verify_webhook(headers, payload):
        logger.warning("[PAY] PayPal webhook signature invalid — rejected")
        return jsonify({"error": "Invalid webhook signature"}), 400

    try:
        event      = json.loads(payload)
        event_type = event.get("event_type", "")
        resource   = event.get("resource", {})

        logger.info(f"[PAY] PayPal webhook: {event_type}")

        from app import supabase

        if event_type in ("BILLING.SUBSCRIPTION.ACTIVATED", "BILLING.SUBSCRIPTION.RE-ACTIVATED", "BILLING.SUBSCRIPTION.RENEWED"):
            subscription_id = resource.get("id", "")
            custom_id       = resource.get("custom_id", "")

            user_id, plan = "", "monthly"
            if custom_id and "|" in custom_id:
                parts   = custom_id.split("|", 1)
                user_id = parts[0]
                plan    = parts[1] if len(parts) > 1 else "monthly"
            if not user_id:
                user_id = _user_id_from_subscription(supabase, subscription_id)

            if user_id:
                _activate_pro(supabase, user_id, plan, subscription_id=subscription_id)
                _log_payment_event(supabase, user_id, "SUBSCRIPTION_ACTIVATED",
                                   f"plan:{plan} sub:{subscription_id} event:{event_type}")

        elif event_type in ("BILLING.SUBSCRIPTION.CANCELLED", "BILLING.SUBSCRIPTION.EXPIRED", "BILLING.SUBSCRIPTION.SUSPENDED"):
            subscription_id = resource.get("id", "")
            user_id         = _user_id_from_subscription(supabase, subscription_id)
            if user_id:
                # Someone who cancels keeps what they already paid for: only drop
                # to free now if EXPIRED, or if there is no paid time left.
                if event_type != "BILLING.SUBSCRIPTION.EXPIRED" and _paid_time_left(supabase, user_id):
                    supabase.table("user_profiles").upsert({
                        "user_id": user_id, "cancel_at_period_end": True, "updated_at": _now_iso(),
                    }, on_conflict="user_id").execute()
                    _log_payment_event(supabase, user_id, "SUBSCRIPTION_CANCELLED_KEEP_ACCESS",
                                       f"sub:{subscription_id} event:{event_type}")
                else:
                    _downgrade_to_free(supabase, user_id)
                    _log_payment_event(supabase, user_id, "SUBSCRIPTION_CANCELLED",
                                       f"sub:{subscription_id} event:{event_type}")

        elif event_type == "BILLING.SUBSCRIPTION.PAYMENT.FAILED":
            subscription_id = resource.get("id", "")
            user_id         = _user_id_from_subscription(supabase, subscription_id)
            if user_id:
                _log_payment_event(supabase, user_id, "PAYMENT_FAILED",
                                   f"sub:{subscription_id}")
                # Don't downgrade yet — PayPal retries. Downgrade happens on CANCELLED/EXPIRED.

        elif event_type == "PAYMENT.SALE.COMPLETED":
            billing_agreement_id = resource.get("billing_agreement_id", "")
            if billing_agreement_id:
                user_id = _user_id_from_subscription(supabase, billing_agreement_id)
                if user_id:
                    _log_payment_event(supabase, user_id, "SALE_COMPLETED",
                                       f"sale:{resource.get('id','')} sub:{billing_agreement_id}")
                    # Every successful charge (first payment and each renewal) extends access.
                    # PayPal has no separate "renewed" event, so this is what keeps paying users on Shield.
                    try:
                        prof = (supabase.table("user_profiles").select("plan")
                                .eq("user_id", user_id).limit(1).execute())
                        cur_plan = (prof.data or [{}])[0].get("plan")
                        if cur_plan in _PRO_PLANS:
                            _activate_pro(supabase, user_id, cur_plan, subscription_id=billing_agreement_id)
                    except Exception as e:
                        logger.error(f"[PAY] renewal extend failed: {e}")

    except Exception as e:
        logger.error(f"[PAY] Webhook processing error: {e}")
        return jsonify({"received": True, "error": str(e)})

    # Always return 200 so PayPal doesn't retry
    return jsonify({"received": True})


# ══════════════════════════════════════════════════════════════════════════════
# PA APPEAL — ONE-TIME PURCHASE ($79 per appeal)
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/pa-appeal/create-order", methods=["POST"])
def create_pa_appeal_order():
    """
    Creates a PayPal one-time order for a PA appeal packet.
    Shield users don't need this — they get unlimited appeals.
    Response: { "order_id": "xxx", "approve_url": "https://paypal.com/..." }
    """
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    # Shield users already have access — don't charge them
    try:
        res = supabase.table("user_profiles").select("plan").eq("user_id", user.id).limit(1).execute()
        if res.data:
            plan = (res.data[0].get("plan") or "free").lower()
            if plan in _PRO_PLANS:
                return jsonify({"error": "You already have Shield — PA appeals are included in your plan.", "already_pro": True}), 400
    except Exception:
        pass

    if not PAYPAL_CLIENT_ID:
        return jsonify({"error": "PayPal is not configured"}), 503

    try:
        payload = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "amount": {
                    "currency_code": PA_APPEAL_CURRENCY,
                    "value": str(PA_APPEAL_PRICE),
                },
                "description": "Curabook PHI — PA Appeal Packet (one-time)",
                "custom_id": f"{user.id}|pa_appeal",
            }],
            "application_context": {
                "brand_name": "Curabook PHI",
                "landing_page": "NO_PREFERENCE",
                "shipping_preference": "NO_SHIPPING",
                "user_action": "PAY_NOW",
                "return_url": f"{FRONTEND_URL}/appeal?payment=success",
                "cancel_url": f"{FRONTEND_URL}/appeal?payment=cancel",
            },
        }

        resp = requests.post(
            f"{_PAYPAL_BASE}/v2/checkout/orders",
            headers=_paypal_headers(),
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        order_id = data.get("id", "")
        approve_url = next(
            (link["href"] for link in data.get("links", []) if link.get("rel") == "approve"),
            None,
        )

        if not approve_url:
            raise ValueError("PayPal did not return an approval URL")

        logger.info(f"[PAY] PA appeal order created: {order_id} for {user.id[:8]}")

        return jsonify({
            "order_id":    order_id,
            "approve_url": approve_url,
            "amount":      PA_APPEAL_PRICE,
            "currency":    PA_APPEAL_CURRENCY,
        })

    except Exception as e:
        logger.error(f"[PAY] PA appeal order error: {e}")
        return jsonify({"error": "Could not create payment. Please try again."}), 500


@payment_bp.route("/api/payment/pa-appeal/capture", methods=["POST"])
def capture_pa_appeal_order():
    """
    Captures a completed PA appeal payment.
    Request: { "order_id": "xxx" }
    Response: { "success": true, "credits": 1 }
    """
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    body     = request.json or {}
    order_id = body.get("order_id", "").strip()

    if not order_id:
        return jsonify({"error": "order_id is required"}), 400

    try:
        # Capture the order via PayPal
        resp = requests.post(
            f"{_PAYPAL_BASE}/v2/checkout/orders/{order_id}/capture",
            headers=_paypal_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        capture_data = resp.json()

        status = capture_data.get("status", "")
        if status != "COMPLETED":
            return jsonify({"error": f"Payment not completed (status: {status})"}), 400

        # Verify custom_id belongs to this user
        custom_id = ""
        for pu in capture_data.get("purchase_units", []):
            for cap in pu.get("payments", {}).get("captures", []):
                custom_id = cap.get("custom_id", "")
                break

        if custom_id and not custom_id.startswith(user.id):
            return jsonify({"error": "Payment does not belong to this account"}), 403

        # Grant one PA appeal credit
        try:
            # Increment pa_credits (or set to 1 if doesn't exist)
            profile = supabase.table("user_profiles").select("pa_credits").eq("user_id", user.id).limit(1).execute()
            current_credits = 0
            if profile.data:
                current_credits = profile.data[0].get("pa_credits") or 0

            supabase.table("user_profiles").upsert({
                "user_id":    user.id,
                "pa_credits": current_credits + 1,
                "updated_at": _now_iso(),
            }, on_conflict="user_id").execute()
        except Exception as e:
            logger.warning(f"[PAY] PA credit grant error (non-fatal): {e}")

        # Log the payment
        _log_payment_event(supabase, user.id, "PA_APPEAL_PURCHASED",
                           f"order:{order_id} amount:{PA_APPEAL_PRICE}")

        logger.info(f"[PAY] PA appeal captured: {order_id} for {user.id[:8]}")

        return jsonify({
            "success":  True,
            "credits":  current_credits + 1,
            "message":  "PA Appeal credit added! You can now generate your appeal packet.",
            "amount":   PA_APPEAL_PRICE,
        })

    except requests.HTTPError as e:
        logger.error(f"[PAY] PA appeal capture failed: {e}")
        return jsonify({"error": "Could not verify payment. Contact support@curabook.com"}), 500
    except Exception as e:
        logger.error(f"[PAY] PA appeal capture error: {e}")
        return jsonify({"error": "Payment processing failed. Contact support@curabook.com"}), 500


@payment_bp.route("/api/payment/pa-appeal/status", methods=["GET"])
def pa_appeal_status():
    """Check if user has PA appeal credits or Shield access."""
    supabase, get_user, _ = _deps()
    user = get_user(supabase)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        res = supabase.table("user_profiles").select("plan,pa_credits").eq("user_id", user.id).limit(1).execute()
        if not res.data:
            return jsonify({"has_access": False, "credits": 0, "is_shield": False, "price": PA_APPEAL_PRICE})

        row = res.data[0]
        plan = (row.get("plan") or "free").lower()
        is_shield = plan in _PRO_PLANS
        credits = row.get("pa_credits") or 0

        return jsonify({
            "has_access": is_shield or credits > 0,
            "credits":    credits if not is_shield else 999,
            "is_shield":  is_shield,
            "price":      PA_APPEAL_PRICE,
        })
    except Exception:
        return jsonify({"has_access": False, "credits": 0, "is_shield": False, "price": PA_APPEAL_PRICE})


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — GRANT PLAN MANUALLY
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/admin/grant", methods=["POST"])
def admin_grant_plan():
    """Body: { "user_id": "...", "plan": "monthly", "days": 31 }"""
    if not ADMIN_SECRET:
        return jsonify({"error": "Admin not configured"}), 503
    if request.headers.get("X-Admin-Secret") != ADMIN_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    supabase, _, _ = _deps()
    body    = request.json or {}
    user_id = body.get("user_id", "")
    plan    = body.get("plan", "monthly")
    days    = int(body.get("days", 31))

    if not user_id or plan not in _PRO_PLANS:
        return jsonify({"error": "user_id and valid plan required"}), 400

    try:
        end_date = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        supabase.table("user_profiles").upsert({
            "user_id":               user_id,
            "plan":                  plan,
            "reports_remaining":     9999,
            "subscription_end_date": end_date,
            "updated_at":            _now_iso(),
        }, on_conflict="user_id").execute()
        _log_payment_event(supabase, user_id, "ADMIN_GRANT", f"plan:{plan} days:{days}")
        return jsonify({"success": True, "plan": plan, "ends": end_date})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════════════════════
# SETUP TABLES
# ══════════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payment/reset-reports", methods=["POST"])
def reset_reports():
    """
    Admin endpoint to reset a user's reports_remaining to FREE_REPORT_LIMIT.
    Body: { "user_id": "xxx" } or {} to reset the calling user's own count.
    """
    from app import supabase
    from services.auth import get_authenticated_user

    # Allow admin reset for any user, or self-reset
    body = request.json or {}
    target_user_id = body.get("user_id")

    if target_user_id:
        # Admin reset — requires admin secret
        if not ADMIN_SECRET or request.headers.get("X-Admin-Secret") != ADMIN_SECRET:
            return jsonify({"error": "Unauthorized"}), 401
    else:
        # Self-reset — authenticated user resets their own (for debugging)
        user = get_authenticated_user(supabase)
        if not user:
            return jsonify({"error": "Unauthorized"}), 401
        target_user_id = user.id

    try:
        supabase.table("user_profiles").upsert({
            "user_id": target_user_id,
            "reports_remaining": FREE_REPORT_LIMIT,
        }, on_conflict="user_id").execute()
        return jsonify({
            "success": True,
            "reports_remaining": FREE_REPORT_LIMIT,
            "message": f"Reset to {FREE_REPORT_LIMIT} free uploads"
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@payment_bp.route("/api/payment/setup-tables", methods=["POST"])
def setup_missing_tables():
    """
    Creates missing DB tables and adds paypal_subscription_id column.
    Run once after deploying. Safe to re-run (IF NOT EXISTS).
    """
    if not ADMIN_SECRET:
        return jsonify({"error": "Admin not configured"}), 503
    if request.headers.get("X-Admin-Secret") != ADMIN_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    supabase, _, _ = _deps()

    missing_columns_sql = [
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS paypal_subscription_id text",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS subscription_end_date timestamptz",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS cancel_at_period_end boolean default false",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS goal_weight_lbs numeric",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS current_weight_lbs numeric",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS glp1_status text",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS last_dose_date date",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS stop_reason text",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS pa_credits integer default 0",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS notification_opt_out boolean default false",
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS is_admin_granted boolean default false",
        f"ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS reports_remaining integer default {FREE_REPORT_LIMIT}",
        f"UPDATE user_profiles SET reports_remaining = {FREE_REPORT_LIMIT} WHERE (reports_remaining IS NULL OR reports_remaining < {FREE_REPORT_LIMIT}) AND (plan = 'free' OR plan IS NULL)",
        "ALTER TABLE glp1_onboarding ADD COLUMN IF NOT EXISTS last_dose_date date",
        "ALTER TABLE glp1_onboarding ADD COLUMN IF NOT EXISTS stop_reason text",
        "ALTER TABLE glp1_onboarding ADD COLUMN IF NOT EXISTS expected_stop_date date",
    ]

    missing_tables_sql = [
        """CREATE TABLE IF NOT EXISTS notification_log (
            id               uuid primary key default gen_random_uuid(),
            user_id          uuid not null references auth.users(id) on delete cascade,
            notification_key text not null,
            sent_at          timestamptz default now(),
            unique(user_id, notification_key)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_notif_user ON notification_log(user_id, sent_at desc)",
        """CREATE TABLE IF NOT EXISTS app_config (
            key        text PRIMARY KEY,
            value      text NOT NULL DEFAULT '',
            updated_at timestamptz DEFAULT now(),
            updated_by text
        )""",
        """CREATE TABLE IF NOT EXISTS audit_logs (
            id         bigserial PRIMARY KEY,
            user_id    text,
            action     text,
            detail     text,
            category   text,
            created_at timestamptz DEFAULT now()
        )""",
        """CREATE TABLE IF NOT EXISTS appeal_packets (
            id           uuid primary key default gen_random_uuid(),
            user_id      uuid not null references auth.users(id) on delete cascade,
            medication   text, denial_reason text, score integer, packet text,
            created_at   timestamptz default now()
        )""",
        """CREATE TABLE IF NOT EXISTS weekly_briefs (
            id           uuid primary key default gen_random_uuid(),
            user_id      uuid not null references auth.users(id) on delete cascade,
            subject      text, headline text, full_text text, brief_json text,
            generated_at timestamptz default now()
        )""",
        """CREATE TABLE IF NOT EXISTS appointment_preps (
            id               uuid primary key default gen_random_uuid(),
            user_id          uuid not null references auth.users(id) on delete cascade,
            appointment_date date, specialist_type text default 'primary care',
            brief_text text, brief_json text, created_at timestamptz default now()
        )""",
        """CREATE TABLE IF NOT EXISTS glp1_onboarding (
            id uuid primary key default gen_random_uuid(),
            user_id uuid not null references auth.users(id) on delete cascade unique,
            glp1_status text, medication_name text, goal_weight_lbs numeric,
            primary_concern text, completed_at timestamptz default now()
        )""",
        """CREATE TABLE IF NOT EXISTS glp1_medications (
            id uuid primary key default gen_random_uuid(),
            user_id uuid not null references auth.users(id) on delete cascade,
            medication_name text not null, dose_mg numeric,
            frequency text default 'weekly', start_date date, end_date date,
            status text default 'active', stop_reason text, notes text,
            created_at timestamptz default now(), updated_at timestamptz default now(),
            unique(user_id, medication_name, start_date)
        )""",
        # Default config seeds
        "INSERT INTO app_config (key,value,updated_by) VALUES ('free_all_enabled','false','migration') ON CONFLICT (key) DO NOTHING",
        "INSERT INTO app_config (key,value,updated_by) VALUES ('maintenance_mode','false','migration') ON CONFLICT (key) DO NOTHING",
        # RLS
        "ALTER TABLE weekly_briefs     ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE appointment_preps ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE glp1_onboarding   ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE glp1_medications  ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE appeal_packets    ENABLE ROW LEVEL SECURITY",
        """DO $$ BEGIN CREATE POLICY own_briefs ON weekly_briefs FOR ALL USING (auth.uid()=user_id);
        EXCEPTION WHEN duplicate_object THEN NULL; END $$""",
        """DO $$ BEGIN CREATE POLICY own_appt ON appointment_preps FOR ALL USING (auth.uid()=user_id);
        EXCEPTION WHEN duplicate_object THEN NULL; END $$""",
        """DO $$ BEGIN CREATE POLICY own_onboard ON glp1_onboarding FOR ALL USING (auth.uid()=user_id);
        EXCEPTION WHEN duplicate_object THEN NULL; END $$""",
        """DO $$ BEGIN CREATE POLICY own_meds ON glp1_medications FOR ALL USING (auth.uid()=user_id);
        EXCEPTION WHEN duplicate_object THEN NULL; END $$""",
        """DO $$ BEGIN CREATE POLICY own_appeal ON appeal_packets FOR ALL USING (auth.uid()=user_id);
        EXCEPTION WHEN duplicate_object THEN NULL; END $$""",
        # Indexes
        "CREATE INDEX IF NOT EXISTS idx_briefs_user    ON weekly_briefs(user_id, generated_at desc)",
        "CREATE INDEX IF NOT EXISTS idx_appt_user      ON appointment_preps(user_id, appointment_date desc)",
        "CREATE INDEX IF NOT EXISTS idx_onboard_user   ON glp1_onboarding(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_meds_user      ON glp1_medications(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_paypal_sub     ON user_profiles(paypal_subscription_id)",
        "CREATE INDEX IF NOT EXISTS idx_appeal_user    ON appeal_packets(user_id, created_at desc)",
        "CREATE INDEX IF NOT EXISTS idx_audit_user     ON audit_logs(user_id, created_at desc)",
        "CREATE INDEX IF NOT EXISTS idx_audit_category ON audit_logs(category, created_at desc)",
    ]

    results = {"columns": [], "tables": [], "errors": []}

    for sql in missing_columns_sql:
        try:
            supabase.rpc("exec_sql", {"sql": sql}).execute()
            results["columns"].append(sql[:60])
        except Exception as e:
            results["errors"].append(f"Column: {str(e)[:100]}")

    for sql in missing_tables_sql:
        try:
            supabase.rpc("exec_sql", {"sql": sql}).execute()
            results["tables"].append(sql[:60])
        except Exception as e:
            results["errors"].append(f"Table: {str(e)[:100]}")

    return jsonify({
        "success": len(results["errors"]) == 0,
        "results": results,
        "note":    "Run SQL directly in Supabase SQL Editor if errors occur here.",
    })