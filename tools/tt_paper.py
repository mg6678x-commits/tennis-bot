"""Table tennis paper bot (Dec 27 2026). Never bets, never pushes.

Runs inside tools/tt_recorder.py. Model: the pre-match price sets each player's point-win
chance; the live score (sets + points, best of 5 to 11) gives a fair match price.
Paper rule (from the Dec 21-27 snapshot test): bet the player when
  - price is 50c+ (favourites only; under 30c lost badly, underdogs lost in most leagues)
  - fair - price >= 8c
  - spread <= 6c
one paper bet per match per player. At the signal the book is read again so the logged
price is the real US price at that moment (snapshots every ~10 s can be stale).

Files: data/tt/paper_bets.csv (signals), data/tt/paper_settled.csv (graded),
       data/tt/paper_summary.txt, data/tt/paper_priors.csv (pre-match prices, kept across restarts)
"""
import csv
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache

MIN_PRICE = float(os.environ.get("TT_MIN_PRICE", "0.50"))
MIN_EDGE = float(os.environ.get("TT_MIN_EDGE", "0.08"))
MAX_SPREAD = 0.06
FEE_THETA = 0.0695          # US API taker fee coefficient (same as tennis)
DIR = "data/tt"
BETS = f"{DIR}/paper_bets.csv"
SETTLED = f"{DIR}/paper_settled.csv"
PRIORS = f"{DIR}/paper_priors.csv"
SUMMARY = f"{DIR}/paper_summary.txt"
BET_COLS = ["time_utc", "slug", "league", "player", "side", "score", "set_no", "prior", "fair",
            "snap_price", "price", "edge", "spread", "depth_shares", "book_ms"]


@lru_cache(None)
def p_set(a, b, p):
    if a >= 11 and a - b >= 2:
        return 1.0
    if b >= 11 and b - a >= 2:
        return 0.0
    if a >= 10 and b >= 10 and a == b:
        return p * p / (p * p + (1 - p) * (1 - p))
    return p * p_set(a + 1, b, p) + (1 - p) * p_set(a, b + 1, p)


@lru_cache(None)
def p_match(sa, sb, a, b, p, need=3):
    if sa >= need:
        return 1.0
    if sb >= need:
        return 0.0
    s = p_set(a, b, p)
    return s * p_match(sa + 1, sb, 0, 0, p, need) + (1 - s) * p_match(sa, sb + 1, 0, 0, p, need)


@lru_cache(None)
def solve(target):
    lo, hi = 0.3, 0.7
    for _ in range(40):
        m = (lo + hi) / 2
        if p_match(0, 0, 0, 0, round(m, 4)) < target:
            lo = m
        else:
            hi = m
    return round((lo + hi) / 2, 4)


def parse(score):
    """'7-11, 11-9, 5-3' (long-short) -> sets won (long, short) and points in the live set."""
    sets = [(int(x), int(y)) for x, y in re.findall(r"(\d+)\s*-\s*(\d+)", score or "")]
    if not sets:
        return 0, 0, 0, 0
    sa = sb = 0
    for x, y in sets[:-1]:
        sa += x > y
        sb += y > x
    x, y = sets[-1]
    if (x >= 11 or y >= 11) and abs(x - y) >= 2:
        sa += x > y
        sb += y > x
        x = y = 0
    return sa, sb, x, y


def winner_long(final_score):
    sets = re.findall(r"(\d+)\s*-\s*(\d+)", final_score or "")
    a = sum(int(x) > int(y) for x, y in sets)
    b = sum(int(y) > int(x) for x, y in sets)
    if max(a, b) < 3 or a == b:
        return None
    return a > b


def fee(q):
    return FEE_THETA * q * (1 - q)


def _write(path, cols, row):
    os.makedirs(DIR, exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(cols)
        w.writerow(row)


def _read(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


class Paper:
    def __init__(self, book_fn, log=print):
        self.book_fn = book_fn          # slug -> (bid, offer, last, bid_qty, offer_qty)
        self.log = log
        self.prior = {r["slug"]: float(r["prior"]) for r in _read(PRIORS)}
        self.taken = {(r["slug"], r["side"]) for r in _read(BETS)}

    def see(self, ev, mslug, long_name, short_name, live, score, bid, offer, kind):
        """Called for every snapshot of a table tennis moneyline."""
        try:
            slug = ev.get("slug", "")
            if bid == "" or offer == "":
                return
            bid, offer = float(bid), float(offer)
            if not 0 < bid < offer < 1 or offer - bid > MAX_SPREAD:
                return
            sa, sb, x, y = parse(score)
            started = (sa, sb, x, y) != (0, 0, 0, 0)
            if slug not in self.prior and (kind == "pre" or not started):
                mid = round((bid + offer) / 2, 4)
                if 0.08 < mid < 0.92:
                    self.prior[slug] = mid
                    _write(PRIORS, ["slug", "prior", "time_utc"], [slug, mid, datetime.now(timezone.utc).isoformat()])
                return
            if kind != "live" or str(live) != "True" or not started or slug not in self.prior:
                return
            p = solve(self.prior[slug])
            fair_long = p_match(sa, sb, x, y, p)
            for side, name, price, fair in (("long", long_name, offer, fair_long),
                                            ("short", short_name, 1 - bid, 1 - fair_long)):
                if (slug, side) in self.taken or price < MIN_PRICE or fair - price < MIN_EDGE:
                    continue
                # read the book again: log the real price right now, not the snapshot
                t0 = datetime.now(timezone.utc)
                b2, o2, _, bq, oq = self.book_fn(mslug)
                ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                try:
                    real = float(o2) if side == "long" else 1 - float(b2)
                    depth = float(oq if side == "long" else bq or 0)
                    spread = float(o2) - float(b2)
                except (TypeError, ValueError):
                    continue
                self.taken.add((slug, side))
                edge = fair - real
                _write(BETS, BET_COLS, [t0.isoformat(), slug, slug.split("-")[0].replace("aec", ""), name, side, score,
                                        sa + sb + 1, self.prior[slug], round(fair, 4), round(price, 4), round(real, 4),
                                        round(edge, 4), round(spread, 4), round(depth, 2), ms])
                self.log("TT-PAPER", name, f"{score} fair {fair:.2f} price {real:.2f} (snap {price:.2f}) edge {edge*100:.1f}c")
        except Exception as e:  # noqa  (never break the recorder)
            self.log("tt paper error", repr(e))

    def settle(self, results_path=f"{DIR}/rec_results.csv"):
        """Grade every open paper bet that has a final score; rewrite the summary."""
        try:
            done = {(r["slug"], r["side"]) for r in _read(SETTLED)}
            res = {r["slug"]: r for r in _read(results_path)}
            for b in _read(BETS):
                k = (b["slug"], b["side"])
                r = res.get(b["slug"])
                if k in done or not r:
                    continue
                wl = winner_long(r.get("final_score"))
                if wl is None:
                    continue
                won = wl if b["side"] == "long" else not wl
                px = float(b["price"])
                pl = ((1 / px - 1) if won else -1) - fee(px) / px     # per $1 staked, after taker fee
                _write(SETTLED, BET_COLS + ["won", "pl_per_1", "final_score"],
                       [b[c] for c in BET_COLS] + [int(won), round(pl, 4), r.get("final_score")])
                done.add(k)
            self.summary()
        except Exception as e:  # noqa
            self.log("tt paper settle error", repr(e))

    def summary(self):
        rows = _read(SETTLED)
        g = defaultdict(lambda: [0, 0, 0.0])
        for r in rows:
            for key in ("ALL", "league " + r["league"], f"set {r['set_no']}",
                        "price " + ("70c+" if float(r["price"]) >= .7 else "50-70c")):
                v = g[key]
                v[0] += int(r["won"])
                v[1] += 1
                v[2] += float(r["pl_per_1"])
        lines = [f"TT paper bot ({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC): favourites {MIN_PRICE:.2f}+,"
                 f" edge {MIN_EDGE*100:.0f}c+, US prices re-read at the signal, after taker fee"]
        for k, (w, n, pl) in sorted(g.items(), key=lambda kv: (kv[0] != "ALL", kv[0])):
            lines.append(f"{k:24s} {w}-{n - w}  ROI {pl / n * 100:+.1f}%  ({pl:+.2f} per $1 bets)")
        open_n = len(_read(BETS)) - len(rows)
        lines.append(f"open: {open_n}")
        with open(SUMMARY, "w") as f:
            f.write("\n".join(lines) + "\n")
