"""Closing-price tracker for your open bets (for CLV).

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
        bets.append({"bet": bet, "slug": slug, "entry": entry,
                     "side": (row.get("Side (exact outcome name)") or "").strip()})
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


def check(b, state):
    st = state.setdefault(b["bet"], {})
    if st.get("done"):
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
    # match has started: last pre-start price is the close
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


async def loop(end_time):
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
                await asyncio.to_thread(check, b, state)
            save_state(state)
        except Exception as e:  # noqa
            log("tracker error", repr(e))
        await asyncio.sleep(CHECK_EVERY)
    save_state(state)
