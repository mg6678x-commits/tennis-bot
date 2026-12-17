"""Real orders on Polymarket US. OFF unless the repo variable LIVE_MODE says otherwise.

LIVE_MODE (GitHub repo variable):
  off      (default) nothing is sent anywhere.
  preview  each test order is sent to /v1/order/preview: Polymarket checks it and
           shows the expected fill, but NO order is placed and no money moves.
           Used to confirm side/price handling with the real key before going live.
  live     real immediate-or-cancel limit orders. Only for alerts that already passed
           every rule (phone alert sent, not silent, under the open-bet cap and
           daily loss stop, US market found, US price at or under the limit).

Key: GitHub secrets PM_US_KEY_ID and PM_US_SECRET (created by the account owner at
polymarket.us/developer). They are never printed or logged.
"""
import base64
import json
import math
import os
import time

import requests

API = "https://api.polymarket.us"
MODE = os.environ.get("LIVE_MODE", "off").strip().lower()
LIVE_MAX_STAKE = float(os.environ.get("LIVE_MAX_STAKE", "2"))   # hard ceiling per order, $
_KEY_ID = os.environ.get("PM_US_KEY_ID", "")
_SECRET = os.environ.get("PM_US_SECRET", "")
_signer = None


def enabled():
    return MODE in ("preview", "live") and bool(_KEY_ID and _SECRET)


def _sign(method, path):
    global _signer
    if _signer is None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        _signer = Ed25519PrivateKey.from_private_bytes(base64.b64decode(_SECRET)[:32])
    ts = str(int(time.time() * 1000))
    sig = base64.b64encode(_signer.sign(f"{ts}{method}{path}".encode())).decode()
    return {"X-PM-Access-Key": _KEY_ID, "X-PM-Timestamp": ts, "X-PM-Signature": sig,
            "Content-Type": "application/json"}


def _post(path, body):
    r = requests.post(API + path, headers=_sign("POST", path), data=json.dumps(body), timeout=10)
    try:
        data = r.json()
    except ValueError:
        data = {"text": r.text[:300]}
    return r.status_code, data


def build(us_slug, us_side, limit, stake):
    """Order body: buy `stake` dollars of the side at no more than `limit`, fill now or cancel."""
    stake = min(stake, LIVE_MAX_STAKE)
    qty = math.floor(stake / limit) if limit > 0 else 0
    return {
        "marketSlug": us_slug,
        "type": "ORDER_TYPE_LIMIT",
        "intent": "ORDER_INTENT_BUY_LONG" if us_side == "long" else "ORDER_INTENT_BUY_SHORT",
        "price": {"value": f"{limit:.3f}", "currency": "USD"},
        "quantity": qty,
        "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
        "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        "synchronousExecution": True,
        "maxBlockTime": "5",
    }


def send(us_slug, us_side, limit, stake, log=print):
    """Returns a short text result for the log. Never raises."""
    if not enabled() or us_side not in ("long", "short"):
        return ""
    try:
        body = build(us_slug, us_side, limit, stake)
        if body["quantity"] < 1:
            return "skipped: under 1 share"
        if MODE == "preview":
            code, data = _post("/v1/order/preview", {"request": body})
            return f"preview {code} {json.dumps(data)[:400]}"
        if MODE == "live":
            code, data = _post("/v1/orders", body)
            fills = [e for e in data.get("executions") or [] if e.get("type") == "EXECUTION_TYPE_FILL"]
            shares = sum(float(e.get("lastShares") or 0) for e in fills)
            return f"live {code} id={data.get('id', '')} filled_shares={shares} {json.dumps(data)[:300]}"
    except Exception as e:
        log("live order error", type(e).__name__)
        return f"error {type(e).__name__}"
    return ""
