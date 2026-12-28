"""Real orders for the table tennis bot on Polymarket US (Dec 28 2026).

Live only when the file TT_LIVE_ON exists in the repo AND the keys are set (secrets
PM_US_KEY_ID / PM_US_SECRET) AND the repo variable TT_LIVE_MODE is not "off".
Delete TT_LIVE_ON (or set TT_LIVE_MODE=off) to go back to paper.

Settings (repo variables): TT_STAKE $ per bet (default 1.05), TT_DAILY_STOP (default 5):
no new bets for the rest of the UTC day once that day's settled P/L is down that much,
TT_MAX_OPEN open bets at once (default 4).
"""
import base64
import csv
import json
import math
import os
import time
from datetime import datetime, timezone

import requests

API = "https://api.polymarket.us"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY_ID, SECRET = os.environ.get("PM_US_KEY_ID", ""), os.environ.get("PM_US_SECRET", "")
STAKE = float(os.environ.get("TT_STAKE", "") or 1.05)
DAILY_STOP = float(os.environ.get("TT_DAILY_STOP", "") or 5)
MAX_OPEN = int(os.environ.get("TT_MAX_OPEN", "") or 4)
ORDERS = "data/tt/live_orders.csv"
COLS = ["time_utc", "slug", "market", "player", "side", "set_no", "fair", "limit", "qty", "status", "filled_shares",
        "fill_px", "note"]
_signer = None


def enabled():
    return (os.path.exists(os.path.join(ROOT, "TT_LIVE_ON")) and bool(KEY_ID and SECRET)
            and os.environ.get("TT_LIVE_MODE", "").strip().lower() != "off")


def _headers(method, path):
    global _signer
    if _signer is None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        _signer = Ed25519PrivateKey.from_private_bytes(base64.b64decode(SECRET)[:32])
    ts = str(int(time.time() * 1000))
    sig = base64.b64encode(_signer.sign(f"{ts}{method}{path}".encode())).decode()
    return {"X-PM-Access-Key": KEY_ID, "X-PM-Timestamp": ts, "X-PM-Signature": sig,
            "Content-Type": "application/json"}


def long_price(side, our_limit):
    """The book is quoted for the long player. A short buy is sent at the long price 1 - limit,
    rounded up so we never pay more than our limit."""
    if side == "long":
        v = math.floor(our_limit * 100 + 1e-9)
    else:
        v = math.ceil((1 - our_limit) * 100 - 1e-9)
    return f"{min(max(v, 1), 99) / 100:.2f}"


def rows():
    if not os.path.exists(ORDERS):
        return []
    with open(ORDERS) as f:
        return list(csv.DictReader(f))


def record(**r):
    os.makedirs("data/tt", exist_ok=True)
    new = not os.path.exists(ORDERS)
    with open(ORDERS, "a", newline="") as f:
        w = csv.DictWriter(f, COLS)
        if new:
            w.writeheader()
        w.writerow({"time_utc": datetime.now(timezone.utc).isoformat(), **r})


def buy(market, side, limit, stake=None):
    """IOC limit buy of `side` (long/short) at no more than `limit` (our side's price).
    Returns (filled_shares, avg_fill_price_for_our_side, note)."""
    stake = stake or STAKE
    qty = math.floor(stake / limit * 100 + 1e-9) / 100
    body = {"marketSlug": market, "type": "ORDER_TYPE_LIMIT",
            "intent": "ORDER_INTENT_BUY_LONG" if side == "long" else "ORDER_INTENT_BUY_SHORT",
            "price": {"value": long_price(side, limit), "currency": "USD"}, "quantity": qty,
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL", "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
            "synchronousExecution": True, "maxBlockTime": "5"}
    path = "/v1/orders"
    try:
        r = requests.post(API + path, headers=_headers("POST", path), data=json.dumps(body), timeout=8)
        data = r.json() if r.content else {}
    except Exception as e:  # noqa
        return 0.0, None, f"error {type(e).__name__}", qty
    tot = cost = 0.0
    for e in data.get("executions") or []:
        try:
            sh = float(e.get("lastShares") or 0)
            px = e.get("lastPx")
            px = float(px.get("value") if isinstance(px, dict) else px)
        except (TypeError, ValueError):
            continue
        if sh <= 0 or px <= 0:
            continue
        if side == "short":
            px = 1 - px
        tot += sh
        cost += sh * px
    note = f"{r.status_code} px={body['price']['value']} " + json.dumps(data)[:200]
    return round(tot, 4), (round(cost / tot, 4) if tot else None), note, qty
