#!/usr/bin/env python3
"""
Generates the key pair that lets your server send browser push notifications. Run ONCE:

    pip install pywebpush
    python3 scripts/generate_vapid_keys.py

Put the three printed values in Render (Environment), then redeploy. Never share the private key.
Do not generate a new pair later: that would silently disconnect every user's saved push subscription.
"""
import base64
from py_vapid import Vapid01
from cryptography.hazmat.primitives import serialization

v = Vapid01()
v.generate_keys()
pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
priv = v.private_key.private_numbers().private_value.to_bytes(32, "big")
b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
print("\nAdd these in Render -> Environment:\n")
print(f"VAPID_PUBLIC_KEY={b64(pub)}")
print(f"VAPID_PRIVATE_KEY={b64(priv)}")
print("VAPID_SUBJECT=mailto:founder@curabook.com   # an email you read; push services use it to contact you\n")
