"""Closing prices (CLV) + sell alerts for your open bets.

Sell alerts (TEST mode, logged for review): once a match is live, for bets
marked Sellable? = Yes it compares the model's live fair price (from the set
score, starting from your bet's closing price) with the price you can sell at:
    LOCK PROFIT  you're up 3+ pts and the edge left is smaller than your
                 risk cushion (2 pts + 25% of your profit)
    CUT LOSS     you're down and the price is 3+ pts above your real chances
    STOP         down past your Stop column (default 10 pts)
With no live score it falls back to the Target / Stop columns.

Every minute it checks the bets marked Open in the "Open Bets" tab of your
Tennis Betting sheet. Before a match starts it keeps the latest Polymarket
price for your side. When the scheduled start time passes, the last price
it saw is the closing price, and it sends you a push like:
    CLOSE #78 Victoria Milovanova: 52c (entry 48c) CLV +4 pts

Needs the sheet shared as "Anyone with the link: Viewer" so it can read
Open Bets. Each bet needs its Polymarket slug filled in.
"""
import asyncio
import csv
import io
import json
import os
import time
from datetime import datetime, timezone

import requests

import model

SHEET_ID = os.environ.get("SHEET_ID", "16fQ6e9rfGH53tXbOXRHOLy70jAreeDQdbWOlZBX1o_Q")
SHEET_CSV = (f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq"
             "?tqx=out:csv&sheet=Open%20Bets")
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
STATE_FILE = "closes_state.json"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
CHECK_EVERY = 60        # seconds between price checks
SHEET_EVERY = 600       # seconds between re-reading Open Bets


def log(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), "[close]", *a, flush=True)


def push(title, body):
    if not NTFY_TOPIC:
        log("NO NTFY_TOPIC:", title, body)
        return
    try:
        requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=body.encode("utf-8"),
                      headers={"Title": title, "Tags": "chart_with_upwards_trend"},
                      timeout=15)
    except Exception as e:  # noqa
        log("push failed", e)


def get_json(url, params=None):
    try:
        r = requests.get(url, params=params, timeout=15)
        if r.status_code == 200:
            return r.json()
        log("HTTP", r.status_code, url)
    except Exception as e:  # noqa
        log("GET failed", url, e)
    return None


def js(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return v
    return v


def parse_time(s):
    if not s:
        return None
    s = str(s).strip().replace(" ", "T").replace("Z", "+00:00")
    if s.endswith("+00"):
        s += ":00"
    try:
        t = datetime.fromisoformat(s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------ open bets
def read_open_bets():
    try:
        r = requests.get(SHEET_CSV, timeout=15)
        r.raise_for_status()
    except Exception as e:  # noqa
        log("could not read Open Bets (is the sheet link-shared?)", e)
        return None
    bets = []
    for row in csv.DictReader(io.StringIO(r.text)):
        bet = (row.get("#") or "").strip()
        slug = (row.get("Polymarket slug") or "").strip().rstrip("/").split("/")[-1]
        status = (row.get("Status") or "").strip().lower()
        if not (bet and slug and status == "open"):
            continue
        try:
            entry = float(row.get("Entry (c)") or 0)
        except ValueError:
            entry = 0.0
        def num(key, default):
            try:
                return float(row.get(key) or default)
            except ValueError:
                return default
        bets.append({"bet": bet, "slug": slug, "entry": entry,
                     "side": (row.get("Side (exact outcome name)") or "").strip(),
                     "stake": num("Stake ($)", 0),
                     "sellable": (row.get("Sellable?") or "").strip().lower() == "yes",
                     "target": num("Target (+pts, blank = 8)", 8),
                     "stop": num("Stop (-pts, blank = 10)", 10)})
    return bets


# ------------------------------------------------------------- markets
def find_market(ev, side):
    """Return (market, outcome index) for the bet's side, or (None, None)."""
    s = side.lower().strip()
    is_total = s.startswith("over") or s.startswith("under")
    for m in ev.get("markets", []):
        outs = js(m.get("outcomes"))
        toks = js(m.get("clobTokenIds"))
        if not (isinstance(outs, list) and isinstance(toks, list)
                and len(outs) == 2 and len(toks) == 2):
            continue
        q = (m.get("question") or "").lower()
        kind = (m.get("sportsMarketType") or "").lower()
        if is_total:
            unit = "set" if "set" in s else "game"
            line = "".join(c for c in s if c.isdigit() or c == ".").strip(".")
            if unit in q and line and line in q:
                want = s.split()[0]
                for i, o in enumerate(outs):
                    if str(o).lower().startswith(want):
                        return m, i
        else:
            if any(w in q for w in ("set ", "o/u", "handicap", "total", "spread")):
                continue
            if kind and kind != "moneyline":
                continue
            last = s.split()[-1] if s else ""
            hits = [i for i, o in enumerate(outs) if last and last in str(o).lower()]
            if len(hits) == 1:
                return m, hits[0]
    return None, None


def start_of(ev, m):
    for key in ("gameStartTime", "startTime", "eventStartTime"):
        t = parse_time(m.get(key)) or parse_time(ev.get(key))
        if t:
            return t
    return None  # never guess: event startDate is often the listing date


def price_cents(m, idx):
    toks = js(m.get("clobTokenIds"))
    d = get_json(f"{CLOB}/midpoint", {"token_id": toks[idx]})
    try:
        return round(float(d["mid"]) * 100, 1)
    except Exception:
        prices = js(m.get("outcomePrices"))
        try:
            return round(float(prices[idx]) * 100, 1)
        except Exception:
            return None


# ---------------------------------------------------------------- state
def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def save_state(state):
    try:
        json.dump(state, open(STATE_FILE, "w"))
    except Exception:
        pass


def bid_cents(m, idx):
    """Price you'd get selling now (best bid)."""
    toks = js(m.get("clobTokenIds"))
    d = get_json(f"{CLOB}/price", {"token_id": toks[idx], "side": "SELL"})
    try:
        return round(float(d["price"]) * 100, 1)
    except Exception:
        return None


RISK_BASE = 2.0      # pts: sell even if the model sees this much edge left...
RISK_SHARE = 0.25    # ...plus this share of your current profit (more profit = sell sooner)
REALERT_MOVE = 5.0   # re-alert if the bid moves this many pts since the last alert


def model_fair(b, st, live_lookup):
    """Model's live win chance (in cents) for the bet's side, or None."""
    if live_lookup is None:
        return None, None
    info = live_lookup(b["slug"], b["side"], st.get("title", ""))
    if not info:
        return None, None
    sets, is_home, tour = info
    prior = (st.get("close") or b["entry"]) / 100   # pre-match price for our side
    prior_home = prior if is_home else 1 - prior
    p_home = model.live_match_prob(prior_home, tour, sets)
    if p_home is None:
        return None, None
    fair = p_home if is_home else 1 - p_home
    score = " ".join(f"{a}-{c}" for a, c in sets)
    return round(fair * 100, 1), score


def sell_check(b, st, m, idx, live_lookup=None):
    """After the match starts: alert when selling now beats holding."""
    if not b["sellable"] or st.get("sell_done") or not b["entry"]:
        return
    bid = bid_cents(m, idx)
    if bid is None:
        return
    if bid >= 99 or bid <= 1:          # market basically settled
        st["sell_done"] = True
        return
    profit = round(bid - b["entry"], 1)
    fair, score = model_fair(b, st, live_lookup)

    kind = why = None
    if fair is not None:
        edge_left = round(fair - bid, 1)        # >0: model says holding is worth more
        cushion = RISK_BASE + RISK_SHARE * max(profit, 0)
        if profit >= 3 and edge_left <= cushion:
            kind = "LOCK PROFIT"
            gap = (f"price is {-edge_left:g} pts above fair" if edge_left <= 0
                   else f"only {edge_left:g} pts of edge left")
            why = (f"model {fair:g}c vs bid {bid:g}c ({gap}), "
                   f"not worth risking +{profit:g} pts")
        elif profit < 0 and edge_left <= -3:
            kind = "CUT LOSS"
            why = f"model {fair:g}c is below bid {bid:g}c: price is better than your chances"
        elif profit <= -b["stop"] and edge_left < 3:
            # hard stop, unless the model says the price is clearly too low
            kind = "STOP"
            why = f"down {profit:g} pts, model {fair:g}c agrees with the price"
    else:                                       # no live score: fixed rules
        if profit >= b["target"]:
            kind, why = "SELL (target)", "no live score, fixed target hit"
        elif profit <= -b["stop"]:
            kind, why = "STOP", "no live score, fixed stop hit"
    if not kind:
        return

    last = st.setdefault("alerts", {}).get(kind)
    if last is not None and abs(bid - last) < REALERT_MOVE:
        return
    st["alerts"][kind] = bid

    shares = b["stake"] / (b["entry"] / 100) if b["stake"] else 0
    value = shares * bid / 100
    st.setdefault("log", []).append({
        "t": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kind": kind, "score": score, "fair": fair, "bid": bid, "entry": b["entry"]})
    msg = (f"TEST {kind} #{b['bet']} {b['side']}"
           + (f" | score {score}" if score else "") +
           f" | {why}. Cashout about ${value:.2f} on ${b['stake']:.2f}.")
    log(msg)
    push(f"{kind} #{b['bet']}", msg)


def check(b, state, live_lookup=None):
    st = state.setdefault(b["bet"], {})
    if st.get("done") and (st.get("sell_done") or not b["sellable"]):
        return
    data = get_json(f"{GAMMA}/events", {"slug": b["slug"]})
    ev = data[0] if isinstance(data, list) and data else None
    if not ev:
        log(f"#{b['bet']}: slug not found ({b['slug']})")
        return
    m, idx = find_market(ev, b["side"])
    if m is None:
        log(f"#{b['bet']}: no market matches side '{b['side']}'")
        return
    st["title"] = ev.get("title", "")
    start = start_of(ev, m)
    if start is None:
        log(f"#{b['bet']}: no start time on this market, skipped")
        return
    now = datetime.now(timezone.utc)
    if now < start:
        p = price_cents(m, idx)
        if p is not None:
            st["last"] = p
            st["seen"] = now.isoformat(timespec="seconds")
        return
    # match has started
    if st.get("done"):
        sell_check(b, st, m, idx, live_lookup)
        return
    # first check after the start: last pre-start price is the close
    st["done"] = True
    if "last" not in st:
        log(f"#{b['bet']}: started before a price was seen, no close recorded")
        return
    close = st["last"]
    clv = round(close - b["entry"], 1)
    st["close"], st["clv"] = close, clv
    sign = "+" if clv > 0 else ""
    msg = (f"CLOSE #{b['bet']} {b['side']}: {close:g}c "
           f"(entry {b['entry']:g}c) CLV {sign}{clv:g} pts")
    log(msg)
    push(f"CLOSE #{b['bet']}", msg)


async def loop(end_time, live_lookup=None):
    """Runs alongside the main bot until end_time (epoch seconds)."""
    state = load_state()
    bets, last_read = [], 0.0
    log("closing-price tracker started")
    while time.time() < end_time:
        try:
            if time.time() - last_read > SHEET_EVERY:
                fresh = await asyncio.to_thread(read_open_bets)
                if fresh is not None:
                    bets = fresh
                last_read = time.time()
            for b in bets:
                await asyncio.to_thread(check, b, state, live_lookup)
            save_state(state)
        except Exception as e:  # noqa
            log("tracker error", repr(e))
        await asyncio.sleep(CHECK_EVERY)
    save_state(state)
