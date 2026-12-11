"""
services/wearable_vision.py — read wearable / health-app screenshots and explain what they mean.

  read_screenshots(images, local_date)  -> structured metrics (one vision call, up to 4 images)
  build_insight(supabase, user_id, metrics, local_date, local_hour) -> personalised take

Nothing here writes to the database: the app shows the numbers to the user for review first,
then saves through the normal Shield path.
"""
import base64
import io
import json
import os
import re
from datetime import date, datetime, timedelta, timezone

MODEL = os.getenv("WEARABLE_VISION_MODEL", "gpt-4o")
MAX_IMAGES = 4
MAX_BYTES = 8 * 1024 * 1024

# metric -> (label, unit, min, max)
LIMITS = {
    "steps":           ("Steps",            "steps",   0,    100000),
    "sleep":           ("Sleep",            "hours",   0.5,  16),
    "protein":         ("Protein",          "g",       0,    400),
    "weight":          ("Weight",           "lbs",     60,   700),
    "resting_hr":      ("Resting heart rate", "bpm",   30,   160),
    "active_minutes":  ("Active minutes",   "min",     0,    900),
}

_SYSTEM = """You read screenshots from fitness and health apps (Apple Health, Apple Fitness, Fitbit, Garmin Connect,
Samsung Health, Google Fit / Health Connect, Oura, Whoop, Withings, MyFitnessPal, Cronometer, etc.).

Return ONLY one JSON object, no prose:
{
  "is_health_screenshot": true|false,
  "source_app": "<app name or null>",
  "date_label": "today" | "yesterday" | "YYYY-MM-DD" | null,
  "metrics": {
    "steps":          {"value": <integer>, "confidence": "high|medium|low"} | null,
    "sleep_hours":    {"value": <decimal hours of actual sleep>, "confidence": "..."} | null,
    "protein_g":      {"value": <number>, "confidence": "..."} | null,
    "weight_lbs":     {"value": <number>, "confidence": "..."} | null,
    "resting_hr":     {"value": <integer bpm>, "confidence": "..."} | null,
    "active_minutes": {"value": <integer>, "confidence": "..."} | null
  }
}

Rules:
- Copy numbers exactly as shown. NEVER guess or estimate; use null when a value is not visible.
- Remove thousands separators ("8,421" -> 8421).
- Sleep: convert "6 hr 42 min" / "6h42m" to 6.7. Use TIME ASLEEP, not time in bed, when both are shown.
- Weight: if shown in kg, convert to pounds (x 2.2046).
- If several days are shown (a weekly chart), take only the selected / most recent day's headline number.
- date_label: what the screen says the data is for ("Today", "Yesterday", or a date). null if unclear.
- confidence "low" if the text is blurry, cropped, or you are unsure which number is the day total.
- If the image is not a health/fitness app screen, set is_health_screenshot false and all metrics null."""


def _prep_image(raw: bytes, mime: str):
    """Shrink very large screenshots (faster + cheaper); keep small ones untouched."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        im.load()
        if max(im.size) > 1800:
            im.thumbnail((1800, 1800))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=88)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        pass
    return raw, mime


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def read_screenshots(images, local_date: str) -> dict:
    """images: list of (bytes, mime). Returns {ok, error?, source_app, metrics{name:{value,unit,confidence,date}}}"""
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return {"ok": False, "error": "Screenshot reading isn't configured on the server yet."}

    content = [{"type": "text", "text": "Read the health data in these screenshots."}]
    for raw, mime in images[:MAX_IMAGES]:
        raw, mime = _prep_image(raw, mime)
        b64 = base64.b64encode(raw).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}", "detail": "high"}})

    try:
        from openai import OpenAI
        client = OpenAI(api_key=key, timeout=45.0)
        resp = client.chat.completions.create(
            model=MODEL,
            temperature=0,
            max_tokens=500,
            response_format={"type": "json_object"},
            messages=[{"role": "system", "content": _SYSTEM}, {"role": "user", "content": content}],
        )
        data = json.loads(resp.choices[0].message.content or "{}")
    except Exception as e:
        print(f"[WEARABLE] vision error: {type(e).__name__}: {e}")
        return {"ok": False, "error": "I couldn't read that screenshot. Please try again."}

    if not data.get("is_health_screenshot"):
        return {"ok": False, "error": "That doesn't look like a health or fitness app screen. "
                                      "Try a screenshot of your steps or sleep summary."}

    # when is the data for?
    label = str(data.get("date_label") or "").strip().lower()
    day = local_date
    try:
        today = date.fromisoformat(local_date)
        if label == "yesterday":
            day = (today - timedelta(days=1)).isoformat()
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", label):
            d = date.fromisoformat(label)
            if today - timedelta(days=14) <= d <= today:
                day = d.isoformat()
    except Exception:
        pass

    raw_m = data.get("metrics") or {}
    name_map = {"steps": "steps", "sleep_hours": "sleep", "protein_g": "protein",
                "weight_lbs": "weight", "resting_hr": "resting_hr", "active_minutes": "active_minutes"}
    metrics = {}
    for k, name in name_map.items():
        item = raw_m.get(k)
        if not isinstance(item, dict):
            continue
        v = _to_float(item.get("value"))
        _, unit, lo, hi = LIMITS[name]
        if v is None or not (lo <= v <= hi):
            continue
        conf = item.get("confidence") if item.get("confidence") in ("high", "medium", "low") else "medium"
        # sleep belongs to the morning you woke up: keep the app's date; everything else uses the shown day
        m_day = local_date if (name == "sleep" and label in ("", "today", "null", "none")) else day
        metrics[name] = {
            "value": int(round(v)) if name in ("steps", "resting_hr", "active_minutes", "protein") else round(v, 1),
            "unit": unit, "confidence": conf, "date": m_day,
        }
    if not metrics:
        return {"ok": False, "error": "I couldn't find steps, sleep or other numbers on that screen. "
                                      "A clear screenshot of the daily summary works best."}
    return {"ok": True, "source_app": data.get("source_app") or None, "metrics": metrics, "date": day}


# ── Personalised insight ──────────────────────────────────────────────────────

def _fmt_sleep(h: float) -> str:
    hh = int(h)
    mm = int(round((h - hh) * 60))
    if mm == 60:
        hh, mm = hh + 1, 0
    return f"{hh}h {mm:02d}m"


def _history(supabase, user_id: str, local_date: str, days: int = 14) -> dict:
    """{metric: {date: latest value}} for the last `days` days (latest row per day wins)."""
    out: dict = {}
    try:
        cutoff = (date.fromisoformat(local_date) - timedelta(days=days)).isoformat()
        res = (supabase.table("behavioral_logs")
               .select("metric_name,value,date,created_at")
               .eq("user_id", user_id).gte("date", cutoff)
               .order("created_at", desc=True).limit(600).execute())
        for r in res.data or []:
            name = (r.get("metric_name") or "").lower()
            d = str(r.get("date") or "")[:10]
            v = _to_float(r.get("value"))
            if not name or not d or v is None:
                continue
            out.setdefault(name, {}).setdefault(d, v)      # newest first => first seen wins
    except Exception as e:
        if "does not exist" not in str(e).lower():
            print(f"[WEARABLE] history error: {e}")
    return out


def build_insight(supabase, user_id: str, metrics: dict, local_date: str, local_hour=None) -> dict:
    hist = _history(supabase, user_id, local_date)
    # annotate each metric with what's already logged today and the user's own 7-day average
    for name, m in metrics.items():
        series = hist.get(name, {})
        m["existing"] = series.get(m["date"])
        prior = [v for d, v in series.items() if d < m["date"]][:7]
        m["avg7"] = round(sum(prior) / len(prior), 1) if len(prior) >= 3 else None

    lines, headline, action = [], None, None
    steps_up = False

    sleep = metrics.get("sleep")
    steps = metrics.get("steps")

    if sleep and sleep["value"] < 6:
        headline = f"{_fmt_sleep(sleep['value'])} of sleep — a short night"
        lines.append("Short sleep is linked to higher ghrelin and stronger cravings, so food noise is likely "
                     "to be louder today. Eating protein early helps.")
        action = {"label": "Plan a protein-first day",
                  "prompt": f"I only slept {_fmt_sleep(sleep['value'])}. Build me a protein-first eating plan for today to keep food noise down."}
    elif sleep and sleep["value"] >= 7.5:
        headline = f"{_fmt_sleep(sleep['value'])} of sleep — well rested"
        lines.append("Good sleep keeps hunger hormones steadier, which makes today's protein target easier to hit.")

    if steps:
        avg = steps.get("avg7")
        if avg and steps["value"] >= avg * 1.2:
            pct = int(round((steps["value"] / avg - 1) * 100))
            if not headline:
                headline = f"{steps['value']:,} steps — {pct}% above your 7-day average"
            else:
                lines.append(f"{steps['value']:,} steps is {pct}% above your 7-day average ({int(avg):,}).")
            steps_up = True
        elif avg and steps["value"] <= avg * 0.6 and (local_hour is not None and local_hour >= 17):
            lines.append(f"{steps['value']:,} steps is below your usual ({int(avg):,}). "
                         "A 15-minute walk after dinner would close much of the gap.")
            action = action or {"label": "Easy ways to move tonight",
                                "prompt": "I'm behind on steps today. Give me 3 low-effort ways to catch up this evening."}
        elif not headline:
            headline = f"{steps['value']:,} steps logged"

    # medication context
    try:
        res = (supabase.table("user_profiles").select("last_dose_date,medication_name")
               .eq("user_id", user_id).limit(1).execute())
        prof = (res.data or [{}])[0]
        if prof.get("last_dose_date"):
            from services.sms_dispatch import drug_pct
            ld = date.fromisoformat(str(prof["last_dose_date"])[:10])
            pct = drug_pct(ld, prof.get("medication_name"), date.fromisoformat(local_date))
            days_since = (date.fromisoformat(local_date) - ld).days
            if days_since >= 0 and pct < 30:
                lines.append(f"Your medication is at about {int(round(pct))}% of its starting level "
                             f"({days_since} days since your last dose), so movement and protein matter most right now.")
    except Exception:
        pass

    if steps_up and len(lines) < 3:
        lines.append("Walking is muscle-protective while appetite is rebounding.")

    if not headline:
        headline = "Synced — here's how today looks"
    if not any(m.get("avg7") for m in metrics.values()):
        lines.append("I'll start comparing against your own 7-day average once I have a few days of data.")

    return {"headline": headline, "lines": lines[:3], "action": action}
