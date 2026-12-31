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
# Kill switch (Dec 28 2026): a PAUSE_LIVE file in the repo forces paper mode whatever LIVE_MODE says.
# Delete the file (and restart the bot) to bet for real again.
PAUSED = os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "PAUSE_LIVE"))
if PAUSED:
    MODE = "off"
# Real bets = rule stake x multiplier. Dec 21 2026 (user): 4x at a $100 bankroll ($12 / $8 / $4.20),
# scaling with the live balance (x2 at $50, x8 at $200), never below 2x ($6 / $4 / $2.10).
STAKE_MULT = float(os.environ.get("LIVE_STAKE_MULT", "4"))
SCALE_BANKROLL = float(os.environ.get("LIVE_SCALE_BANKROLL", "100"))   # bankroll where STAKE_MULT applies
MIN_MULT = 2.0
FLAT_STAKE = float(os.environ.get("LIVE_FLAT_STAKE", "") or 1.05)   # Dec 30 2026 (user OK): flat $1.05 a bet until live is profitable (big stakes kept landing on losers)   # 0 = rule stake x multiplier (back on Dec 23 2026 per user); >0 = flat $ per bet
MAX_BET_PCT = 0.10       # never more than 10% of the bankroll on one bet
LIVE_MAX_STAKE = float(os.environ.get("LIVE_MAX_STAKE", "50"))  # hard ceiling per order, $ (Kelly caps at 8% of bankroll)
_KEY_ID = os.environ.get("PM_US_KEY_ID", "")
_SECRET = os.environ.get("PM_US_SECRET", "")
_signer = None


def enabled():
    return MODE in ("preview", "live") and bool(_KEY_ID and _SECRET)


def orders_only():
    """Live trading on: phone pushes only for bets actually placed (user's choice, Dec 17 2026)."""
    return MODE == "live" and enabled()


def mute_alerts():
    """Unplaced alerts stay off the phone while live, and while paused (pausing must not bring them back)."""
    return PAUSED or orders_only()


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


def _get(path, params=None):
    r = requests.get(API + path, headers=_sign("GET", path), params=params, timeout=10)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {"text": r.text[:300]}


# Markets the account already holds a position in (US market slug -> net shares).
# On Polymarket US a buy of the other player in the same match nets against what we
# hold (Dec 18 2026: a Becroft buy cut a Hayden Jones position after a restart), so the
# bot never bets a match it already holds. Read from the account, so restarts can't miss it.
HELD = {}
_held_lock = __import__("threading").Lock()


def refresh_held(log=print):
    """Reload open positions from the account. Keeps the old set if the call fails."""
    if not enabled():
        return
    try:
        found, cursor, raw = {}, None, []
        for _ in range(10):
            code, data = _get("/v1/portfolio/positions", {"cursor": cursor} if cursor else None)
            if code != 200:
                log("positions read failed", code, str(data)[:200])
                return
            for slug, pos in (data.get("positions") or {}).items():
                try:
                    net = float(pos.get("netPositionDecimal") or pos.get("netPosition") or 0)
                except (TypeError, ValueError):
                    net = 0.0
                if net != 0 and not pos.get("expired"):
                    found[slug] = net
                    meta = pos.get("marketMetadata") or {}
                    log("HELD", slug, "net", net, "outcome", meta.get("outcome"))
                    raw.append([slug, net, meta.get("outcome", ""), meta.get("title", "")])
            cursor = data.get("nextCursor")
            if data.get("eof", True) or not cursor:
                break
        with _held_lock:
            HELD.clear()
            HELD.update(found)
        log("positions held:", len(found))
        _save_held(raw)
    except Exception as e:  # noqa
        log("positions read error", repr(e))


# Same-player add-ons: netPositionDecimal is + for the long side, - for the short side
# (confirmed Dec 18 2026: Hayden Jones, the short side of isabec-hayjon, showed net -1.81).
SAME_SIDE_ADDS = os.environ.get("SAME_SIDE_ADDS", "1") == "1"


def _save_held(rows):
    """Write the current positions to data/held_positions.csv (saved with the run's data)."""
    try:
        import csv
        from datetime import datetime, timezone
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "held_positions.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["time_utc", "us_slug", "net", "outcome", "title"])
            now = datetime.now(timezone.utc).isoformat()
            for r in rows:
                w.writerow([now] + r)
    except Exception:
        pass


# ---- Bankroll-scaled stakes: 1/4 Kelly from the live account balance (user, Dec 19 2026)
KELLY_FRACTION = float(os.environ.get("KELLY_FRACTION", "0"))   # 0 = off: fixed $6/$4/$2.10 (user, Dec 19 2026: backtest 11% vs 26% drawdown); 0.25 = 1/4 Kelly
KELLY_MAX_PCT = 0.08     # never more than 8% of the bankroll on one bet
FLAT_PCT = 0.0225        # flat-stake spots (M15/W15, big favorites, set 3): ~2.25% (= $2.10 at $93)
MIN_BET = 1.00
BANKROLL = {"value": None, "cash": None, "time": 0.0}


def refresh_balance(log=print):
    """Bankroll = cash + value of open bets, from GET /v1/account/balances."""
    if not enabled():
        return
    try:
        code, data = _get("/v1/account/balances")
        if code != 200:
            log("balance read failed", code, str(data)[:200])
            return
        for b in data.get("balances") or []:
            if str(b.get("currency", "USD")).upper() != "USD":
                continue
            cash = float(b.get("currentBalance") or 0)
            held = float(b.get("assetNotional") or 0)
            BANKROLL.update(value=cash + held, cash=cash, time=__import__("time").time())
            log(f"bankroll ${cash + held:.2f} (cash ${cash:.2f}, open bets ${held:.2f})")
            return
    except Exception as e:  # noqa
        log("balance read error", repr(e))


def kelly_stake(fair, price, flat=False):
    """Dollar stake: 1/4 Kelly of the bankroll for this bet, capped; None if Kelly is off
    or the balance isn't known yet (then the fixed stakes are used)."""
    br = BANKROLL.get("value")
    if KELLY_FRACTION <= 0 or not br or br <= 0:
        return None
    if fair is None or flat:
        st = br * FLAT_PCT if fair is None else min(br * FLAT_PCT,
                                                     br * KELLY_FRACTION * max(0.0, (fair - price) / (1 - price)))
    else:
        st = br * KELLY_FRACTION * max(0.0, (fair - price) / (1 - price))
    st = min(st, br * KELLY_MAX_PCT)
    return round(max(MIN_BET, st), 2)


def stake_mult():
    """Multiplier on the rule stakes, scaled to the live bankroll (cash + open bets)."""
    br = BANKROLL.get("value")
    if not br or br <= 0 or SCALE_BANKROLL <= 0:
        return STAKE_MULT
    return max(MIN_MULT, STAKE_MULT * br / SCALE_BANKROLL)


# Stake size by tournament level (Dec 23 2026, user OK): more on the best paper levels,
# less on the weaker ones. Other levels x1. Still capped at MAX_BET_PCT of the bankroll.
LEVEL_MULT = {"M25": 1.5, "W50": 1.5, "M15": 0.75, "W35": 0.75}   # Challenger back to x1 (US-price data, Dec 23)


def dollars(rule_stake, level=None):
    """Dollar stake for a rule stake. Dec 23 2026 (user): every real bet is a flat $FLAT_STAKE
    (set LIVE_FLAT_STAKE=0 to go back to rule stake x multiplier). Capped at 10% of the bankroll."""
    if FLAT_STAKE > 0:
        st = FLAT_STAKE                     # flat means flat: no level multiplier
    else:
        st = rule_stake * stake_mult() * LEVEL_MULT.get(level, 1.0)
    br = BANKROLL.get("value")
    if br and br > 0:
        st = min(st, br * MAX_BET_PCT)
    return round(st, 2)


def holds(us_slug, us_side=None):
    """True if this bet must be skipped: we hold the match and (unless same-side add-ons are
    on and the position is on the same side) a buy here would net against it."""
    with _held_lock:
        net = HELD.get(us_slug)
    if net is None:
        return False
    if SAME_SIDE_ADDS and us_side in ("long", "short"):
        same = (net > 0) == (us_side == "long")
        return not same
    return True


def mark_held(us_slug, shares, us_side="long"):
    with _held_lock:
        HELD[us_slug] = HELD.get(us_slug, 0) + (shares if us_side == "long" else -shares)


def qty_for(stake, limit, whole=False):
    """Shares for `stake` dollars at `limit`: to 0.01 of a share so the order spends the
    stake (tennis markets trade partial shares), or whole shares if `whole`."""
    stake = min(stake, LIVE_MAX_STAKE)
    if limit <= 0:
        return 0
    if whole:
        return math.floor(stake / limit + 1e-9)
    return math.floor(stake / limit * 100 + 1e-9) / 100


def order_price(us_side, limit):
    """Price sent to Polymarket US. The book is quoted for the long side: a short buy is
    sent as a sell of the long side, so its price is the LONG price (1 - our limit).
    Found Dec 17 2026: a short order sent at our player's price (0.63) went out as a sell
    of the long side at 0.63, above the long bid, and did not fill.
    Rounded to whole cents on the safe side (never pay more than the limit)."""
    if us_side == "long":
        return f"{math.floor(limit * 100 + 1e-9) / 100:.2f}"
    return f"{math.ceil((1 - limit) * 100 - 1e-9) / 100:.2f}"


def build(us_slug, us_side, limit, stake, whole=False, ask=None):
    """Order body: buy `stake` dollars of the side at no more than `limit`, fill now or cancel.
    Shares are sized at the limit, so the bet never costs more than the stake (it costs a
    little less when it fills under the limit). Sizing at the public US ask was dropped on
    Dec 17 2026: that ask can lag the real book (Chen Dong: read 47c, filled at 55c)."""
    qty = qty_for(stake, limit, whole)
    return {
        "marketSlug": us_slug,
        "type": "ORDER_TYPE_LIMIT",
        "intent": "ORDER_INTENT_BUY_LONG" if us_side == "long" else "ORDER_INTENT_BUY_SHORT",
        "price": {"value": order_price(us_side, limit), "currency": "USD"},
        "quantity": qty,
        "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
        "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        "synchronousExecution": True,
        "maxBlockTime": "5",
    }


def _brief(execs):
    """Executions without the echoed order: type, shares and any price fields."""
    out = []
    for e in execs:
        out.append({k: v for k, v in e.items() if k != "order"})
    return out


def _exec_price(execs, us_side):
    """Average price paid for OUR player from the fills (None if not reported).
    A short buy trades as a sell of the long side, so its fill price is 1 - long price."""
    tot = cost = 0.0
    for e in execs:
        if "FILL" not in str(e.get("type", "")) and "TRADE" not in str(e.get("type", "")):
            continue
        sh = float(e.get("lastShares") or 0)
        px = None
        for k in ("lastPx", "avgPx", "px", "price", "fillPx"):
            v = e.get(k)
            if isinstance(v, dict):
                v = v.get("value")
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            if 0 < v < 1:
                px = v
                break
        if sh > 0 and px is not None:
            if us_side == "short":
                px = 1 - px
            tot += sh
            cost += sh * px
    return round(cost / tot, 4) if tot else None


def send(us_slug, us_side, limit, stake, log=print, ask=None, exact=False):
    """Returns a short text result for the log. Never raises."""
    if not enabled() or us_side not in ("long", "short"):
        return ""
    try:
        stake = round(stake if exact else dollars(stake), 2)
        body = build(us_slug, us_side, limit, stake, ask=ask)
        if body["quantity"] <= 0:
            return "skipped: stake too small"
        path = "/v1/order/preview" if MODE == "preview" else "/v1/orders"
        wrap = (lambda b: {"request": b}) if MODE == "preview" else (lambda b: b)
        if MODE not in ("preview", "live"):
            return ""
        code, data = _post(path, wrap(body))
        note = ""
        if 400 <= code < 500 and code not in (401, 403):
            # Rejected (nothing filled). If partial shares were the problem, try whole shares once.
            whole = build(us_slug, us_side, limit, stake, whole=True, ask=ask)
            if whole["quantity"] >= 1 and whole["quantity"] != body["quantity"]:
                note = f"partial qty rejected ({code}), whole shares: "
                body = whole
                code, data = _post(path, wrap(body))
        if MODE == "preview":
            return f"preview {note}{code} qty={body['quantity']} {json.dumps(data)[:400]}"
        if MODE == "live":
            execs = data.get("executions") or []
            fill_px = _exec_price(execs, us_side)
            fills = [e for e in execs if "FILL" in str(e.get("type", "")) or "TRADE" in str(e.get("type", ""))]
            shares = sum(float(e.get("lastShares") or 0) for e in fills)
            types = ",".join(str(e.get("type", "")).replace("EXECUTION_TYPE_", "") for e in execs)
            return (f"live {note}{code} qty={body['quantity']} px={body['price']['value']} "
                    f"id={data.get('id', '')} filled_shares={shares} fill_px={fill_px} exec={types} "
                    f"{json.dumps(_brief(execs))[:500]} {json.dumps(data)[:300]}")
    except Exception as e:
        log("live order error", type(e).__name__)
        return f"error {type(e).__name__}"
    return ""
