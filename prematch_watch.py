"""Pre-match US price capture (Dec 28 2026). Never bets.

Every 3 minutes: list Polymarket US tennis events starting within the next 90 minutes (or that
started in the last 10), and record each match-winner market's US book at 4 checkpoints:
first seen, 60 min before, 15 min before, and at the start. Used by tools/prematch_report.py
for the pre-match favourite / parlay paper test (real US prices + line movement).

Output: data/prematch_us_prices.csv
"""
import csv
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

import prematch_live

GATEWAY = "https://gateway.polymarket.us"
OUT = "data/prematch_us_prices.csv"
COLS = ["time_utc", "us_slug", "event_slug", "title", "start_utc", "mins_to_start", "checkpoint", "long", "short",
        "bid_long", "offer_long", "live"]
POLL = 180
CHECKPOINTS = (("first", 1e9), ("60m", 60), ("15m", 15), ("start", 0))
_done = {}          # us_slug -> set of checkpoints written
_lock = threading.Lock()


# Dec 30 2026: every gateway answer is cached by Cloudflare for up to 30 s (Cache-Control: max-age=30), so
# prices and scores could be 30 s old. A unique "_" parameter makes each call fresh (cf-cache-status MISS).
def _get(path, params=None):
    r = requests.get(GATEWAY + path, params=dict(params or {}, _=time.time_ns()), timeout=10)
    if r.headers.get("cf-cache-status") == "HIT":   # guard: a cached answer slipped through, ask once more
        r = requests.get(GATEWAY + path, params=dict(params or {}, _=time.time_ns() + 1), timeout=10)
    r.raise_for_status()
    return r.json()


def _events(now):
    out, off = [], 0
    while off < 500:
        d = _get("/v1/events", {"tagSlug": "tennis", "limit": 100, "offset": off,
                                 "startTimeMin": (now - timedelta(minutes=10)).isoformat(),
                                 "startTimeMax": (now + timedelta(minutes=90)).isoformat()})
        ev = d.get("events") or []
        out += ev
        if len(ev) < 100:
            break
        off += 100
    return out


def _book(slug):
    md = _get(f"/v1/markets/{slug}/book").get("marketData") or {}
    px = lambda lst, f: f(float(x["px"]["value"]) for x in lst) if lst else ""
    return px(md.get("bids"), max), px(md.get("offers"), min)


def _write(row):
    os.makedirs("data", exist_ok=True)
    new = not os.path.exists(OUT)
    with _lock, open(OUT, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(COLS)
        w.writerow(row)


def poll_once(log=print):
    now = datetime.now(timezone.utc)
    n = 0
    for ev in _events(now):
        try:
            st = datetime.fromisoformat((ev.get("startTime") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        mins = (st - now).total_seconds() / 60
        for m in ev.get("markets") or []:
            sides = m.get("marketSides") or []
            slug = str(m.get("slug", ""))
            if len(sides) != 2 or not slug.startswith("aec-") or m.get("closed"):
                continue
            names = [s.get("description", "") for s in sides]
            if any(" - " in x or "/" in x for x in names):
                continue                                   # doubles
            done = _done.setdefault(slug, set())
            due = [c for c, lim in CHECKPOINTS if c not in done and mins <= lim]
            if not due:
                continue
            cp = due[-1]                                  # the latest checkpoint we've reached
            done.update(due)
            long_side = next((s for s in sides if s.get("long")), sides[0])
            short_side = next((s for s in sides if s is not long_side), sides[1])
            try:
                bid, offer = _book(slug)
            except Exception:
                continue
            _write([now.isoformat(), slug, ev.get("slug", ""), ev.get("title", ""), st.isoformat(), round(mins, 1),
                    cp, long_side.get("description", ""), short_side.get("description", ""), bid, offer,
                    ev.get("live", "")])
            n += 1
            try:
                prematch_live.consider(ev, m, mins, bid, offer, log)
            except Exception as e:  # noqa  (never break the watcher)
                log("prematch live error", repr(e)[:120])
    if n:
        log(f"prematch US prices: {n} snapshots")


def start(log=print):
    def run():
        while True:
            try:
                poll_once(log)
            except Exception as e:  # noqa
                log("prematch watch error", repr(e)[:120])
            time.sleep(POLL)
    threading.Thread(target=run, daemon=True, name="prematch_watch").start()


if __name__ == "__main__":
    poll_once()
