"""Shadow trading: the orders the bot WOULD place, with no real money.

Every phone alert also writes one row to data/shadow_orders.csv: which token,
the limit price, the stake, and the ask 2 seconds later (about when a real order
would land). Fill rule: filled if that ask is at or under the limit.
Risk limits are applied exactly as a live bot would (orders past a limit are
logged as blocked). Grade later with results.csv / resolved.csv.
From Dec 17 2026 the fill is judged on Polymarket US (where real orders would go):
the same match is looked up on gateway.polymarket.us and its ask is checked ~2 s
after the alert. The global ask is kept beside it for comparison.
Rows go to data/shadow_us_orders.csv (the old global-only log is kept as is).
Nothing here can place an order: there are no API keys and no order endpoint.
"""
import csv
import os
import threading
import time

import us_market
from datetime import datetime, timezone

SHADOW_LOG = "data/shadow_us_orders.csv"
COLS = ["time_utc", "kind", "slug", "outcome", "token", "alert_price", "limit", "stake",
        "rule_stake", "ask_2s", "filled", "blocked",
        "us_slug", "us_side", "us_ask", "us_bid_long", "us_offer_long", "us_found", "us_filled"]
MAX_STAKE = float(os.environ.get("SHADOW_MAX_STAKE", "1.05"))   # test phase
MAX_ORDERS_PER_DAY = int(os.environ.get("SHADOW_MAX_ORDERS", "40"))
MAX_DAILY_SPEND = float(os.environ.get("SHADOW_MAX_SPEND", "40"))
LATENCY = 2.0
_lock = threading.Lock()


def _today_totals():
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    n = spend = 0
    if os.path.exists(SHADOW_LOG):
        with open(SHADOW_LOG, newline="") as f:
            for r in csv.DictReader(f):
                if r["time_utc"].startswith(day) and r["blocked"] == "" and r["us_filled"] == "yes":
                    n += 1
                    spend += float(r["stake"] or 0)
    return n, spend


def _write(row):
    with _lock:
        os.makedirs(os.path.dirname(SHADOW_LOG), exist_ok=True)
        new = not os.path.exists(SHADOW_LOG)
        with open(SHADOW_LOG, "a", newline="") as f:
            w = csv.DictWriter(f, COLS)
            if new:
                w.writeheader()
            w.writerow(row)


def order(kind, slug, outcome, token, alert_price, limit, rule_stake, ask_fn, log=print,
          home=None, away=None):
    """Record a would-be buy. ask_fn(token) -> current global ask (called ~2 s later).
    home/away: player names, used to find the match on Polymarket US."""
    try:
        stake = round(min(rule_stake, MAX_STAKE), 2)
        n, spend = _today_totals()
        blocked = ""
        if n >= MAX_ORDERS_PER_DAY:
            blocked = "max orders per day"
        elif spend + stake > MAX_DAILY_SPEND:
            blocked = "max daily spend"
        row = {"time_utc": datetime.now(timezone.utc).isoformat(), "kind": kind, "slug": slug,
               "outcome": outcome, "token": token, "alert_price": alert_price,
               "limit": round(limit, 4), "stake": stake, "rule_stake": rule_stake,
               "ask_2s": "", "filled": "", "blocked": blocked,
               "us_slug": "", "us_side": "", "us_ask": "", "us_bid_long": "",
               "us_offer_long": "", "us_found": "", "us_filled": ""}
        # US prices are checked for blocked orders too, so the test sees every alert.

        def later():
            try:
                ask = ask_fn(token)
            except Exception:
                ask = None
            row["ask_2s"] = ask if ask is not None else ""
            row["filled"] = "yes" if ask is not None and ask <= limit + 1e-9 else "no"
            us = None
            if kind != "side" and home and away:      # side markets: moneyline only for now
                try:
                    us = us_market.find(slug, home, away)
                except Exception as e:
                    log("US lookup error", repr(e))
            row["us_found"] = "yes" if us else ("n/a" if kind == "side" else "no")
            if us:
                row["us_slug"] = us["slug"]
                try:
                    us_ask, bid, offer, side = us_market.ask_for(us, outcome)
                except Exception as e:
                    us_ask, bid, offer, side = None, None, None, "error " + type(e).__name__
                row.update(us_side=side, us_ask="" if us_ask is None else us_ask,
                           us_bid_long="" if bid is None else bid,
                           us_offer_long="" if offer is None else offer)
                row["us_filled"] = "yes" if us_ask is not None and us_ask <= limit + 1e-9 else "no"
            _write(row)
            log("SHADOW", kind, outcome, f"limit {limit:.2f} global ask {ask} "
                f"US ask {row['us_ask'] or '-'} US filled={row['us_filled'] or '-'}")
        threading.Timer(LATENCY, later).start()
    except Exception as e:   # never break the bot
        log("shadow error", repr(e))
