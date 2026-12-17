"""Closing prices (CLV) + sell alerts for your open bets.

Sell alerts (TEST mode, logged for review): once a match is live, for bets
marked Sellable? = Yes it compares the model's live fair price (from the set
score, starting from your bet's closing price) with the price you can sell at:
    LOCK PROFIT  you're up 3+ pts and the price is 2+ pts ABOVE the model's
                 live chance (selling beats holding). Being up alone is no reason.
    CUT LOSS     you're down and the price is 6+ pts above your real chances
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
import threading
import time
from datetime import datetime, timedelta, timezone

import re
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
SHEET_EVERY = 120       # seconds between re-reading Open Bets (sold bets stop alerting fast)
HISTORY = "https://data-api.polymarket.com/v2/prices-history"
CLOSES_FILE = "data/closes.csv"   # permanent, committed to the repo
CLOSE_COLS = ["saved_utc", "slug", "match", "market", "side", "start_utc",
              "close_c", "price_time_utc", "mins_before_start", "bet",
              "entry_c", "clv"]
_file_lock = threading.Lock()
OPEN_SLUGS = set()  # matches with an open bet in the sheet


def log(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), "[close]", *a, flush=True)


_US_URLS = {}
US_SITE = "https://polymarket.us"
US_GATEWAY = "https://gateway.polymarket.us/v1/events/slug/"


def _ascii(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if c.isascii() and c.isalpha() or c == " ").lower().split()


def _abbr(player):
    """'Federico Iannaccone' -> candidates like 'fedian' (first 3 + last 3)."""
    t = _ascii(player)
    if len(t) < 2:
        return [t[0][:6]] if t else []
    out = [t[0][:3] + t[-1][:3], t[0][:3] + t[1][:3]]
    return list(dict.fromkeys(out))


def market_url(slug, title=None):
    """Link that opens the match in the Polymarket US app (falls back to the
    US live page). Matches are found by rebuilding the US slug from the
    player names and checking it against the US site, which is free."""
    if not slug:
        return US_SITE + "/live"
    if slug in _US_URLS:
        return _US_URLS[slug]
    url = US_SITE + "/live"
    try:
        if not title:
            ev = get_json(f"{GAMMA}/events", {"slug": slug}) or []
            title = ev[0].get("title", "") if ev else ""
        names = title.split(":", 1)[-1]
        players = [p.strip() for p in re.split(r"\s+vs\.?\s+", names) if p.strip()]
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})$", slug)
        if len(players) == 2 and m and "/" not in names:
            day = datetime(int(m[1]), int(m[2]), int(m[3]))
            dates = [(day + timedelta(days=k)).strftime("%Y-%m-%d") for k in (0, -1, 1)]
            g = slug.split("-")[0]
            prefixes = {"atp": ["atp"], "wta": ["wta"], "itf": ["itfme", "itfwo"]}.get(g, [g])
            found = None
            for pre in prefixes:
                for a in _abbr(players[0]):
                    for b in _abbr(players[1]):
                        for d in dates:
                            cand = f"{pre}-{a}-{b}-{d}"
                            r = requests.get(US_GATEWAY + cand, timeout=10)
                            if r.status_code == 200 and (r.json().get("event") or {}).get("slug"):
                                found = r.json()["event"]
                                break
                        if found: break
                    if found: break
                if found: break
            if found:
                league = re.sub(r"-\d{4}$", "", found.get("seriesSlug") or g)
                url = f"{US_SITE}/sports/{league}/{found['slug']}"
    except Exception as e:  # noqa
        log("US link lookup failed", e)
    _US_URLS[slug] = url
    return url


def push(title, body, url=None, priority="default"):
    try:
        import live_orders
        if live_orders.orders_only():       # live trading: only placed bets go to the phone
            log("MUTED (live):", title)
            return
    except Exception:
        pass
    if not NTFY_TOPIC:
        log("NO NTFY_TOPIC:", title, body)
        return
    headers = {"Title": title, "Tags": "chart_with_upwards_trend", "Priority": priority}
    if url:
        headers["Click"] = url
        headers["Actions"] = f"view, Open market, {url}"
    try:
        requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=body.encode("utf-8"),
                      headers=headers, timeout=15)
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
def read_open_bets(any_status=False):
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
        if not (bet and slug and (any_status or status == "open")):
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
                     "entry_fair": num("Fair at entry (c)", 0) or alert_fair(slug),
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
            # game totals read "Match O/U 21.5"; set totals "Total Sets O/U 2.5"
            right = kind == ("tennis_set_totals" if unit == "set" else "tennis_match_totals")
            if (right or unit in q) and line and line in q:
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


# -------------------------------------------------------- saved closes
def price_before(token, start):
    """(price in cents, time) of the last price before start, or None."""
    end = int(start.timestamp())
    params = {"token_id": token, "start": end - 86400, "end": end}
    for extra in ({"bucket_seconds": 60}, {}):  # 1-min data expires after ~7 days
        d = get_json(HISTORY, {**params, **extra})
        # exact ticks (resolution 0) include the settlement payout (0c / 100c),
        # even inside the window, so only use the time-bucketed prices
        points = [p for p in (d or {}).get("data") or []
                  if p.get("resolution_seconds")]
        if points:
            p = points[-1]
            return (round(float(p["price"]) * 100, 1),
                    datetime.fromtimestamp(p["timestamp"], timezone.utc))
    return None


def saved_closes():
    try:
        with open(CLOSES_FILE, newline="", encoding="utf-8") as f:
            return {(r["slug"], r["bet"], r["side"]) for r in csv.DictReader(f)}
    except FileNotFoundError:
        return set()


def write_close(row):
    with _file_lock:
        if (row["slug"], str(row.get("bet", "")), row["side"]) in saved_closes():
            return False
        os.makedirs(os.path.dirname(CLOSES_FILE), exist_ok=True)
        new = not os.path.exists(CLOSES_FILE)
        with open(CLOSES_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, CLOSE_COLS)
            if new:
                w.writeheader()
            w.writerow(row)
        return True


def record_close(slug, bet=None):
    """Save the closing price from Polymarket's price history, so the bot does
    not need to have been running before the match. Without a bet: both players'
    moneyline. With a bet: that side, plus entry and CLV. Returns rows written."""
    data = get_json(f"{GAMMA}/events", {"slug": slug})
    ev = data[0] if isinstance(data, list) and data else None
    if not ev:
        return 0
    if bet:
        m, idx = find_market(ev, bet["side"])
        sides = [idx]
        # wait for the result, so the start time is final (matches get delayed)
        if m is None or not m.get("closed"):
            return 0
    else:
        m = next((x for x in ev.get("markets", [])
                  if (x.get("sportsMarketType") or "").lower() == "moneyline"), None)
        sides = [0, 1]
    if m is None:
        return 0
    start = start_of(ev, m)
    now = datetime.now(timezone.utc)
    if start is None or now < start:
        return 0
    outs, toks = js(m.get("outcomes")), js(m.get("clobTokenIds"))
    written = 0
    for i in sides:
        found = price_before(toks[i], start)
        if not found:
            log(f"no price history before start: {slug} {outs[i]}")
            continue
        cents, at = found
        row = {"saved_utc": now.isoformat(timespec="seconds"), "slug": slug,
               "match": ev.get("title", ""), "market": m.get("question", ""),
               "side": outs[i], "start_utc": start.isoformat(timespec="seconds"),
               "close_c": cents, "price_time_utc": at.isoformat(timespec="seconds"),
               "mins_before_start": round((start - at).total_seconds() / 60),
               "bet": "", "entry_c": "", "clv": ""}
        if bet:
            row.update(bet=bet["bet"], side=bet["side"], entry_c=bet["entry"],
                       clv=round(cents - bet["entry"], 1) if bet["entry"] else "")
        written += write_close(row)
    return written


def backfill_bets():
    """Save the close for every bet in the sheet (open or settled) not saved yet."""
    done = {(slug, bet) for slug, bet, _ in saved_closes()}
    for b in read_open_bets(any_status=True) or []:
        if (b["slug"], b["bet"]) not in done:
            try:
                if record_close(b["slug"], b):
                    log(f"#{b['bet']}: close saved")
            except Exception as e:  # noqa
                log(f"#{b['bet']}: close not saved", repr(e))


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
    d = get_json(f"{CLOB}/price", {"token_id": toks[idx], "side": "BUY"})
    try:
        return round(float(d["price"]) * 100, 1)
    except Exception:
        return None


HOLD_EDGE = 4.0      # pts of value the model must still see to keep holding at fair


def alert_fair(slug):
    """Fair price (cents) the bot gave when it alerted on this match, if any."""
    for path in ("data/alerts_log.csv", "data/side_alerts_log.csv", "data/sharp_alerts_log.csv"):
        if not os.path.exists(path):
            continue
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                if r.get("game") == slug or r.get("slug") == slug:
                    try:
                        v = float(r.get("fair") or r.get("pin_fair") or 0)
                        return round(v * 100, 1) if v <= 1 else v
                    except ValueError:
                        pass
    return 0.0


def fair_reached(b, st, bid, fair, score, profit):
    """Price got to the target fair price: decide hold or sell now.
    Returns (kind, why) or None. After a HOLD the target moves up to the model's
    new fair price, so the check runs again when the market gets there."""
    target = st.get("fair_target") or b.get("entry_fair")
    if not target or bid < target:
        return None
    if fair is not None and fair - bid >= HOLD_EDGE:
        st["fair_target"] = fair
        return ("HOLD", f"hit fair {target:g}c, but model now says {fair:g}c "
                        f"({fair - bid:g} pts above bid {bid:g}c). Keep it; next check at {fair:g}c")
    st["fair_target"] = 101           # done: no more fair checks
    if fair is None:
        return ("SELL NOW", f"bid {bid:g}c reached fair {target:g}c; no live score to re-check")
    return ("SELL NOW", f"bid {bid:g}c reached fair {target:g}c and model now says {fair:g}c: "
                        f"no edge left, lock +{profit:g} pts")


RISK_BASE = 2.0      # pts: sell even if the model sees this much edge left...
RISK_SHARE = 0.25    # ...plus this share of your current profit (more profit = sell sooner)
REALERT_MOVE = 10.0  # re-alert if the bid moves this many pts since the last alert


def model_fair(b, st, live_lookup):
    """Model's live win chance (in cents) for the bet's side, or None."""
    if live_lookup is None:
        return None, None
    info = live_lookup(b["slug"], b["side"], st.get("title", ""))
    if not info:
        return None, None
    sets, is_home, tour = info
    # pre-match price for our side: the recorded close, else the last price before the
    # start (looked up once), else the entry (only right for pre-match bets)
    prior = (st.get("close") or st.get("pre") or b["entry"]) / 100
    prior_home = prior if is_home else 1 - prior
    p_home = model.boost_score(prior_home, model.live_match_prob(prior_home, tour, sets),
                               model.boost_for(b["slug"]))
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
    hit = fair_reached(b, st, bid, fair, score, profit)
    if hit:
        kind, why = hit
    elif fair is not None:
        edge_left = round(fair - bid, 1)        # >0: model says holding is worth more
        cushion = RISK_BASE + RISK_SHARE * max(profit, 0)
        if profit >= 3 and edge_left <= -2:
            kind = "LOCK PROFIT"
            gap = (f"price is {-edge_left:g} pts above fair" if edge_left <= 0
                   else f"only {edge_left:g} pts of edge left")
            why = (f"model {fair:g}c vs bid {bid:g}c ({gap}), "
                   f"not worth risking +{profit:g} pts")
        elif profit < 0 and edge_left <= -6:
            kind = "CUT LOSS"
            why = f"model {fair:g}c is below bid {bid:g}c: price is better than your chances"
        # no fixed STOP when there is a live score: being down alone is not a reason
        # to sell (in testing, holding beat selling on the way down)
    else:                                       # no live score: fixed rules
        if profit >= b["target"]:
            kind, why = "SELL (target)", "no live score, fixed target hit"
        elif profit <= -b["stop"]:
            kind, why = "STOP", "no live score, fixed stop hit"
    if not kind:
        return

    last = st.setdefault("alerts", {}).get(kind)
    if hit is None and last is not None and abs(bid - last) < REALERT_MOVE:
        return  # (fair checks limit themselves through fair_target)
    st["alerts"][kind] = bid

    shares = b["stake"] / (b["entry"] / 100) if b["stake"] else 0
    value = shares * bid / 100
    st.setdefault("log", []).append({
        "t": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kind": kind, "score": score, "fair": fair, "bid": bid, "entry": b["entry"]})
    msg = (f"TEST {kind} #{b['bet']} {b['side']}"
           + (f" | score {score}" if score else "") +
           f" | {why}. Cashout about ${value:.2f} on ${b['stake']:.2f}.")
    log("SILENT " + msg)          # regular sell signals: logged only, no push
    _append_signal({"time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "bet": b["bet"], "side": b["side"], "kind": kind, "score": score or "",
                    "fair": fair if fair is not None else "", "bid": bid, "entry": b["entry"]})


SIGNAL_LOG = "data/sell_signals_log.csv"
SIGNAL_COLS = ["time_utc", "bet", "side", "kind", "score", "fair", "bid", "entry"]
CRASH_PTS = 15.0        # price drop that the score doesn't explain
CRASH_WINDOW = 180      # seconds
CRASH_NO_SCORE_PTS = 20.0


def _append_signal(row, path=SIGNAL_LOG):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, list(row.keys()))
            if new:
                w.writeheader()
            w.writerow(row)
    except Exception as e:  # noqa
        log("signal log error", repr(e))


def injury_check(b, st, m, idx, live_lookup=None):
    """CHECK INJURY? push: the price crashed much more than the score explains
    (often an injury, medical timeout or a player who looks off)."""
    if not b["sellable"] or st.get("sell_done") or not b["entry"]:
        return
    bid = bid_cents(m, idx)
    if bid is None or bid >= 99 or bid <= 1:
        return
    fair, score = model_fair(b, st, live_lookup)
    now = time.time()
    hist = st.setdefault("crash_hist", [])
    hist.append([now, bid, fair])
    while hist and now - hist[0][0] > CRASH_WINDOW:
        hist.pop(0)
    top = max(hist, key=lambda h: h[1])
    drop = top[1] - bid
    if fair is not None and top[2] is not None:
        unexplained = drop - max(top[2] - fair, 0)
        hit = drop >= CRASH_PTS and unexplained >= CRASH_PTS * 0.66
    else:
        hit = drop >= CRASH_NO_SCORE_PTS
    last = st.get("crash_alert_bid")
    if not hit or (last is not None and last - bid < CRASH_PTS):
        return
    st["crash_alert_bid"] = bid
    msg = (f"#{b['bet']} {b['side']}: price fell {drop:g} pts in about 3 min "
           f"({top[1]:g}c -> {bid:g}c)" + (f", score {score}" if score else "") +
           (f", model still {fair:g}c" if fair is not None else "") +
           ". The score doesn't explain it: check for an injury or a medical timeout.")
    log("CHECK INJURY " + msg)
    _append_signal({"time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "bet": b["bet"], "side": b["side"], "kind": "CHECK INJURY",
                    "score": score or "", "fair": fair if fair is not None else "",
                    "bid": bid, "entry": b["entry"]})
    push(f"CHECK INJURY? #{b['bet']}", msg, market_url(b["slug"]), "high")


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
    if not st.get("close") and "pre" not in st:
        # live bets: find the real pre-match price once (the entry is a live price)
        toks = js(m.get("clobTokenIds"))
        found = price_before(toks[idx], start - timedelta(minutes=5)) if isinstance(toks, list) else None
        st["pre"] = found[0] if found else None
    if st.get("done"):
        sell_check(b, st, m, idx, live_lookup)
        injury_check(b, st, m, idx, live_lookup)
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
    push(f"CLOSE #{b['bet']}", msg, market_url(b["slug"]))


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
                    OPEN_SLUGS.clear()
                    OPEN_SLUGS.update(b["slug"] for b in fresh)
                await asyncio.to_thread(backfill_bets)
                last_read = time.time()
            for b in bets:
                await asyncio.to_thread(check, b, state, live_lookup)
            save_state(state)
        except Exception as e:  # noqa
            log("tracker error", repr(e))
        await asyncio.sleep(CHECK_EVERY)
    save_state(state)
