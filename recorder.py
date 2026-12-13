"""Record-only logger for live tennis: data for building a better live model.

Every minute, for every live tennis match the bot can see, it saves a row when
the score changes or a price moves 1c+:
    data/snapshots_YYYY-MM-DD.csv  score, both prices (buy + sell), pre-match
                                   price and the model's fair price
When a match ends it saves the final score and winner:
    data/results.csv
and both players' closing prices:
    data/closes.csv
Edge alerts are saved as paper bets in data/alerts_log.csv and side-market
alerts (set winner, total sets/games, set handicap) in data/side_alerts_log.csv
(by bot.py).
The workflow commits the data folder to the repo at the end of each run.
It never bets.
"""
import asyncio
import csv
import os
import time
from datetime import datetime, timezone

import closes
import model

DATA_DIR = "data"
EVERY = 60          # seconds between passes
MIN_MOVE = 0.01     # save a row if any price moves at least this much

SNAP_COLS = ["time_utc", "game_id", "slug", "tour", "home", "away", "score",
             "home_ask", "away_ask", "home_bid", "away_bid", "prior_home", "fair_home"]
RES_COLS = ["time_utc", "game_id", "slug", "tour", "home", "away", "final_score",
            "winner", "prior_home"]


def log(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), "[rec]", *a, flush=True)


def append(path, cols, row):
    os.makedirs(DATA_DIR, exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(cols)
        w.writerow([row.get(c, "") for c in cols])


def winner_of(sets):
    a = sum(1 for x, y in sets if x > y)
    b = sum(1 for x, y in sets if y > x)
    if a == 2:
        return "home"
    if b == 2:
        return "away"
    return "unclear"   # retirement / walkover / bad score


class Recorder:
    def __init__(self, bot, parse_sets, match_side, book):
        self.bot = bot
        self.parse_sets = parse_sets
        self.match_side = match_side
        self.book = book            # MarketBook class (ask / bid)
        self.last = {}              # game_id -> (score, prices)
        self.finished = set()

    def pass_once(self):
        now = datetime.now(timezone.utc)
        day = now.strftime("%Y-%m-%d")
        for gid, g in list(self.bot.games.items()):
            if gid in self.finished:
                continue
            slug = g.get("slug", "")
            info = self.bot.markets.lookup(slug) if slug else None
            if not info:
                continue
            home_idx = self.match_side(g.get("homeTeam", ""), info["outcomes"])
            if home_idx is None:
                continue
            tour = self.bot.tour_for(g, info)
            sets = self.parse_sets(g.get("score"))
            prior = self.bot.priors.get(gid)

            if g.get("ended"):
                self.finished.add(gid)
                if sets:
                    append(os.path.join(DATA_DIR, "results.csv"), RES_COLS, {
                        "time_utc": now.isoformat(timespec="seconds"), "game_id": gid,
                        "slug": slug, "tour": tour, "home": g.get("homeTeam"),
                        "away": g.get("awayTeam"),
                        "final_score": " ".join(f"{a}-{b}" for a, b in sets),
                        "winner": winner_of(sets),
                        "prior_home": round(prior, 4) if prior else ""})
                    closes.record_close(slug)  # closing prices, every match seen
                continue
            if not g.get("live") or sets is None:
                continue

            t_home, t_away = info["tokens"][home_idx], info["tokens"][1 - home_idx]
            prices = (self.book.ask(t_home), self.book.ask(t_away),
                      self.book.bid(t_home), self.book.bid(t_away))
            if None in prices[:2]:
                continue
            if prior is None:
                prior = self.bot.prior_for(g, info, home_idx)
            fair = model.live_match_prob(prior, tour, sets) if prior else None

            score = " ".join(f"{a}-{b}" for a, b in sets)
            old = self.last.get(gid)
            if old and old[0] == score and all(
                    p is None or q is None or abs(p - q) < MIN_MOVE
                    for p, q in zip(prices, old[1])):
                continue       # nothing changed
            self.last[gid] = (score, prices)
            append(os.path.join(DATA_DIR, f"snapshots_{day}.csv"), SNAP_COLS, {
                "time_utc": now.isoformat(timespec="seconds"), "game_id": gid,
                "slug": slug, "tour": tour, "home": g.get("homeTeam"),
                "away": g.get("awayTeam"), "score": score,
                "home_ask": prices[0], "away_ask": prices[1],
                "home_bid": prices[2] if prices[2] is not None else "",
                "away_bid": prices[3] if prices[3] is not None else "",
                "prior_home": round(prior, 4) if prior else "",
                "fair_home": round(fair, 4) if fair is not None else ""})

    async def loop(self, end_time):
        log("recorder started")
        while time.time() < end_time:
            try:
                await asyncio.to_thread(self.pass_once)
            except Exception as e:  # noqa
                log("recorder error", repr(e))
            await asyncio.sleep(EVERY)
