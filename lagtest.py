"""Score-lag test (record only, no bets, no alerts).

Question: does Polymarket's price move before its own score feed updates?
- data/lag_scores_YYYY-MM-DD.csv: the exact time (to 0.01 s) each live tennis
  score change arrives on the sports feed.
- data/lag_prices_YYYY-MM-DD.csv: buy/sell prices of every live match, checked
  every 5 s with one batch request, saved only when a price changes.
Compare the two to see how many seconds the price leads (or trails) the score.
"""
import asyncio
import csv
import os
import time
from datetime import datetime, timezone

import requests

CLOB = "https://clob.polymarket.com"
EVERY = 5            # seconds between price checks
DATA_DIR = "data"
SCORE_COLS = ["time_utc", "ts", "slug", "old_score", "new_score"]
PRICE_COLS = ["time_utc", "ts", "slug", "outcome0", "bid0", "ask0", "bid1", "ask1"]


def _append(path, cols, row):
    new = not os.path.exists(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, cols)
        if new:
            w.writeheader()
        w.writerow(row)


def _day(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _iso(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds")


class LagLogger:
    def __init__(self, bot, log):
        self.bot = bot
        self.log = log
        self.scores = {}     # slug -> last score string seen
        self.last_px = {}    # slug -> last saved prices

    def on_game(self, g):
        """Call for every sports-feed update of a tennis game."""
        try:
            slug = g.get("slug")
            score = g.get("score")
            if not slug or score is None or not g.get("live") or g.get("ended"):
                return
            old = self.scores.get(slug)
            self.scores[slug] = score
            if old is None or old == score:
                return
            now = time.time()
            _append(os.path.join(DATA_DIR, f"lag_scores_{_day(now)}.csv"), SCORE_COLS, {
                "time_utc": _iso(now), "ts": round(now, 2), "slug": slug,
                "old_score": old, "new_score": score})
        except Exception as e:  # never break the bot
            self.log("lagtest score error", repr(e))

    def _live_tokens(self):
        out = {}
        for g in list(self.bot.games.values()):
            slug = g.get("slug")
            if not slug or not g.get("live") or g.get("ended"):
                continue
            info = self.bot.markets.lookup(slug)   # cached after the first call
            if info and len(info.get("tokens") or []) == 2:
                out[slug] = (info["outcomes"][0], info["tokens"])
        return out

    def _pass(self):
        games = self._live_tokens()
        if not games:
            return
        body = []
        for _, (_, toks) in games.items():
            for t in toks:
                body += [{"token_id": t, "side": "BUY"}, {"token_id": t, "side": "SELL"}]
        now = time.time()
        r = requests.post(f"{CLOB}/prices", json=body, timeout=10)
        if r.status_code != 200:
            self.log("lagtest prices http", r.status_code)
            return
        d = r.json()
        for slug, (name0, (t0, t1)) in games.items():
            p0, p1 = d.get(t0) or {}, d.get(t1) or {}
            # CLOB naming: BUY = best bid, SELL = best ask
            row = (p0.get("BUY"), p0.get("SELL"), p1.get("BUY"), p1.get("SELL"))
            if row == self.last_px.get(slug) or row[1] is None:
                continue
            self.last_px[slug] = row
            _append(os.path.join(DATA_DIR, f"lag_prices_{_day(now)}.csv"), PRICE_COLS, {
                "time_utc": _iso(now), "ts": round(now, 2), "slug": slug, "outcome0": name0,
                "bid0": row[0], "ask0": row[1], "bid1": row[2], "ask1": row[3]})

    async def loop(self, end_time):
        self.log("lagtest started")
        while time.time() < end_time:
            t0 = time.time()
            try:
                await asyncio.to_thread(self._pass)
            except Exception as e:
                self.log("lagtest error", repr(e))
            await asyncio.sleep(max(0.5, EVERY - (time.time() - t0)))
