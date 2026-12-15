"""Grade the silent underdog paper test (data/paper_dogs_log.csv).

For each logged underdog buy, compare three ways to play it, $1 flat, 2% fee on wins:
  hold          hold to the end
  hold + stop   hold, but sell if the bid falls 30% below the entry price
  sell at fair  sell when the bid reaches the model's fair price, else hold
Run from the repo root:  python tools/grade_dogs.py
"""
import csv
import glob
from datetime import datetime

FEE = 0.98
STOP = 0.30


def T(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def main():
    snaps = {}
    for f in sorted(glob.glob("data/snapshots_*.csv")):
        for r in csv.DictReader(open(f)):
            snaps.setdefault(r["game_id"], []).append(r)
    win = {}
    for r in csv.DictReader(open("data/results.csv")):
        n = r["home"] if r["winner"] == "home" else r["away"] if r["winner"] == "away" else None
        if n:
            win[r["game_id"]] = n
    try:
        for r in csv.DictReader(open("data/resolved.csv")):
            win[r["slug"]] = r["winner"]
    except FileNotFoundError:
        pass
    tot = {"hold": 0.0, "stop": 0.0, "fair": 0.0}
    n = 0
    try:
        dogs = list(csv.DictReader(open("data/paper_dogs_log.csv")))
    except FileNotFoundError:
        print("no paper underdog bets logged yet")
        return
    for a in dogs:
        w = win.get(a["game"])
        if not w:
            continue
        p, fair, t0 = float(a["price"]), float(a["fair"]), T(a["time_utc"])
        rows = [r for r in snaps.get(a["game"], []) if T(r["time_utc"]) >= t0]
        if not rows:
            continue
        key = "home_bid" if rows[0]["home"].lower() == a["side"].lower() else "away_bid"
        bids = [float(r[key]) for r in rows if r[key]]
        won = w.lower() == a["side"].lower()
        hold = (1 / p - 1) * FEE if won else -1.0

        def sell(x):
            g = (x - p) / p
            return g * FEE if g > 0 else g

        stop = next((sell(b) for b in bids if b <= p * (1 - STOP)), hold)
        fairx = next((sell(b) for b in bids if b >= fair), hold)
        tot["hold"] += hold
        tot["stop"] += stop
        tot["fair"] += fairx
        n += 1
    print(f"graded {n} underdog paper bets ($1 flat)")
    print(f"  hold to end          {tot['hold']:+.2f}")
    print(f"  hold + 30% stop      {tot['stop']:+.2f}")
    print(f"  sell at fair value   {tot['fair']:+.2f}")
    if n < 40:
        print("  (under 40 bets: too few to trust)")


if __name__ == "__main__":
    main()
