#!/usr/bin/env python3
"""
Creates the four PayPal billing plans for Curabook and prints the env vars to set in Render.

    PAYPAL_CLIENT_ID=... PAYPAL_CLIENT_SECRET=... PAYPAL_ENV=live python3 scripts/create_paypal_plans.py

  PAYPAL_PLAN_MONTHLY_ID        $24.99 / month
  PAYPAL_PLAN_ANNUAL_ID         $249 / year
  PAYPAL_PLAN_MONTHLY_CODE_ID   first month $14.99, then $24.99 / month   (partner code)
  PAYPAL_PLAN_ANNUAL_CODE_ID    first year  $229,   then $249 / year      (partner code)

Run it ONCE per environment (sandbox, then live). Existing subscribers stay on their old plan.
Needs:  pip install requests
"""
import os, sys, requests

ENV = os.getenv("PAYPAL_ENV", "sandbox")
BASE = "https://api-m.sandbox.paypal.com" if ENV == "sandbox" else "https://api-m.paypal.com"
CID, SEC = os.getenv("PAYPAL_CLIENT_ID"), os.getenv("PAYPAL_CLIENT_SECRET")
if not CID or not SEC:
    sys.exit("Set PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET first.")

tok = requests.post(f"{BASE}/v1/oauth2/token", data={"grant_type": "client_credentials"},
                    auth=(CID, SEC), timeout=20)
tok.raise_for_status()
H = {"Authorization": f"Bearer {tok.json()['access_token']}", "Content-Type": "application/json"}


def post(path, body):
    r = requests.post(f"{BASE}{path}", headers=H, json=body, timeout=30)
    if not r.ok:
        sys.exit(f"{path} failed: {r.status_code} {r.text}")
    return r.json()


def money(v):
    return {"fixed_price": {"value": f"{v:.2f}", "currency_code": "USD"}}


def cycle(seq, kind, unit, price, total):
    return {"frequency": {"interval_unit": unit, "interval_count": 1}, "tenure_type": kind,
            "sequence": seq, "total_cycles": total, "pricing_scheme": money(price)}


product = post("/v1/catalogs/products", {
    "name": "Curabook PHI Shield", "type": "SERVICE", "category": "SOFTWARE",
    "description": "Curabook PHI Shield subscription"})
pid = product["id"]

PAYMENT_PREFS = {"auto_bill_outstanding": True, "setup_fee_failure_action": "CANCEL",
                 "payment_failure_threshold": 3}


def make(name, cycles):
    plan = post("/v1/billing/plans", {
        "product_id": pid, "name": name, "status": "ACTIVE",
        "billing_cycles": cycles, "payment_preferences": PAYMENT_PREFS})
    return plan["id"]


ids = {
    "PAYPAL_PLAN_MONTHLY_ID":      make("Shield Monthly $24.99", [cycle(1, "REGULAR", "MONTH", 24.99, 0)]),
    "PAYPAL_PLAN_ANNUAL_ID":       make("Shield Annual $249",    [cycle(1, "REGULAR", "YEAR", 249, 0)]),
    "PAYPAL_PLAN_MONTHLY_CODE_ID": make("Shield Monthly - partner code (first month $14.99)",
                                        [cycle(1, "TRIAL", "MONTH", 14.99, 1), cycle(2, "REGULAR", "MONTH", 24.99, 0)]),
    "PAYPAL_PLAN_ANNUAL_CODE_ID":  make("Shield Annual - partner code (first year $229)",
                                        [cycle(1, "TRIAL", "YEAR", 229, 1), cycle(2, "REGULAR", "YEAR", 249, 0)]),
}
print(f"\nPayPal environment: {ENV}\nSet these in Render, then redeploy:\n")
for k, v in ids.items():
    print(f"{k}={v}")
