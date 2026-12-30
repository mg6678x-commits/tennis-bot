"""Polymarket US prices for a match the bot found on global Polymarket.

The bot reads global Polymarket, but bets would go on Polymarket US, a separate
exchange with its own order book. This finds the same match on the US public API
(gateway.polymarket.us, no key needed) and returns the price to buy a player there.

US moneyline books are quoted for the "long" side (the first player). Buying the
long player costs the best offer; buying the other player costs 1 - best bid.
That mapping is checked against the US sides' own prices and logged, so the
test data can confirm it before any real order.
"""
import re
import threading
import time
import unicodedata

import requests

GATEWAY = "https://gateway.polymarket.us"
_cache = {}   # global slug -> (US market info or None, time looked up)
MISS_TTL = 600  # re-search a match not found on US after 10 min (it may be listed later)
_warming = set()
_wlock = threading.Lock()


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z ]", " ", s).split()


def _same(a, b):
    """Same player: one name's surname (last word) appears in the other name."""
    x, y = _norm(a), _norm(b)
    if not x or not y:
        return False
    return x[-1] in y or y[-1] in x


# Dec 30 2026: every gateway answer is cached by Cloudflare for up to 30 s (Cache-Control: max-age=30), so
# prices and scores could be 30 s old. A unique "_" parameter makes each call fresh (cf-cache-status MISS).
def _get(path, params=None):
    r = requests.get(GATEWAY + path, params=dict(params or {}, _=time.time_ns()), timeout=10)
    if r.headers.get("cf-cache-status") == "HIT":   # guard: a cached answer slipped through, ask once more
        r = requests.get(GATEWAY + path, params=dict(params or {}, _=time.time_ns() + 1), timeout=10)
    r.raise_for_status()
    return r.json()


def find(slug, home, away):
    """US moneyline market for this match: {'slug', 'long', 'short'} or None."""
    hit = _cache.get(slug)
    if hit and (hit[0] is not None or time.time() - hit[1] < MISS_TTL):
        return hit[0]
    date = (re.search(r"(\d{4}-\d{2}-\d{2})$", slug or "") or [None])[0]
    best = None
    for q in {(_norm(home) or [""])[-1], (_norm(away) or [""])[-1]} - {""}:
        try:
            data = _get("/v1/search", {"query": q})
        except Exception:
            continue
        for ev in data.get("events") or []:
            for m in ev.get("markets") or []:
                sides = m.get("marketSides") or []
                if len(sides) != 2 or not str(m.get("slug", "")).startswith("aec-") or m.get("closed"):
                    continue
                names = [s.get("description", "") for s in sides]
                if any(" - " in n or "/" in n for n in names):
                    continue                      # doubles
                if not ((_same(names[0], home) and _same(names[1], away)) or
                        (_same(names[0], away) and _same(names[1], home))):
                    continue
                long_side = next((s for s in sides if s.get("long")), sides[0])
                short_side = next((s for s in sides if s is not long_side), sides[1])
                cand = {"slug": m["slug"], "long": long_side.get("description", ""),
                        "short": short_side.get("description", ""), "event": ev.get("id")}
                if date and date in m["slug"]:
                    best = cand                   # same date: take it
                    break
                best = best or cand
            if best and date and date in best["slug"]:
                break
        if best:
            break
    found = best
    _cache[slug] = (found, time.time())
    return found


_set_cache = {}


def set_market(us, n):
    """US 'set n winner' market for a moneyline market found by find():
    {'slug', 'long', 'short'} with the players named like the moneyline, or None.
    These are Yes/No props ("Will A win set 2 against B?"): Yes = A."""
    if not us or not us.get("event"):
        return None
    key = (us["slug"], n)
    if key in _set_cache:
        return _set_cache[key]
    found = None
    try:
        ev = _get(f"/v1/events/{us['event']}")
        ev = ev.get("event", ev)
        for m in ev.get("markets") or []:
            if m.get("sportsMarketType") != f"tennis_set_{n}_winner" or m.get("closed"):
                continue
            q = m.get("question", "")
            hit = re.search(r"Will (.+?) win set \d+ against (.+?)\?", q)
            if not hit:
                continue
            named, other = hit.group(1), hit.group(2)
            sides = m.get("marketSides") or []
            yes = next((x for x in sides if str(x.get("description", "")).lower() == "yes"), None)
            yes_long = bool(yes.get("long")) if yes is not None else True
            # map back to the moneyline's full names
            def full(x):
                return us["long"] if _same(x, us["long"]) else us["short"] if _same(x, us["short"]) else x
            named, other = full(named), full(other)
            found = {"slug": m["slug"], "long": named if yes_long else other,
                     "short": other if yes_long else named}
            break
    except Exception:
        found = None
    _set_cache[key] = found
    return found


def warm(slug, home, away):
    """Look the match up on US in the background before any alert, so an order
    doesn't have to wait for the search. Safe to call on every update."""
    hit = _cache.get(slug)
    if hit and (hit[0] is not None or time.time() - hit[1] < MISS_TTL):
        return
    with _wlock:
        if slug in _warming:
            return
        _warming.add(slug)

    def run():
        try:
            find(slug, home, away)
        except Exception:
            pass
        finally:
            with _wlock:
                _warming.discard(slug)
    threading.Thread(target=run, daemon=True).start()


def ask_for(us, player):
    """(ask, best_bid_long, best_offer_long, side) for buying `player` on Polymarket US."""
    d = _get(f"/v1/markets/{us['slug']}/book").get("marketData") or {}
    bids = [float(b["px"]["value"]) for b in d.get("bids") or []]
    offers = [float(o["px"]["value"]) for o in d.get("offers") or []]
    bid = max(bids) if bids else None
    offer = min(offers) if offers else None
    if d.get("state") not in (None, "MARKET_STATE_OPEN"):
        return None, bid, offer, d.get("state")
    if _same(player, us["long"]):
        return offer, bid, offer, "long"
    return (round(1 - bid, 4) if bid is not None else None), bid, offer, "short"


_ROUNDS = {}


def round_of(us):
    """Tournament round of a US match ("32", "16", "Quarterfinals", ...) from its event page, cached."""
    eid = (us or {}).get("event")
    if not eid:
        return ""
    if eid not in _ROUNDS:
        try:
            d = requests.get(f"{GATEWAY}/v1/events/{eid}", timeout=8).json().get("event") or {}
            _ROUNDS[eid] = str(((d.get("eventState") or {}).get("tennisState") or {}).get("round") or "")
        except Exception:
            return ""          # try again next time
    return _ROUNDS[eid]
