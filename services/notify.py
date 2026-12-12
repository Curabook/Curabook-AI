"""
services/notify.py — in-app notifications (the bell) and browser push.

  create_notification(...)   saves an entry for the bell (full detail; only the signed-in user can read it)
  send_push(...)             sends a browser push to every device the user subscribed
  push_ready()               True once the VAPID keys are set in the environment

Privacy: a push shows on the lock screen, so its text is deliberately generic (no drug names,
doses or numbers). The bell inside the app, behind the user's login, carries the detail.
"""
import json
import os
from datetime import datetime, timezone

TITLES = {
    "peak_window":  "Peak appetite window",
    "cliff_alert":  "Cliff alert",
    "lab_anomaly":  "Lab update",
    "protein_gap":  "Protein check-in",
    "weekly_brief": "Your weekly brief",
    "daily_plan":   "Your daily plan",
}

# Lock-screen safe wording, one per alert kind
PUSH_TEXT = {
    "peak_window":  "Your daily check-in is ready. Tap to see today's plan.",
    "cliff_alert":  "Your daily check-in is ready. Tap to see today's plan.",
    "lab_anomaly":  "There's a new update on your health data. Tap to review it.",
    "protein_gap":  "A quick protein check-in is waiting for you.",
    "weekly_brief": "Your weekly brief is ready.",
    "daily_plan":   "Your daily plan is ready.",
}


def push_ready() -> bool:
    return bool(os.getenv("VAPID_PUBLIC_KEY") and os.getenv("VAPID_PRIVATE_KEY"))


def clean_body(sms_body: str) -> str:
    """Turn the SMS wording into in-app text: drop the 'PHI:' prefix, the link and the STOP line."""
    import re
    t = sms_body or ""
    t = re.sub(r"https?://\S+", "", t)
    t = t.replace("Reply STOP to opt out.", "")
    t = re.sub(r"^\s*PHI:\s*", "", t)
    t = re.sub(r"\s*Your daily plan:\s*$", "", t.strip())
    return re.sub(r"\s{2,}", " ", t).strip()


def create_notification(supabase, user_id: str, kind: str, body: str, title: str = "", url: str = "/app"):
    try:
        res = supabase.table("notifications").insert({
            "user_id": user_id, "kind": kind, "title": title or TITLES.get(kind, "Curabook PHI"),
            "body": body[:600], "url": url,
        }).execute()
        return (res.data or [{}])[0].get("id")
    except Exception as e:
        print(f"[NOTIFY] create failed for {str(user_id)[:8]}: {e}")
        return None


def already_notified_today(supabase, user_id: str, since_iso: str) -> bool:
    try:
        res = (supabase.table("notifications").select("id")
               .eq("user_id", user_id).gte("created_at", since_iso).limit(1).execute())
        return bool(res.data)
    except Exception:
        return False


def send_push(supabase, user_id: str, title: str, body: str, url: str = "/app?src=push", tag: str = "phi") -> int:
    """Returns how many devices accepted the push. Removes subscriptions the push service says are gone."""
    if not push_ready():
        return 0
    try:
        from pywebpush import webpush, WebPushException
    except Exception as e:
        print(f"[NOTIFY] pywebpush missing: {e}")
        return 0
    try:
        subs = (supabase.table("push_subscriptions").select("id,endpoint,p256dh,auth")
                .eq("user_id", user_id).execute().data or [])
    except Exception as e:
        print(f"[NOTIFY] subscription read failed: {e}")
        return 0

    payload = json.dumps({"title": title, "body": body, "url": url, "tag": tag})
    claims = {"sub": os.getenv("VAPID_SUBJECT", "mailto:founder@curabook.com")}
    ok = 0
    for s in subs:
        try:
            webpush(subscription_info={"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}},
                    data=payload, vapid_private_key=os.getenv("VAPID_PRIVATE_KEY"),
                    vapid_claims=dict(claims), ttl=86400)
            ok += 1
            supabase.table("push_subscriptions").update(
                {"last_ok_at": datetime.now(timezone.utc).isoformat()}).eq("id", s["id"]).execute()
        except WebPushException as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in (404, 410):          # the user removed the permission or the device is gone
                supabase.table("push_subscriptions").delete().eq("id", s["id"]).execute()
            else:
                print(f"[NOTIFY] push failed ({status}) for {str(user_id)[:8]}: {e}")
        except Exception as e:
            print(f"[NOTIFY] push error for {str(user_id)[:8]}: {e}")
    try:                                      # no devices left -> switch push off for this user
        left = supabase.table("push_subscriptions").select("id").eq("user_id", user_id).limit(1).execute().data
        if not left:
            supabase.table("user_profiles").update({"push_opt_in": False}).eq("user_id", user_id).execute()
    except Exception:
        pass
    return ok
