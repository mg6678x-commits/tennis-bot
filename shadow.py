"""Shadow trading: the orders the bot WOULD place, with no real money.

Every phone alert also writes one row to data/shadow_orders.csv: which token,
the limit price, the stake, and the ask when the order is checked (right away
since Dec 17 2026 evening; 2 seconds later in the test phase). Fill rule: filled if that ask is at or under the limit.
Risk limits are applied exactly as a live bot would (orders past a limit are
logged as blocked). From Dec 17 2026 the limits are: at most 25 bets open at once,
and a pause for the rest of the day (Eastern) once the day's settled bets are
down $15 from where the day started. No cap on total bets per day. Grade later with results.csv / resolved.csv.
From Dec 17 2026 the fill is judged on Polymarket US (where real orders would go):
the same match is looked up on gateway.polymarket.us (found ahead of time in the
background) and its ask is checked right after the alert. The global ask is kept beside it for comparison.
Rows go to data/shadow_us_orders.csv (the old global-only log is kept as is).
Real orders go through live_orders.py, only when LIVE_MODE is preview/live.
The open-bet cap and daily loss stop count each bet at its real order size
(the rule stake, capped at LIVE_MAX_STAKE), and once live they use the real fills:
an order Polymarket did not fill is not counted as open and has no P&L.
"""
import csv
import math
import os
import re
import threading
import time

import live_orders
import us_market
from datetime import datetime, timedelta, timezone

SHADOW_LOG = "data/shadow_us_orders.csv"
COLS = ["time_utc", "kind", "slug", "outcome", "token", "alert_price", "limit", "stake",
        "rule_stake", "ask_2s", "filled", "blocked",
        "us_slug", "us_side", "us_ask", "us_bid_long", "us_offer_long", "us_found", "us_filled",
        "live", "speed_ms"]
MAX_STAKE = float(os.environ.get("SHADOW_MAX_STAKE", "1.05"))   # test phase
MAX_OPEN = int(os.environ.get("SHADOW_MAX_OPEN", "25"))            # bets open at once
# Dec 30 2026 (user OK): look at the US price again 1 s before a real edge order and skip if it got 1c+
# cheaper. A drop right before the order is news against us: live fills 1c+ under the price seen went
# 58-34 for -$27, fills at the price seen made +2.2% per $1. EDGE_RECHECK_WAIT=0 turns it off.
RECHECK_WAIT = float(os.environ.get("EDGE_RECHECK_WAIT", "") or 1.0)
RECHECK_DROP = float(os.environ.get("EDGE_RECHECK_DROP", "") or 0.01)


def _recheck(us, outcome, seen):
    """Why to skip, or None if the price still stands."""
    if RECHECK_WAIT <= 0 or seen is None:
        return None
    time.sleep(RECHECK_WAIT)
    try:
        now = us_market.ask_for(us, outcome)[0]
    except Exception:  # noqa
        return None
    if now is not None and now <= seen - RECHECK_DROP + 1e-9:
        return f"price dropped {_american(seen)} -> {_american(now)} in {RECHECK_WAIT:.0f}s (news against us)"
    return None


# Dec 30 2026 (user OK): model edges of 10%+ are paper only: 14-12, -21.5% in paper, losing at every price
# and in both stretches (when the model is that far from the market, the market usually knows more).
EDGE_MAX_LIVE = float(os.environ.get("EDGE_MAX_LIVE", "") or 0.10)

# live edge bets skip this US price band (paper still logs them); EDGE_SKIP_BAND="" turns it off
SKIP_BAND = tuple(float(x) for x in os.environ.get("EDGE_SKIP_BAND", "0.60,0.70").split(",")) \
    if os.environ.get("EDGE_SKIP_BAND", "0.60,0.70").strip() else ()
DAILY_LOSS_STOP = float(os.environ.get("SHADOW_LOSS_STOP", "15"))   # $ floor for the daily stop
LOSS_STOP_PCT = 0.15     # Dec 21 2026 (user): stop for the day at 15% of the bankroll down (never under $15)


def loss_stop():
    br = live_orders.BANKROLL.get("value")
    return max(DAILY_LOSS_STOP, LOSS_STOP_PCT * br) if br else DAILY_LOSS_STOP
FEE = 0.02
RESULT_FILES = ("data/results.csv", "data/resolved.csv")
LATENCY = float(os.environ.get("SHADOW_LATENCY", "0"))   # s; was 2.0 in the test phase, 0 = order right away
_lock = threading.Lock()
# Short-side real bets off (user, Dec 19 2026): live shorts went 18-15 -$8.65 vs longs 27-5
# +$14.33, losing at every edge level. Still logged here, no order sent. LIVE_SHORTS=1 turns them back on.
LIVE_SHORTS = os.environ.get("LIVE_SHORTS", "1") == "1"   # back on Dec 19 2026 (away-player cold streak, not a bug)
FILLED = set()  # matches with a real order that filled this run (no more retries on them)
notify = None   # set by bot.py: notify(title, body, url) pushes a "bet placed" alert


def _american(p):
    if p <= 0 or p >= 1:
        return "-"
    return f"-{round(100 * p / (1 - p))}" if p >= 0.5 else f"+{round(100 * (1 - p) / p)}"


def _fill_price(live_txt, fallback):
    """Average price paid, as reported by Polymarket (fill_px=, share-weighted over every
    order sent for this alert); else `fallback`."""
    tot = cost = 0.0
    for part in (live_txt or "").split(" || "):
        sh = re.search(r"filled_shares=([\d.]+)", part)
        px = re.search(r"fill_px=([\d.]+)", part)
        if sh and px and float(sh.group(1)) > 0:
            tot += float(sh.group(1))
            cost += float(sh.group(1)) * float(px.group(1))
    return cost / tot if tot else fallback


def _winners():
    """slug -> winning player name, from matches the bot has seen finish."""
    out = {}
    for path in RESULT_FILES:
        if not os.path.exists(path):
            continue
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                w = r.get("winner", "")
                if w in ("home", "away"):
                    w = r.get(w, "")
                if w and w != "unclear":
                    out[r.get("slug", "")] = w
    return out


def _set_winners():
    """(slug, set number) -> winner name, from final scores."""
    out = {}
    for path in RESULT_FILES:
        if not os.path.exists(path):
            continue
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                for i, tok in enumerate((r.get("final_score") or "").split(), start=1):
                    m = re.match(r"(\d+)-(\d+)", tok)
                    if m and int(m.group(1)) != int(m.group(2)):
                        out[(r.get("slug", ""), i)] = r.get("home") if int(m.group(1)) > int(m.group(2)) else r.get("away")
    return out


def _et_day(ts):
    """Eastern date (fixed UTC-5) of an ISO UTC timestamp."""
    return (datetime.fromisoformat(ts[:19]) - timedelta(hours=5)).date()


def model_fee(price):
    try:
        import model
        return model.fee_pts(price)
    except Exception:
        return 0.0


def _live_shares(r):
    """Shares a real order filled (None if no real order was sent for this row)."""
    txt = r.get("live") or ""
    if txt.startswith("live "):
        # one alert can send two orders (short side: near the US price, then the limit)
        return sum(float(x) for x in re.findall(r"filled_shares=([\d.]+)", txt))
    if txt.startswith("error"):
        return 0.0        # the order may not have reached Polymarket: not counted
    return None


def _placed(r):
    """Would a live order have gone through? Judged on Polymarket US when the match was found there.
    Once live, only orders Polymarket actually filled count."""
    if r["blocked"]:
        return False
    live = _live_shares(r)
    if live is not None:
        return live > 0
    if r.get("us_found") == "yes":
        return r.get("us_filled") == "yes"
    return r.get("filled") == "yes"


def _shares(r, price):
    """Shares bought: the real fill once live, else what a real order would buy
    (min(rule stake, LIVE_MAX_STAKE) at the limit, to 0.01 of a share)."""
    live = _live_shares(r)
    if live is not None:
        return live
    stake = float(r.get("rule_stake") or r.get("stake") or 0)
    px = price if price and price > 0 else float(r.get("limit") or 0)
    if px <= 0:
        return 0.0
    return float(live_orders.qty_for(live_orders.dollars(stake), px))


def _risk_state():
    """(open bets, today's settled P&L in $) for placed test orders."""
    if not os.path.exists(SHADOW_LOG):
        return 0, 0.0
    now = datetime.now(timezone.utc)
    today = (now - timedelta(hours=5)).date()
    wins = _winners()
    set_wins = _set_winners()
    open_n, pnl = 0, 0.0
    with open(SHADOW_LOG, newline="") as f:
        for r in csv.DictReader(f):
            if not _placed(r):
                continue
            m_set = re.match(r"set(\d)", r["kind"])
            w = set_wins.get((r["slug"], int(m_set.group(1)))) if m_set and not r["kind"].startswith("set3") \
                else wins.get(r["slug"])
            if not w:
                # unsettled: counts as open unless it is over a day old (stale or lost result)
                if now - datetime.fromisoformat(r["time_utc"][:19]).replace(tzinfo=timezone.utc) < timedelta(hours=24):
                    open_n += 1
                continue
            if r["kind"] == "side" or _et_day(r["time_utc"]) != today:
                continue        # side markets can't be graded from the match winner
            if _live_shares(r) is not None:       # real order: its fill price, else the limit
                price = _fill_price(r.get("live"), float(r.get("limit") or r["alert_price"]))
            else:
                price = float(r.get("us_ask") or r.get("ask_2s") or r["alert_price"])
            shares = _shares(r, price)
            pnl -= shares * model_fee(price)   # taker fee, paid win or lose
            if w.strip().lower() == r["outcome"].strip().lower():
                pnl += shares * (1 - price)
            else:
                pnl -= shares * price
    return open_n, pnl


def _fix_header():
    """Older files were started before the "live" column existed: rewrite the header
    line so every row reads with the right column names. Rows are left as they are."""
    try:
        if not os.path.exists(SHADOW_LOG):
            return
        with open(SHADOW_LOG, newline="") as f:
            lines = f.read().split("\n")
        if lines and lines[0].strip() != ",".join(COLS):
            lines[0] = ",".join(COLS) + ("\r" if lines[0].endswith("\r") else "")
            with open(SHADOW_LOG, "w", newline="") as f:
                f.write("\n".join(lines))
    except Exception:
        pass


_fix_header()


def _write(row):
    with _lock:
        os.makedirs(os.path.dirname(SHADOW_LOG), exist_ok=True)
        new = not os.path.exists(SHADOW_LOG)
        with open(SHADOW_LOG, "a", newline="") as f:
            w = csv.DictWriter(f, COLS)
            if new:
                w.writeheader()
            w.writerow(row)


def on_us(slug):
    """False only when the match was looked up on Polymarket US recently and not found."""
    hit = us_market._cache.get(slug)
    return not (hit and hit[0] is None)


def prewarm(slug, home, away):
    """Find the match on Polymarket US ahead of any alert (background, cached)."""
    try:
        if slug and home and away:
            us_market.warm(slug, home, away)
    except Exception:
        pass


def order(kind, slug, outcome, token, alert_price, limit, rule_stake, ask_fn, log=print,
          home=None, away=None, score="", url=None, retry=False, rx=None, fair=None, flat=False,
          set_n=None, level=None):
    """Record a would-be buy. ask_fn(token) -> current global ask (read after the US order).
    home/away: player names, used to find the match on Polymarket US."""
    t_edge = time.monotonic()    # edge found
    try:
        stake = round(min(rule_stake, MAX_STAKE), 2)
        with _lock:
            open_n, pnl = _risk_state()
        blocked = ""
        if pnl <= -loss_stop():
            blocked = "daily loss stop"
        elif open_n >= MAX_OPEN:
            blocked = "max open bets"
        row = {"time_utc": datetime.now(timezone.utc).isoformat(),
               "kind": kind + ("-retry" if retry else ""), "slug": slug,
               "outcome": outcome, "token": token, "alert_price": alert_price,
               "limit": round(limit, 4), "stake": stake, "rule_stake": rule_stake,
               "ask_2s": "", "filled": "", "blocked": blocked,
               "us_slug": "", "us_side": "", "us_ask": "", "us_bid_long": "",
               "us_offer_long": "", "us_found": "", "us_filled": "", "live": "",
               "speed_ms": ""}
        # US prices are checked for blocked orders too, so the test sees every alert.

        def later():
            # Polymarket US first: price check and (if on) the real order go out right away.
            # The global ask is read afterwards, only for comparison.
            us = None
            if kind != "side" and home and away:      # side markets: moneyline only for now
                try:
                    us = us_market.find(slug, home, away)
                    if set_n:                         # set winner bet: that set's own US market
                        us = us_market.set_market(us, set_n)
                except Exception as e:
                    log("US lookup error", repr(e))
            row["us_found"] = "yes" if us else ("n/a" if kind == "side" else "no")
            if us:
                row["us_slug"] = us["slug"]
                t_book = time.monotonic()
                try:
                    us_ask, bid, offer, side = us_market.ask_for(us, outcome)
                except Exception as e:
                    us_ask, bid, offer, side = None, None, None, "error " + type(e).__name__
                row.update(us_side=side, us_ask="" if us_ask is None else us_ask,
                           us_bid_long="" if bid is None else bid,
                           us_offer_long="" if offer is None else offer)
                row["us_filled"] = "yes" if us_ask is not None and us_ask <= limit + 1e-9 else "no"
                # Real (or preview) order: only when every rule passed. Off unless LIVE_MODE is set.
                # The order goes in whenever the match is on US and no risk rule blocks it: the
                # exchange fills it only at or under the limit (fill now or cancel). The public
                # US ask can lag the real book, so it no longer decides whether to try.
                band_px = us_ask if us_ask is not None else alert_price
                big_edge = (fair is not None and alert_price is not None and EDGE_MAX_LIVE > 0
                            and fair - alert_price >= EDGE_MAX_LIVE - 1e-9)
                if not blocked and kind.startswith("edge") and big_edge:
                    row["live"] = f"skipped: edge {(fair - alert_price) * 100:.0f}% is 10%+ (paper only)"
                elif (not blocked and kind.startswith("edge") and SKIP_BAND
                        and SKIP_BAND[0] <= band_px < SKIP_BAND[1]):
                    # Dec 29 2026 (user OK): -150 to -233 lost in paper (37-26, -12%), in live (-$22)
                    # and in both the good and the rough stretch. Paper keeps tracking them here.
                    row["live"] = f"skipped: price {_american(SKIP_BAND[0])} to {_american(SKIP_BAND[1])} (paper only)"
                elif not blocked and kind != "side" and side == "short" and not LIVE_SHORTS:
                    row["live"] = "skipped: short side off"
                elif (not blocked and kind != "side" and side in ("long", "short")
                        and live_orders.enabled() and live_orders.holds(us["slug"], side)):
                    row["live"] = "skipped: already holding this match"
                elif (not blocked and kind.startswith("edge") and side in ("long", "short")
                        and live_orders.enabled() and (why := _recheck(us, outcome, us_ask))):
                    row["live"] = "skipped: " + why
                elif not blocked and kind != "side" and side in ("long", "short"):
                    t_send = time.monotonic()
                    first_px = limit
                    if side == "short" and us_ask is not None and us_ask + 0.01 < limit - 1e-9:
                        # Short buys fill at the price we send, not the market (Dec 17 2026: Shao
                        # paid the 74c limit with the US price at 69c). Try just above the US
                        # price first; whatever doesn't fill goes in again at the full limit.
                        first_px = round(us_ask + 0.01, 2)
                    # dollars for this bet: 1/4 Kelly of the live bankroll, else the fixed stakes
                    target = live_orders.kelly_stake(fair, alert_price, flat)
                    if target is None:
                        target = live_orders.dollars(rule_stake, level)
                    row["live"] = live_orders.send(us["slug"], side, first_px, target, log, exact=True)
                    if first_px < limit and row["live"].startswith("live "):
                        got = _live_shares(row) or 0
                        left = target - got * _fill_price(row["live"], first_px)
                        if left >= 0.10:
                            row["live"] += " || " + live_orders.send(us["slug"], side, limit, left, log, exact=True)
                    t_done = time.monotonic()
                    ms = lambda a, b: round((b - a) * 1000)
                    # score update -> edge found -> US price read -> order sent -> Polymarket replied
                    row["speed_ms"] = (f"feed_to_edge={ms(rx, t_edge) if rx else '-'} "
                                       f"edge_to_send={ms(t_edge, t_send)} "
                                       f"us_price={ms(t_book, t_send)} reply={ms(t_send, t_done)}")
                    filled = _live_shares(row) or 0
                    if filled > 0:
                        FILLED.add(slug)
                        live_orders.mark_held(us["slug"], filled, side)
                    if filled > 0 and notify:
                        try:
                            px = _fill_price(row["live"], None)
                            known = px is not None
                            px = px if known else limit
                            cost = filled * px
                            price_txt = (f"at {_american(px)} ({px*100:.0f}c)" if known else
                                         f"at {_american(limit)} ({limit*100:.0f}c) or better")
                            notify(f"BET PLACED ${cost:.2f}: {outcome}" + (f" (set {set_n})" if set_n else ""),
                                   f"{home} vs {away}\n"
                                   f"Score (home-away): {score or '-'}\n"
                                   f"Bought {outcome} {price_txt}\n"
                                   f"{'' if known else 'Up to '}${cost:.2f} on {filled:g} shares, "
                                   f"pays ${filled:.2f} if they win", url)
                        except Exception as e:
                            log("notify error", repr(e))
            try:
                ask = ask_fn(token)
            except Exception:
                ask = None
            row["ask_2s"] = ask if ask is not None else ""
            row["filled"] = "yes" if ask is not None and ask <= limit + 1e-9 else "no"
            _write(row)
            log("SHADOW", kind, outcome, f"limit {limit:.2f} global ask {ask} "
                f"US ask {row['us_ask'] or '-'} US filled={row['us_filled'] or '-'} "
                f"{(row['live'] or '')[:40]}")
        threading.Timer(LATENCY, later).start() if LATENCY > 0 else \
            threading.Thread(target=later, daemon=True).start()
    except Exception as e:   # never break the bot
        log("shadow error", repr(e))
