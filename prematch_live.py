"""Pre-match favourite bets on Polymarket US (user OK, Dec 29 2026).

Rule (from the paper test, 34-2 +15.3% as singles):
  ITF singles match, favourite priced 75-90c on US, level not M15 or W15,
  bought once, in the last 15 minutes before the scheduled start (match not started).
Real orders only while the file PREMATCH_LIVE_ON exists in the repo and the keys are set.
The tennis bot's PAUSE_LIVE does not stop this (separate bet type); delete PREMATCH_LIVE_ON to stop it.

Settings (repo variables): PM_STAKE $ per bet (default 1.05), PM_DAILY_STOP (default 5),
PM_MAX_OPEN (default 5).
Files: data/prematch_live_orders.csv (orders), data/prematch_candidates.csv (every match checked)
"""
import csv
import os
import re
import sys
import threading
from datetime import datetime, timezone

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
import tt_live  # noqa: E402  (signed IOC order helper)
import notify  # noqa: E402  (phone push for placed bets)

ROOT = os.path.dirname(os.path.abspath(__file__))
GATEWAY = "https://gateway.polymarket.us"
LO, HI = 0.75, 0.90
SKIP_LEVELS = {"M15", "W15"}
STAKE = float(os.environ.get("PM_STAKE", "") or 1.05)
DAILY_STOP = float(os.environ.get("PM_DAILY_STOP", "") or 5)
MAX_OPEN = int(os.environ.get("PM_MAX_OPEN", "") or 5)
ORDERS = "data/prematch_live_orders.csv"
CANDS = "data/prematch_candidates.csv"
OCOLS = ["time_utc", "us_slug", "event", "tournament", "level", "start_utc", "mins_to_start", "player", "side",
         "price", "limit", "qty", "status", "filled_shares", "fill_px", "note"]
CCOLS = ["time_utc", "us_slug", "tournament", "level", "start_utc", "mins_to_start", "fav", "fav_price", "decision"]
_lock = threading.Lock()
_done = set()
_settled = {}


def enabled():
    return os.path.exists(os.path.join(ROOT, "PREMATCH_LIVE_ON")) and bool(tt_live.KEY_ID and tt_live.SECRET)


def _write(path, cols, row):
    os.makedirs("data", exist_ok=True)
    new = not os.path.exists(path)
    with _lock, open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(cols)
        w.writerow(row)


def _rows(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


_LEVELS = {}


def _parse_level(name):
    m = re.search(r"\b([MW])(15|25|35|40|50|60|75|80|100)\b", name or "")
    return (m.group(1) + m.group(2)) if m else ""


def level_of(ev):
    """The events list sometimes shows a sponsor name ("Magic Hotel Tours by FTT"); the event's own
    page has the real one ("M15 Monastir"), so look it up when the level isn't in the list name."""
    name = (((ev.get("eventState") or {}).get("tennisState") or {}).get("tournamentName") or "")
    lvl = _parse_level(name)
    slug = ev.get("slug", "")
    if not lvl and slug:
        if slug not in _LEVELS:
            try:
                d = requests.get(f"{GATEWAY}/v1/events/slug/{slug}", timeout=10).json().get("event") or {}
                _LEVELS[slug] = ((d.get("eventState") or {}).get("tennisState") or {}).get("tournamentName") or ""
            except Exception:
                _LEVELS[slug] = ""
        name = _LEVELS[slug] or name
        lvl = _parse_level(name)
    return name, lvl


def _settlement(slug):
    if slug in _settled:
        return _settled[slug]
    try:
        r = requests.get(f"{GATEWAY}/v1/markets/{slug}/settlement", timeout=10)
        v = float(r.json().get("settlement")) if r.status_code == 200 else None
    except Exception:
        v = None
    if v is not None:
        _settled[slug] = v
    return v


def state():
    """(open bets, today's settled P/L) for the pre-match strategy."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    open_n, day = 0, 0.0
    for o in _rows(ORDERS):
        try:
            sh, px = float(o["filled_shares"] or 0), float(o["fill_px"] or 0)
        except ValueError:
            continue
        if sh <= 0:
            continue
        v = _settlement(o["us_slug"])
        if v is None:
            open_n += 1
            continue
        won = v if o["side"] == "long" else 1 - v
        if o["time_utc"][:10] == today:
            day += sh * (won - px)
    return open_n, day


def _done_slugs():
    if not _done:
        _done.update(r["us_slug"] for r in _rows(CANDS))
    return _done


def consider(ev, m, mins, bid, offer, log=print):
    """Called by prematch_watch for every ITF singles match-winner market it prices."""
    slug = m.get("slug", "")
    if slug in _done_slugs() or mins > 15 or mins < -2 or ev.get("live") or str(ev.get("score") or "0-0") != "0-0":
        return
    if not str(ev.get("seriesSlug", "")).startswith("itf"):
        return
    sides = m.get("marketSides") or []
    names = [s.get("description", "") for s in sides]
    if len(sides) != 2 or any(" - " in x or "/" in x for x in names):
        return
    try:
        bid, offer = float(bid), float(offer)
    except (TypeError, ValueError):
        return
    if not 0 < bid < offer < 1:
        return
    long_side = next((s for s in sides if s.get("long")), sides[0])
    short_side = next((s for s in sides if s is not long_side), sides[1])
    if (bid + offer) / 2 >= 0.5:
        fav, side, price = long_side.get("description", ""), "long", offer
    else:
        fav, side, price = short_side.get("description", ""), "short", round(1 - bid, 4)
    tname, lvl = level_of(ev)
    now = datetime.now(timezone.utc).isoformat()
    _done_slugs().add(slug)
    if not lvl:
        decision = "skip: level unknown"
    elif lvl in SKIP_LEVELS:
        decision = f"skip: {lvl}"
    elif not LO <= price < HI:
        decision = f"skip: price {price:.2f}"
    elif not enabled():
        decision = "paper: rule match (live off)"
    else:
        open_n, day = state()
        if day <= -DAILY_STOP:
            decision = f"skip: daily stop ({day:+.2f})"
        elif open_n >= MAX_OPEN:
            decision = f"skip: {open_n} open"
        else:
            decision = "BET"
    _write(CANDS, CCOLS, [now, slug, tname, lvl, ev.get("startTime", ""), round(mins, 1), fav, price, decision])
    if decision != "BET":
        if decision.startswith("paper"):
            log("PREMATCH paper", fav, f"{price:.2f}", lvl)
        return
    limit = round(min(price + 0.01, HI), 2)
    filled, px, note, qty = tt_live.buy(slug, side, limit, STAKE)
    _write(ORDERS, OCOLS, [now, slug, ev.get("slug", ""), tname, lvl, ev.get("startTime", ""), round(mins, 1), fav,
                           side, price, limit, qty, "filled" if filled else "no fill", filled,
                           px if px is not None else "", note[:240]])
    log("PREMATCH BET" if filled else "PREMATCH no fill", fav, lvl, f"price {price:.2f} filled {filled} @ {px}")
    if filled:
        cost = filled * (px if px is not None else price)
        notify.bet(f"Pre-match BET: {fav} {notify.american(px or price)}",
                   f"${cost:.2f} on {fav} to win ({lvl}, {tname}), starts in {max(mins, 0):.0f} min.")
