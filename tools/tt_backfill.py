"""Download past table tennis (Setka Cup etc.) markets from global Polymarket for backtests.

Writes data/tt/markets.csv (one row per settled match: league, start, players, winner, final
score if listed) and data/tt/prices.csv (minute prices of player 1 from 30 min before start to
the end). Resumable: matches already in markets.csv are skipped. Run by .github/workflows/tt-backfill.yml.
"""
import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
TAG = os.environ.get("TT_TAG", "table-tennis")      # e.g. table-tennis, valorant
OUT = "data/tt" if TAG == "table-tennis" else f"data/{TAG}"
DAYS = int(os.environ.get("TT_DAYS", "30"))
MAX_MATCHES = int(os.environ.get("TT_MAX", "6000"))
S = requests.Session()


def get(url, params=None, tries=4):
    for i in range(tries):
        try:
            r = S.get(url, params=params, timeout=20)
            if r.status_code == 429:
                time.sleep(2 + 3 * i)
                continue
            r.raise_for_status()
            return r.json()
        except Exception:
            time.sleep(1 + 2 * i)
    return None


def ts(s):
    s = (s or "").replace(" ", "T").replace("+00", "+00:00").replace("Z", "+00:00")
    if s.endswith("+00:00:00"):
        s = s[:-3]
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def main():
    os.makedirs(OUT, exist_ok=True)
    mpath, ppath = f"{OUT}/markets.csv", f"{OUT}/prices.csv"
    done = set()
    if os.path.exists(mpath):
        with open(mpath) as f:
            done = {r["slug"] for r in csv.DictReader(f)}
    mnew, pnew = not os.path.exists(mpath), not os.path.exists(ppath)
    mf, pf = open(mpath, "a", newline=""), open(ppath, "a", newline="")
    mw, pw = csv.writer(mf), csv.writer(pf)
    if mnew:
        mw.writerow(["slug", "league", "start_utc", "p1", "p2", "winner", "score", "volume"])
    if pnew:
        pw.writerow(["slug", "ts", "p1_price"])
    cutoff = datetime.now(timezone.utc) - timedelta(days=DAYS)
    from collections import Counter
    stats = Counter()

    def diag(n, start=None):
        with open(f"{OUT}/backfill_log.txt", "w") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat()} saved={n} pages_offset={offset} "
                    f"last_start={start} {dict(stats)}\n")
    offset, n, t0 = 0, 0, time.time()
    while n < MAX_MATCHES and time.time() - t0 < 240 * 60:
        evs = get(f"{GAMMA}/events", {"closed": "true", "tag_slug": TAG, "limit": 100,
                                       "offset": offset, "order": "endDate", "ascending": "false"})
        stats["pages"] += 1
        if not evs:
            stats["empty_page"] += 1
            break
        offset += len(evs)
        stop = False
        for ev in evs:
            for m in ev.get("markets") or []:
                if m.get("sportsMarketType") not in (None, "moneyline") or m["slug"] in done:
                    continue
                start = ts(m.get("gameStartTime") or ev.get("startDate"))
                if start is None:
                    continue
                if start < cutoff:
                    stop = True
                    continue
                try:
                    outs = json.loads(m["outcomes"])
                    prices = json.loads(m["outcomePrices"])
                    toks = json.loads(m["clobTokenIds"])
                except Exception:
                    continue
                if len(outs) != 2 or prices not in (["1", "0"], ["0", "1"]):
                    stats["not_settled"] += 1
                    continue                       # not cleanly settled
                winner = outs[0] if prices[0] == "1" else outs[1]
                lo = int((start - timedelta(minutes=30)).timestamp())
                hi = int((start + timedelta(hours=2 if TAG == "table-tennis" else 6)).timestamp())
                pts = []
                for params in ({"market": toks[0], "fidelity": 1, "startTs": lo, "endTs": hi},
                               {"market": toks[0], "interval": "max", "fidelity": 1},
                               {"market": toks[0], "interval": "max", "fidelity": 10}):
                    hist = get(f"{CLOB}/prices-history", params)
                    pts = [p for p in ((hist or {}).get("history") or []) if lo <= int(p.get("t", 0)) <= hi]
                    if pts:
                        break
                stats["no_prices" if not pts else "ok"] += 1
                league = m["slug"].split("-")[0]
                mw.writerow([m["slug"], league, start.isoformat(), outs[0], outs[1], winner,
                             ev.get("score", ""), m.get("volume", "")])
                for p in pts:
                    pw.writerow([m["slug"], p.get("t"), p.get("p")])
                done.add(m["slug"])
                n += 1
                mf.flush(); pf.flush()
                if n % 50 == 0:
                    diag(n, start)
        if stop:
            break
    diag(n)
    mf.close(); pf.close()
    print("done", n, "new matches", dict(stats))


if __name__ == "__main__":
    sys.exit(main())
