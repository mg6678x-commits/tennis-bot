"""Pre-match check against Pinnacle (the sharp book) through OddsPapi.

Shortly before matches start: read Pinnacle's moneyline for Challenger matches
starting in the next 10-120 minutes (when Pinnacle's line is firmest),
remove its margin to get a fair chance, find the same match on Polymarket and
push an alert when Polymarket's ask is 3+ points cheaper than that fair chance.
Also notes when Pinnacle's line has moved 4+ points since the last scan
(money or news coming in).

Free OddsPapi plan: 250 requests a month and no live odds, so this is
pre-match only, and it spends requests slowly (see budget_ok).
Needs ODDSPAPI_KEY (secret). Alert-only.
"""
import asyncio
import calendar
import csv
import json
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone

import requests

import closes
import model

KEY = os.environ.get("ODDSPAPI_KEY", "")
API = "https://api.oddspapi.io/v4"
GAMMA = "https://gamma-api.polymarket.com"
CATS = [c.strip() for c in os.environ.get("SHARP_CATS", "Challenger,WTA 125K").split(",")]
# Only used to fill spare slots in a 5-tournament request (costs nothing extra)
FILLER_CATS = ["ITF Men", "ITF Women"]
SNAP_DIR = "data/pinnacle"
CHECK_EVERY = 300        # look every 5 minutes for matches about to start (free)
NEAR = (10, 120)         # minutes before start that count as "near start"
BATCH_MIN = 5            # scan once 5+ unchecked matches are near start...
LAST_CALL = 25           # ...or one is under 25 minutes away
MONTH_CAP = 150          # bot share; the other ~100 a month are for matches checked in chat
MIN_EDGE = 0.03
MAX_EDGE = 0.15          # bigger gaps are usually a mismatch or bad data
MOVE_FLAG = 0.04         # Pinnacle move since last scan worth mentioning
FIX_FILE = "data/sharp_fixtures.json"
LOG = "data/sharp_log.csv"
ALERTS = "data/sharp_alerts_log.csv"


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z ]", " ", s).split()


def _last(name):
    """OddsPapi names look like 'Borisiouk, Martin'."""
    return _norm(name.split(",")[0])[-1] if name else ""


def _get(path, **params):
    params["apiKey"] = KEY
    try:
        r = requests.get(f"{API}/{path}", params=params, timeout=60)
        if r.status_code == 200:
            return r.json()
        print("oddspapi", path, r.status_code, r.text[:200], flush=True)
    except Exception as e:  # noqa
        print("oddspapi failed", path, e, flush=True)
    return None


def budget_ok(need=1):
    """Spend the month's requests evenly. /account itself is free."""
    acc = _get("account")
    try:
        used = acc["subscriptions"][0]["request_count"]
    except Exception:
        return False
    now = datetime.now(timezone.utc)
    days = calendar.monthrange(now.year, now.month)[1]
    allowed = MONTH_CAP * (now.day - 1 + now.hour / 24) / days + 6
    return used + need <= min(allowed, MONTH_CAP)


def fixtures():
    """Upcoming fixtures with names, cached once a day (1 request)."""
    today = datetime.now(timezone.utc).date()
    if os.path.exists(FIX_FILE):
        try:
            c = json.load(open(FIX_FILE))
            if c.get("date") == today.isoformat():
                return c["fixtures"]
        except Exception:
            pass
    if not budget_ok():
        return []
    d = _get("fixtures", sportId=12, **{"from": f"{today}T00:00:00Z",
                                         "to": f"{today + timedelta(days=2)}T00:00:00Z"})
    if not isinstance(d, list):
        return []
    fx = [{"id": x["fixtureId"], "t": x["tournamentId"], "cat": x.get("categoryName"),
           "start": x.get("startTime"), "p1": x.get("participant1Name"),
           "p2": x.get("participant2Name")}
          for x in d if x.get("categoryName") in CATS + FILLER_CATS and x.get("hasOdds")
          and "/" not in (x.get("participant1Name") or "")]
    os.makedirs("data", exist_ok=True)
    json.dump({"date": today.isoformat(), "fixtures": fx}, open(FIX_FILE, "w"))
    return fx


def pinnacle_fair(fixture):
    """Margin-free chance for participant 1 and 2, or None."""
    pin = (fixture.get("bookmakerOdds") or {}).get("pinnacle") or {}
    if pin.get("suspended"):
        return None
    m = (pin.get("markets") or {}).get("121")
    if not m or not m.get("marketActive"):
        return None
    try:
        o1 = m["outcomes"]["121"]["players"]["0"]
        o2 = m["outcomes"]["122"]["players"]["0"]
    except KeyError:
        return None
    if not (o1.get("active") and o2.get("active")):
        return None
    i1, i2 = 1 / o1["price"], 1 / o2["price"]
    return i1 / (i1 + i2), i2 / (i1 + i2), o1["price"], o2["price"]


def find_polymarket(p1, p2, start, lookup):
    """Polymarket event slug for this match (both last names in the title)."""
    a, b = _last(p1), _last(p2)
    try:
        r = requests.get(f"{GAMMA}/public-search", params={"q": p1.split(",")[0],
                                                           "limit_per_type": 10}, timeout=15)
        events = r.json().get("events", []) if r.status_code == 200 else []
    except Exception:
        return None
    for e in events:
        title = " ".join(_norm(e.get("title", "")))
        if e.get("closed") or a not in title.split() or b not in title.split():
            continue
        slug = e.get("slug") or ""
        if start and start[:10] not in slug and \
                (datetime.fromisoformat(start[:10]) - timedelta(days=1)).date().isoformat() not in slug:
            continue
        info = lookup(slug)
        if info:
            return slug, info
    return None


def _read(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _append(path, cols, row):
    os.makedirs("data", exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerow(row)


_MK = None


def _markets():
    global _MK
    if _MK is None:
        try:
            _MK = json.load(open("oddspapi_markets.json"))
        except Exception:
            _MK = {}
    return _MK


def save_snapshot(data, by_id, now):
    """Every Pinnacle game/set market for every fixture, one line per fixture."""
    import gzip
    mk = _markets()
    os.makedirs(SNAP_DIR, exist_ok=True)
    path = f"{SNAP_DIR}/{now.date().isoformat()}.jsonl.gz"
    with gzip.open(path, "at") as out:
        for fx in data:
            pin = (fx.get("bookmakerOdds") or {}).get("pinnacle") or {}
            rows = []
            for mid, m in (pin.get("markets") or {}).items():
                if mid not in mk or not m.get("marketActive"):
                    continue
                name, _type, period, line, outs = mk[mid]
                prices = {}
                for oid, o in (m.get("outcomes") or {}).items():
                    p = (o.get("players") or {}).get("0") or {}
                    if p.get("active") and p.get("price"):
                        prices[outs.get(oid, oid)] = [p["price"], p.get("limit")]
                if len(prices) >= 2:
                    rows.append([name, period, line, prices])
            if not rows:
                continue
            f = by_id.get(fx.get("fixtureId"), {})
            out.write(json.dumps({"t": now.isoformat(timespec="seconds"),
                                  "fixture": fx.get("fixtureId"), "start": fx.get("startTime"),
                                  "cat": f.get("cat"), "p1": f.get("p1"), "p2": f.get("p2"),
                                  "markets": rows}, separators=(",", ":")) + "\n")


LOG_COLS = ["time_utc", "fixture", "start", "p1", "p2", "pin_fair_p1", "pin_odds_p1",
            "pin_odds_p2", "slug", "ask_p1", "ask_p2", "edge_p1", "edge_p2"]


def _start(f):
    try:
        return datetime.fromisoformat(f["start"].replace("Z", "+00:00"))
    except Exception:
        return None


def checked_near_start():
    """Fixtures that already had a Pinnacle read within NEAR[1] minutes of their start."""
    out = set()
    for r in _read(LOG):
        try:
            t = datetime.fromisoformat(r["time_utc"])
            st = datetime.fromisoformat(r["start"].replace("Z", "+00:00"))
        except Exception:
            continue
        if timedelta(0) <= st - t <= timedelta(minutes=NEAR[1] + 5):
            out.add(r["fixture"])
    return out


def due(now):
    """Challenger matches near start and not yet checked, if it's worth a request now."""
    done = checked_near_start()
    near = []
    for f in fixtures():
        st = _start(f)
        if (st and f["cat"] in CATS and f["id"] not in done
                and now + timedelta(minutes=NEAR[0]) <= st <= now + timedelta(minutes=NEAR[1])):
            near.append(f)
    if not near:
        return []
    soonest = min(_start(f) for f in near)
    if len(near) >= BATCH_MIN or soonest - now <= timedelta(minutes=LAST_CALL):
        return near
    return []


def scan(market_book, match_side, push, log, only=None):
    if not KEY:
        return
    now = datetime.now(timezone.utc)
    soon = []
    for f in fixtures():
        st = _start(f)
        if not st:
            continue
        if only is not None:
            if f["id"] in only:
                soon.append(f)
        elif now + timedelta(minutes=10) <= st <= now + timedelta(hours=12):
            soon.append(f)
    if not soon:
        log("sharp: no upcoming fixtures")
        return
    by_id = {f["id"]: f for f in soon}
    main = sorted({f["t"] for f in soon if f["cat"] in CATS})
    if not main:
        log("sharp: no upcoming Challenger fixtures")
        return
    # fill every request up to 5 tournaments with ITF ones (most matches first)
    count = {}
    for f in soon:
        if f["cat"] not in CATS:
            count[f["t"]] = count.get(f["t"], 0) + 1
    spare = (-len(main)) % 5
    tours = main + sorted(count, key=lambda t: -count[t])[:spare]
    last_fair = {}
    for r in _read(LOG):
        last_fair[r["fixture"]] = float(r["pin_fair_p1"])
    alerted = {r.get("fixture") for r in _read(ALERTS)}
    for i in range(0, len(tours), 5):
        if not budget_ok():
            log("sharp: monthly budget pace reached, skipping")
            return
        d = _get("odds-by-tournaments", bookmaker="pinnacle",
                 tournamentIds=",".join(map(str, tours[i:i + 5])))
        if not isinstance(d, list):
            continue
        save_snapshot(d, by_id, now)
        for fx in d:
            f = by_id.get(fx.get("fixtureId"))
            if not f:
                continue
            fair = pinnacle_fair(fx)
            if not fair:
                continue
            f1, f2, o1, o2 = fair
            found = find_polymarket(f["p1"], f["p2"], f["start"], market_book.lookup)
            asks = [None, None]
            slug = ""
            if found:
                slug, info = found
                i1 = match_side(f["p1"].split(",")[0], info["outcomes"])
                if i1 is not None:
                    a1 = market_book.ask(info["tokens"][i1])
                    a2 = market_book.ask(info["tokens"][1 - i1])
                    if a1 and a2 and 0.95 <= a1 + a2 <= 1.12:
                        asks = [a1, a2]
            edges = [f1 - asks[0] if asks[0] else None, f2 - asks[1] if asks[1] else None]
            _append(LOG, LOG_COLS, {
                "time_utc": now.isoformat(timespec="seconds"), "fixture": f["id"],
                "start": f["start"], "p1": f["p1"], "p2": f["p2"],
                "pin_fair_p1": round(f1, 4), "pin_odds_p1": o1, "pin_odds_p2": o2,
                "slug": slug, "ask_p1": asks[0], "ask_p2": asks[1],
                "edge_p1": round(edges[0], 4) if edges[0] is not None else "",
                "edge_p2": round(edges[1], 4) if edges[1] is not None else ""})
            moved = f1 - last_fair[f["id"]] if f["id"] in last_fair else 0.0
            if f["id"] in alerted or f["cat"] not in CATS:
                continue  # ITF is logged for data only, no alerts
            for side in (0, 1):
                e = edges[side]
                if e is None or not (MIN_EDGE <= e <= MAX_EDGE):
                    continue
                price = asks[side]
                stake = model.stake_for(e, price, live=False)
                if stake is None:
                    continue
                name = (f["p1"], f["p2"])[side].split(",")[0]
                fair_s = (f1, f2)[side]
                pin_odds = (o1, o2)[side]
                move_txt = ""
                if abs(moved) >= MOVE_FLAG:
                    toward = f["p1"] if moved > 0 else f["p2"]
                    move_txt = (f"Pinnacle moved {abs(moved)*100:.0f} pts toward "
                                f"{toward.split(',')[0]} since last check.\n")
                body = (f"{f['p1']} vs {f['p2']} ({f['cat']})\n"
                        f"Starts {f['start'][11:16]} UTC\n"
                        f"BET: {name} to win (pre-match)\n"
                        f"Pinnacle fair {model.american(fair_s)} ({fair_s*100:.0f}%), "
                        f"Pinnacle odds {pin_odds:.2f}\n"
                        f"App {model.american(price)} ({price*100:.0f}%)\n"
                        f"Edge {e*100:.1f} pts. Stake $1.05 (test phase; rules say ${stake:.2f}). Don't pay more than "
                        f"{model.american(model.price_limit(fair_s, price, live=False))}.\n"
                        f"{move_txt}Check names and fatigue first.")
                push(f"SHARP $1.05: {name}", body, "high", closes.market_url(slug))
                log("SHARP ALERT", body.replace("\n", " | "))
                _append(ALERTS, ["time_utc", "fixture", "slug", "side", "pin_fair", "price",
                                 "edge", "stake"],
                        {"time_utc": now.isoformat(timespec="seconds"), "fixture": f["id"],
                         "slug": slug, "side": name, "pin_fair": round(fair_s, 4),
                         "price": price, "edge": round(e, 4), "stake": stake})
                alerted.add(f["id"])
                break


async def loop(end_time, market_book, match_side, push, log):
    if not KEY:
        log("sharp: no ODDSPAPI_KEY, Pinnacle check off")
        return
    import time
    while time.time() < end_time:
        try:
            near = await asyncio.to_thread(due, datetime.now(timezone.utc))
            if near:
                log(f"sharp: {len(near)} Challenger match(es) starting soon, checking Pinnacle")
                await asyncio.to_thread(scan, market_book, match_side, push, log,
                                        {f["id"] for f in near})
        except Exception as e:  # never kill the main bot
            log("sharp error", repr(e))
        await asyncio.sleep(CHECK_EVERY)
