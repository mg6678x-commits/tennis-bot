"""Fill in missing match winners from Polymarket's own settlement.

The live recorder only saves a result if it sees the match end while a run is
going, and it marks retirements/odd scores as "unclear". This looks up every
alerted match (and every "unclear" result) on Polymarket and, once the
moneyline market has settled 1/0, saves the winner to data/resolved.csv.

Run it any time:  python resolve.py
The workflow runs it at the end of every bot run.
"""
import csv
import json
import os
import time

import requests

GAMMA = "https://gamma-api.polymarket.com"
OUT = "data/resolved.csv"
COLS = ["slug", "match", "winner", "loser", "source"]
ALERT_LOGS = ["data/alerts_log.csv", "data/decider_alerts_log.csv",
              "data/side_alerts_log.csv", "data/recovered/alerts_log.csv",
              # silent UTR logs, so their winners get filled in too
              "data/utr_alerts_log.csv", "data/utr_set1_alerts_log.csv",
              "data/utr_side_alerts_log.csv", "data/utr_decider_alerts_log.csv",
              "data/utr_paper_dogs_log.csv"]


def js(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return None
    return v


def rows(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def known():
    """Slugs that already have a clear winner."""
    done = {r["slug"] for r in rows(OUT)}
    for r in rows("data/results.csv"):
        if r.get("winner") in ("home", "away"):
            done.add(r["slug"])
    for r in rows("data/recovered/results.csv"):
        if r.get("winner"):
            done.add(r["slug"])
    return done


def wanted():
    slugs = []
    for p in ALERT_LOGS:
        slugs += [r.get("game") or r.get("slug") for r in rows(p)]
    slugs += [r["slug"] for r in rows("data/results.csv") if r.get("winner") == "unclear"]
    slugs += [r["slug"] for r in rows("data/closes.csv") if r.get("bet")]
    seen, out = set(), []
    for s in slugs:
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def settle(slug):
    try:
        r = requests.get(f"{GAMMA}/events", params={"slug": slug}, timeout=20)
        evs = r.json()
    except Exception:
        return None
    if not evs:
        return None
    ev = evs[0]
    for m in ev.get("markets", []):
        if (m.get("sportsMarketType") or "").lower() != "moneyline":
            continue
        outs, prices = js(m.get("outcomes")), js(m.get("outcomePrices"))
        if not (m.get("closed") and isinstance(outs, list) and isinstance(prices, list)
                and len(outs) == 2 and len(prices) == 2):
            return None
        try:
            p = [float(x) for x in prices]
        except Exception:
            return None
        if sorted(p) != [0.0, 1.0]:
            return None          # closed but not settled cleanly (e.g. 50/50 void)
        w = p.index(1.0)
        return {"slug": slug, "match": ev.get("title", ""), "winner": outs[w],
                "loser": outs[1 - w], "source": "polymarket"}
    return None


def main():
    done = known()
    todo = [s for s in wanted() if s not in done]
    new = 0
    os.makedirs("data", exist_ok=True)
    fresh = not os.path.exists(OUT)
    with open(OUT, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        if fresh:
            w.writeheader()
        for s in todo:
            res = settle(s)
            if res:
                w.writerow(res)
                new += 1
            time.sleep(0.3)
    print(f"resolve: {len(todo)} missing, {new} filled from Polymarket")


if __name__ == "__main__":
    main()
