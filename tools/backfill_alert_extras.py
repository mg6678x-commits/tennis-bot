"""One-off: rebuild the extra alert details for alerts logged before Dec 15 2026
from the snapshot files, into data/alerts_extras_backfill.csv (serving is unknown)."""
import csv
import glob
import re
import sys
from datetime import datetime

sys.path.insert(0, ".")
from bot import level_of  # noqa: E402


def T(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


snaps, titles = {}, {}
for f in sorted(glob.glob("data/snapshots_*.csv")):
    for r in csv.DictReader(open(f)):
        snaps.setdefault(r["game_id"], []).append(r)
for p in ("data/resolved.csv", "data/recovered/results.csv"):
    try:
        for r in csv.DictReader(open(p)):
            titles[r["slug"]] = r["match"]
    except FileNotFoundError:
        pass
import requests  # noqa: E402


def title_of(slug):
    if slug not in titles:
        try:
            ev = requests.get("https://gamma-api.polymarket.com/events",
                              params={"slug": slug}, timeout=20).json()
            titles[slug] = ev[0].get("title", "") if ev else ""
        except Exception:
            titles[slug] = ""
    return titles[slug]


cols = ["time_utc", "game", "side", "level", "pre_match", "sets_won", "games_diff",
        "tiebreak", "price_5m_before"]
out = []
for a in csv.DictReader(open("data/alerts_log.csv")):
    if a.get("level"):
        continue
    g, t0 = a["game"], T(a["time_utc"])
    rows = snaps.get(g, [])
    home = rows[0]["home"].lower() == a["side"].lower() if rows else None
    sets = [tuple(int(x) for x in s.split("-")) for s in a["score"].split()]
    mine = [(x, y) if home is not False else (y, x) for x, y in sets]
    done, cur = mine[:-1], mine[-1]
    won = sum(x > y for x, y in done)
    pre = next((float(r["prior_home"]) for r in rows if r["prior_home"]), None)
    if pre is not None and home is False:
        pre = 1 - pre
    before = [r for r in rows if (t0 - T(r["time_utc"])).total_seconds() >= 300]
    b5 = ""
    if before:
        r = before[-1]
        b5 = r["home_ask"] if home else r["away_ask"]
    out.append([a["time_utc"], g, a["side"], level_of(title_of(g), g),
                "" if pre is None else round(pre, 4), f"{won}-{len(done) - won}",
                cur[0] - cur[1], "yes" if min(cur) >= 6 else "no", b5])
with open("data/alerts_extras_backfill.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(cols)
    w.writerows(out)
print(f"backfilled {len(out)} alerts")
