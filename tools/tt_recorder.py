"""Paper recorder for table tennis (and Valorant) on Polymarket US. Never bets, never pushes.

Every ~10 s it lists live events for each tag on gateway.polymarket.us and saves, per match:
score/period/elapsed and the best bid/offer of the moneyline (quoted for the long player).
Every 60 s it also saves the price of matches starting within 20 min (pre-match prices).
When a match ends it writes its final score to results. Files (one per UTC day):
  data/<sport>/rec_YYYY-MM-DD.csv, data/<sport>/rec_results.csv, data/<sport>/rec_log.txt
"""
import csv
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

from tt_paper import Paper   # table tennis paper bot (no bets)

GATEWAY = "https://gateway.polymarket.us"
TAGS = [t.strip() for t in os.environ.get("REC_TAGS", "table-tennis,valorant").split(",") if t.strip()]
RUN_SECONDS = int(os.environ.get("REC_SECONDS", str(5 * 3600 + 40 * 60)))
LIVE_EVERY = 10
PRE_EVERY = 60
S = requests.Session()
POOL = ThreadPoolExecutor(max_workers=4)
PAPER = None
COLS = ["ts", "slug", "market", "kind", "start_utc", "long", "short", "live", "period", "elapsed",
        "score", "bid", "offer", "last"]


def folder(tag):
    return "data/tt" if tag == "table-tennis" else f"data/{tag}"


CALLS = {"ok": 0, "fail": 0, "429": 0, "stale": 0}   # stale = a cached answer came back (then asked again)


# Dec 30 2026: every gateway answer is cached by Cloudflare for up to 30 s (Cache-Control: max-age=30), so
# prices and scores could be 30 s old. A unique "_" parameter makes each call fresh (cf-cache-status MISS).
def get(path, params=None):
    for i in range(3):
        try:
            params = dict(params or {}, _=time.time_ns())
            r = S.get(GATEWAY + path, params=params, timeout=10)
            if r.status_code == 200 and r.headers.get("cf-cache-status") == "HIT" and i < 2:
                CALLS["stale"] += 1                 # guard: never use a cached price or score
                continue
            if r.status_code == 200:
                CALLS["ok"] += 1
                return r.json()
            if r.status_code == 429:
                CALLS["429"] += 1
                time.sleep(1.5 * (i + 1))
                continue
            break
        except Exception:
            time.sleep(0.5)
    CALLS["fail"] += 1
    return None


def fresh(ev, now, hours):
    """Live lists also return stale events stuck 'live' for months: keep recent starts only."""
    st = ev.get("startTime") or ev.get("startDate") or ""
    try:
        t = datetime.fromisoformat(st.replace("Z", "+00:00"))
    except ValueError:
        return False
    return now - timedelta(hours=hours) <= t <= now + timedelta(minutes=30)


def events(tag, **filters):
    out, offset = [], 0
    while offset < 1000:
        d = get("/v1/events", dict(tagSlug=tag, limit=100, offset=offset, **filters))
        evs = (d or {}).get("events") if isinstance(d, dict) else d
        if not evs:
            break
        out += evs
        if len(evs) < 100:
            break
        offset += 100
    return out


def moneyline(ev):
    for m in ev.get("markets") or []:
        if "MONEYLINE" in str(m.get("sportsMarketTypeV2", "")).upper() or \
                str(m.get("sportsMarketType", "")).endswith("match_winner"):
            sides = m.get("marketSides") or []
            lg = next((s for s in sides if s.get("long")), None)
            sh = next((s for s in sides if not s.get("long")), None)
            if lg and sh:
                return m["slug"], lg.get("description", ""), sh.get("description", "")
    return None


def book_full(slug):
    """(best bid, best offer, last trade, shares at best bid, shares at best offer) for the long side."""
    d = get(f"/v1/markets/{slug}/book")
    md = (d or {}).get("marketData") or {}
    lv = lambda lst: [(float(x["px"]["value"]), float(x.get("qty") or 0)) for x in lst or [] if x.get("px")]
    bids, offers = lv(md.get("bids")), lv(md.get("offers"))
    bb = max(bids) if bids else ("", "")
    bo = min(offers) if offers else ("", "")
    last = ((md.get("stats") or {}).get("lastTradePx") or {}).get("value", "")
    return bb[0], bo[0], last, bb[1], bo[1]


def book(slug):
    return book_full(slug)[:3]


def state(ev):
    st = ev.get("eventState") or {}
    g = lambda k: ev.get(k, st.get(k, ""))
    return g("live"), g("ended"), g("period"), g("elapsed"), g("score")


def write(path, row, cols):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(cols)
        w.writerow(row)


def snap(tag, evs, kind, now):
    day = now.strftime("%Y-%m-%d")
    path = f"{folder(tag)}/rec_{day}.csv"
    jobs = []
    for ev in evs:
        ml = moneyline(ev)
        if ml:
            jobs.append((ev, ml, POOL.submit(book, ml[0])))
    for ev, (mslug, lg, sh), fut in jobs:
        bid, offer, last = fut.result()
        live, ended, period, elapsed, score = state(ev)
        write(path, [now.isoformat(), ev.get("slug", ""), mslug, kind, ev.get("startTime") or ev.get("startDate", ""),
                     lg, sh, live, period, elapsed, score, bid, offer, last], COLS)
        if tag == "table-tennis" and PAPER:
            PAPER.see(ev, mslug, lg, sh, live, score, bid, offer, kind)
            if kind == "live" and str(live) == "True":
                set_check(ev, lg, sh, score)
    return len(jobs)


SET_EVERY = 30          # seconds between set-market checks per match
_last_set = {}


def set_check(ev, long_name, short_name, score):
    """Paper only: price the current set's winner market ('Will X win set N against Y?')."""
    slug = ev.get("slug", "")
    if time.time() - _last_set.get(slug, 0) < SET_EVERY or not ev.get("id"):
        return
    _last_set[slug] = time.time()
    try:
        from tt_paper import parse
        sa, sb, x, y = parse(score)
        n = sa + sb + 1
        if (sa, sb, x, y) == (0, 0, 0, 0) or n > 5:
            return
        full = (get(f"/v1/events/{ev['id']}") or {}).get("event") or {}
        m = next((m for m in full.get("markets") or [] if str(m.get("slug", "")).endswith(f"-sw{n}")), None)
        if not m:
            return
        q = re.match(r"\s*Will (.+?) win set (\d+) against (.+?)\?", m.get("question") or "")
        if not q or int(q.group(2)) != n:
            return
        bid, offer, _, bq, oq = book_full(m["slug"])
        PAPER.see_set(ev, m["slug"], n, q.group(1).strip(), long_name, short_name, score, bid, offer, bq, oq)
    except Exception as e:  # noqa
        print("set check error", slug, repr(e)[:100], flush=True)


def main():
    t0 = time.time()
    seen_live = {t: {} for t in TAGS}   # slug -> last event (to catch the end)
    done = {t: set() for t in TAGS}
    stats = {t: {"live_snaps": 0, "pre_snaps": 0, "results": 0, "errors": 0} for t in TAGS}
    for t in TAGS:
        os.makedirs(folder(t), exist_ok=True)
        rp = f"{folder(t)}/rec_results.csv"
        if os.path.exists(rp):
            with open(rp) as f:
                done[t] = {r["slug"] for r in csv.DictReader(f)}
    global PAPER
    if "table-tennis" in TAGS:
        PAPER = Paper(book_full, log=lambda *a: print(datetime.now(timezone.utc).strftime("%H:%M:%S"), *a, flush=True))
        PAPER.refresh_open()
        PAPER.settle()
    last_pre = 0.0
    while time.time() - t0 < RUN_SECONDS and not os.path.exists(".stop_requested"):   # autosave.py restart
        loop = time.time()
        now = datetime.now(timezone.utc)
        for t in TAGS:
            try:
                hrs = 4 if t == "table-tennis" else 10
                # ask the API for recent starts only: the plain live list is ~1000 stale events (10 pages
                # every 10s), which is what got us rate-limited
                live = [e for e in events(t, live="true",
                                          startTimeMin=(now - timedelta(hours=hrs)).isoformat(),
                                          startTimeMax=(now + timedelta(minutes=30)).isoformat())
                        if fresh(e, now, hrs)]
                stats[t]["live_snaps"] += snap(t, live, "live", now)
                cur = {e.get("slug"): e for e in live}
                # matches that left the live list: look them up once for the final score
                for slug in [s for s in seen_live[t] if s not in cur and s not in done[t]]:
                    d = events(t, slug=slug)
                    ev = d[0] if d else seen_live[t][slug]
                    lv, ended, period, elapsed, score = state(ev)
                    ml = moneyline(ev)
                    write(f"{folder(t)}/rec_results.csv",
                          [slug, ev.get("startTime") or ev.get("startDate", ""), ml[1] if ml else "",
                           ml[2] if ml else "", ended, score, now.isoformat()],
                          ["slug", "start_utc", "long", "short", "ended", "final_score", "seen_utc"])
                    done[t].add(slug)
                    stats[t]["results"] += 1
                    if t == "table-tennis" and PAPER:
                        PAPER.settle()
                    seen_live[t].pop(slug, None)
                seen_live[t].update(cur)
                if loop - last_pre >= PRE_EVERY:
                    pre = events(t, live="false", closed="false",
                                 startTimeMin=now.isoformat(),
                                 startTimeMax=(now + timedelta(minutes=20)).isoformat())
                    stats[t]["pre_snaps"] += snap(t, pre, "pre", now)
            except Exception as e:  # noqa
                stats[t]["errors"] += 1
                print("error", t, repr(e), flush=True)
        if loop - last_pre >= PRE_EVERY:
            last_pre = loop
            if PAPER:
                PAPER.refresh_open()        # results of bets whose match end was missed
            for t in TAGS:
                with open(f"{folder(t)}/rec_log.txt", "w") as f:
                    f.write(f"{now.isoformat()} {stats[t]} live_now={len(seen_live[t])} calls={CALLS}\n")
        time.sleep(max(0.5, LIVE_EVERY - (time.time() - loop)))


if __name__ == "__main__":
    main()
