#!/usr/bin/env python3
"""Pre-match favourite paper test: singles + 2-leg parlays with different matchups (Dec 27 2026).

Legs: ITF pre-match favourites at 70-90% (data/paper_prematch_v2_log.csv, plus the older
data/paper_prematch_log.csv with levels read from Polymarket titles, cached in data/titles_cache.json).
Price: the Polymarket US price when the leg was logged before the match started, else the
pre-match price the bot used. Parlay price = the legs' prices multiplied (fair; a real combo
quote would be worse). Each ticket is 1 unit. No bets are ever placed.

Writes data/prematch_parlay_report.md.  Run: python3 tools/prematch_report.py
"""
import csv
import itertools
import json
import os
import random
import re
import statistics
from collections import defaultdict

D = "data/"


def read(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def winners():
    w = {}
    for r in read(D + "results.csv"):
        if r.get("winner") in ("home", "away"):
            w[r["slug"]] = r[r["winner"]]
    for r in read(D + "resolved.csv"):
        w.setdefault(r["slug"], r.get("winner"))
    return w


def titles(slugs):
    cache_path = D + "titles_cache.json"
    cache = json.load(open(cache_path)) if os.path.exists(cache_path) else {}
    need = [s for s in slugs if s not in cache]
    if need:
        import requests
        for s in need:
            try:
                d = requests.get("https://gamma-api.polymarket.com/events", params={"slug": s}, timeout=10).json()
                cache[s] = (d[0].get("title") or "") if d else ""
            except Exception:
                pass
        json.dump(cache, open(cache_path, "w"))
    return cache


def started(score):
    return bool(re.search(r"[1-9]", score or ""))


def _last(name):
    n = (name or "").replace(",", " ").lower().split()
    return n


def us_prematch():
    """us_slug -> {checkpoint: (long name, short name, bid, offer)} from data/prematch_us_prices.csv."""
    out = defaultdict(dict)
    for r in read(D + "prematch_us_prices.csv"):
        try:
            out[r["us_slug"]][r["checkpoint"]] = (r["long"], r["short"], float(r["bid_long"]), float(r["offer_long"]))
        except (TypeError, ValueError):
            pass
    return out


def fav_price(snap, fav):
    """Price to buy the favourite from one snapshot (long: offer; short: 1 - bid)."""
    long_name, short_name, bid, offer = snap
    f = set(_last(fav))
    if f & set(_last(long_name)) and not f & set(_last(short_name)):
        return offer
    if f & set(_last(short_name)) and not f & set(_last(long_name)):
        return round(1 - bid, 4)
    return None


def legs():
    win = winners()
    usp = us_prematch()
    rows, seen = [], set()
    for r in read(D + "paper_prematch_v2_log.csv"):
        if r["game"] in seen:
            continue
        seen.add(r["game"])
        px = float(r["prior"])
        src, move = "pre", None
        snaps = usp.get(r.get("us_slug") or "", {})
        at = snaps.get("start") or snaps.get("15m")
        if at:
            p = fav_price(at, r["side"])
            if p and 0.5 < p < 0.97:
                px, src = p, "US"
                early = snaps.get("60m") or snaps.get("first")
                e = fav_price(early, r["side"]) if early else None
                move = round(p - e, 3) if e else None
        if src == "pre":
            try:
                us = float(r["us_ask"])
                if 0.5 < us < 0.97 and not started(r["score"]):
                    px, src = us, "US"
            except (TypeError, ValueError):
                pass
        rows.append(dict(game=r["game"], side=r["side"], px=px, level=r["level"] or "?", src=src, move=move,
                         t=r["time_utc"]))
    old = [r for r in read(D + "paper_prematch_log.csv") if r["game"] not in seen]
    tt = titles({r["game"] for r in old})
    for r in old:
        if r["game"] in seen:
            continue
        seen.add(r["game"])
        m = re.match(r"\s*([WM]\d{2,3})\b", tt.get(r["game"], ""))
        rows.append(dict(game=r["game"], side=r["side"], px=float(r["prior"]), level=m.group(1) if m else "?",
                         src="pre", move=None, t=r["time_utc"]))
    out = []
    for x in rows:
        w = win.get(x["game"])
        if w:
            x["won"] = w == x["side"]
            out.append(x)
    return sorted(out, key=lambda x: x["t"])


def roi(xs):
    return sum(((1 / x["px"] - 1) if x["won"] else -1) for x in xs) / len(xs) * 100 if xs else 0


def parlay(a, b):
    p = a["px"] * b["px"]
    return (1 / p - 1) if a["won"] and b["won"] else -1, p


def random_pairs(L, n=2000, seed=7):
    """Median result over many random pairings (each leg used once per pairing)."""
    rnd = random.Random(seed)
    rois, wins = [], []
    for _ in range(n):
        l = L[:]
        rnd.shuffle(l)
        res = [parlay(l[i], l[i + 1]) for i in range(0, len(l) - 1, 2)]
        if not res:
            return None
        rois.append(sum(r for r, _ in res) / len(res) * 100)
        wins.append(sum(r > -1 for r, _ in res) / len(res) * 100)
    return statistics.median(wins), statistics.median(rois), len(L) // 2


def cross_pairs(A, B, n=2000, seed=11):
    """Pair each leg of group A with a leg of group B (as many pairs as the smaller group)."""
    rnd = random.Random(seed)
    k = min(len(A), len(B))
    if k < 3:
        return None
    rois, wins, pays = [], [], []
    for _ in range(n):
        a, b = rnd.sample(A, k), rnd.sample(B, k)
        res = [parlay(x, y) for x, y in zip(a, b)]
        rois.append(sum(r for r, _ in res) / k * 100)
        wins.append(sum(r > -1 for r, _ in res) / k * 100)
        pays.append(statistics.mean(1 / p - 1 for _, p in res) * 100)
    return statistics.median(wins), statistics.median(rois), k, statistics.median(pays)


def main():
    L = legs()
    keep = [x for x in L if 0.75 <= x["px"] < 0.90 and x["level"] != "M15" and x["level"] != "W15"]
    lines = [f"# Pre-match favourites: singles + parlays (paper)\n",
             f"{len(L)} settled legs ({sum(x['src'] == 'US' for x in L)} at US prices). "
             "Parlay prices are fair (legs multiplied); real combo quotes would be worse.\n",
             "## Singles\n", "| Group | Record | ROI |", "|---|---|---|"]

    def single(name, xs):
        if xs:
            w = sum(x["won"] for x in xs)
            lines.append(f"| {name} | {w}-{len(xs) - w} | {roi(xs):+.1f}% |")
    single("All 70-90%", L)
    single("**Rule: 75-90%, no M15/W15**", keep)
    mv = [x for x in L if x.get("move") is not None]
    single("US price moved toward the favourite (+2c or more, last hour)", [x for x in mv if x["move"] >= .02])
    single("US price flat (within 2c)", [x for x in mv if abs(x["move"]) < .02])
    single("US price moved against the favourite (-2c or more)", [x for x in mv if x["move"] <= -.02])
    by = defaultdict(list)
    for x in L:
        by[x["level"]].append(x)
    for lv in sorted(by):
        single(lv, by[lv])
    lines += ["\n## 2-leg parlays (median of 2,000 random pairings)\n",
              "| Legs used | Tickets | Win rate | ROI |", "|---|---|---|---|"]
    for name, xs in (("All 70-90%", L), ("Rule: 75-90%, no M15/W15", keep),
                     ("Women only (rule)", [x for x in keep if x["level"].startswith("W")]),
                     ("Men only (rule)", [x for x in keep if x["level"].startswith("M")])):
        r = random_pairs(xs)
        if r:
            lines.append(f"| {name} | {r[2]} | {r[0]:.0f}% | {r[1]:+.1f}% |")
    lines += ["\n## Matchups between tournament types / prices (rule legs only)\n",
              "| Matchup | Tickets | Win rate | Avg payout | ROI |", "|---|---|---|---|---|"]
    groups = {
        "Women": [x for x in keep if x["level"].startswith("W")],
        "Men M25+": [x for x in keep if x["level"].startswith("M")],
        "Price 75-80": [x for x in keep if x["px"] < 0.80],
        "Price 80-90": [x for x in keep if x["px"] >= 0.80],
    }
    for a, b in (("Women", "Men M25+"), ("Price 75-80", "Price 80-90")):
        r = cross_pairs(groups[a], groups[b])
        if r:
            lines.append(f"| {a} + {b} | {r[2]} | {r[0]:.0f}% | +{r[3]:.0f}% | {r[1]:+.1f}% |")
    for a in ("Women", "Price 75-80", "Price 80-90"):
        r = random_pairs(groups[a])
        if r:
            lines.append(f"| {a} + {a} | {r[2]} | {r[0]:.0f}% | — | {r[1]:+.1f}% |")
    with open(D + "prematch_parlay_report.md", "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
