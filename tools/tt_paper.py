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
import math
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache

import tt_live   # real orders (only when TT_LIVE_ON exists and keys are set)
import notify    # phone push for placed bets

MIN_PRICE = float(os.environ.get("TT_MIN_PRICE", "0.50"))
MIN_EDGE = float(os.environ.get("TT_MIN_EDGE", "0.08"))
MAX_SPREAD = 0.06
# Bet types that were negative in the paper test stay paper only (user rule, Dec 28 2026)
PAPER_ONLY_LEAGUES = set(filter(None, os.environ.get("TT_PAPER_ONLY_LEAGUES", "setkamecz,setkawoua,ttelite").split(",")))
# live only in leagues that were positive in the paper test; anything new (e.g. czechligapro) stays paper
# Dec 30 2026 (user OK): TT Elite (Poland) back to paper only: 18-16 -22.9% paper, 2-3 live
LIVE_LEAGUES = set(filter(None, os.environ.get("TT_LIVE_LEAGUES", "setkameua,setkamemd").split(",")))
PAPER_ONLY_SETS = {int(x) for x in os.environ.get("TT_PAPER_ONLY_SETS", "5").split(",") if x.strip()}
# live (Dec 29 2026, user OK): pay up to the price that still leaves a 4c edge (was: real price + 1c with 6c
# edge; 63% of orders didn't fill). The paper signal still needs 8c+ at the snapshot price.
LIVE_MIN_EDGE = float(os.environ.get("TT_LIVE_MIN_EDGE", "0.04"))

# Dec 31 2026: user paused live set bets (TT_SET_LIVE_ON removed), paper only for now.
# Set winner bets live (Dec 29 2026, user OK after 94-52 +4.4% in paper): only while the file TT_SET_LIVE_ON
# exists (checked at every bet, delete it to stop). Same paper signal; skip prices of -300 or shorter (75c+,
# 7-5 -28% in paper); pay up to fair - 4c. Own daily stop and open-bet cap, log data/tt/live_set_orders.csv.
SET_MAX_PRICE = float(os.environ.get("TT_SET_MAX_PRICE", "") or 0.75)
# Dec 30 2026 (user OK): live set bets need a 12c+ edge (73-41 +7.2% at every price and in both halves;
# 8-12c was about break-even) and Moldova sets are paper only (17-13 -8.5%). Paper keeps the 8c rule.
SET_LIVE_MIN_EDGE = float(os.environ.get("TT_SET_LIVE_MIN_EDGE", "") or 0.12)
SET_PAPER_ONLY_LEAGUES = set(filter(None, os.environ.get("TT_SET_PAPER_ONLY_LEAGUES", "setkamemd").split(",")))
SET_DAILY_STOP = float(os.environ.get("TT_SET_DAILY_STOP", "") or 5)
SET_MAX_OPEN = int(os.environ.get("TT_SET_MAX_OPEN", "") or 3)
SET_ORDERS = "data/tt/live_set_orders.csv"
SET_ORDER_COLS = ["time_utc", "slug", "set_market", "set_no", "player", "side", "score", "fair", "price", "limit",
                  "qty", "status", "filled_shares", "fill_px", "note"]
GATEWAY = "https://gateway.polymarket.us"
# Dec 29 2026 (user OK): look at the price again ~1 s before a real order and skip if our side got 4c+
# cheaper. A sudden drop means the other player just won points the score feed hasn't shown yet: all 3
# live fills 4c+ under the price seen lost (Danyliuk, Ponomarenko, Chumak), all 9 winners filled within 3c.
RECHECK_WAIT = float(os.environ.get("TT_RECHECK_WAIT", "") or 1.0)
RECHECK_DROP = float(os.environ.get("TT_RECHECK_DROP", "") or 0.04)

# Dec 31 2026 (user OK): every bet live skipped is saved with the reason, and "realistic paper" counts only
# bets live could have bought (live rules passed, price still there ~1 s later; real fills use the real price).
SKIPS = "data/tt/live_skips.csv"
SKIP_COLS = ["time_utc", "type", "slug", "market", "player", "side", "set_no", "score", "fair", "price", "limit",
             "recheck_price", "reason"]
REAL_PAPER = "data/tt/realistic_bets.csv"
REAL_COLS = ["time_utc", "slug", "market", "league", "player", "side", "set_no", "score", "fair", "price", "source"]

FEE_THETA = 0.0695          # US API taker fee coefficient (same as tennis)
DIR = "data/tt"
BETS = f"{DIR}/paper_bets.csv"
SETTLED = f"{DIR}/paper_settled.csv"
PRIORS = f"{DIR}/paper_priors.csv"
SUMMARY = f"{DIR}/paper_summary.txt"
SET_BETS = f"{DIR}/paper_set_bets.csv"
SET_SETTLED = f"{DIR}/paper_set_settled.csv"
SET_SNAPS = f"{DIR}/set_snaps.csv"
SET_COLS = ["time_utc", "slug", "set_market", "set_no", "player", "side", "score", "prior", "fair", "price", "edge",
            "spread", "depth_shares"]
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
        self.taken_sets = {(r["slug"], int(r["set_no"]), r["side"]) for r in _read(SET_BETS)}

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
                self._maybe_live(slug, mslug, name, side, sa + sb + 1, fair, real, score)
                _write(BETS, BET_COLS, [t0.isoformat(), slug, slug.split("-")[0].replace("aec", ""), name, side, score,
                                        sa + sb + 1, self.prior[slug], round(fair, 4), round(price, 4), round(real, 4),
                                        round(edge, 4), round(spread, 4), round(depth, 2), ms])
                self.log("TT-PAPER", name, f"{score} fair {fair:.2f} price {real:.2f} (snap {price:.2f}) edge {edge*100:.1f}c")
        except Exception as e:  # noqa  (never break the recorder)
            self.log("tt paper error", repr(e))

    # ------------------------------------------------------------------ live (real orders)
    _match_result = {}          # market -> settlement (long side), only for matches without a final score

    def _recheck(self, mslug, side, seen):
        """(why to skip or None, price now or None). side: long/short (or yes/no)."""
        if RECHECK_WAIT <= 0:
            return None, seen
        time.sleep(RECHECK_WAIT)
        try:
            bid, offer = self.book_fn(mslug)[:2]
            now = float(offer) if side in ("long", "yes") else 1 - float(bid)
        except (TypeError, ValueError, IndexError):
            return "price recheck: no book", None
        if now <= seen - RECHECK_DROP + 1e-9:
            return f"price dropped {seen:.2f} -> {now:.2f} in {RECHECK_WAIT:.0f}s (news against us)", now
        return None, now

    def _skip(self, kind, slug, market, name, side, set_no, score, fair, real, limit, now, why):
        """Save why a real bet was not placed (never breaks the bot)."""
        try:
            _write(SKIPS, SKIP_COLS, [datetime.now(timezone.utc).isoformat(), kind, slug, market, name, side, set_no,
                                      score, round(fair, 4), round(real, 4), limit,
                                      "" if now is None else round(now, 4), why])
        except Exception as e:  # noqa
            self.log("tt skip log error", repr(e))

    def _realistic(self, slug, market, name, side, set_no, score, fair, price, source):
        try:
            _write(REAL_PAPER, REAL_COLS, [datetime.now(timezone.utc).isoformat(), slug, market,
                                           slug.split("-")[0].replace("aec", ""), name, side, set_no, score,
                                           round(fair, 4), round(price, 4), source])
        except Exception as e:  # noqa
            self.log("tt realistic log error", repr(e))

    def _long_payout(self, slug, market, res):
        """What one long share paid (1 / 0), from the final score, else Polymarket's own result; None = open."""
        wl = winner_long((res.get(slug) or {}).get("final_score"))
        return self._match_result.get(market) if wl is None else float(wl)

    def refresh_open(self, min_age=1200):
        """Ask Polymarket for the result of bets with no final score (the recorder can miss a match's end;
        those bets used to count as open for good and filled up the open-bet cap). Called about once a minute."""
        try:
            res = {r["slug"]: r for r in _read(f"{DIR}/rec_results.csv")}
            now = datetime.now(timezone.utc)
            todo = {}
            for o in [o for o in tt_live.rows() if float(o["filled_shares"] or 0) > 0] + _read(REAL_PAPER):
                if (o.get("market") and self._long_payout(o["slug"], o["market"], res) is None
                        and (now - datetime.fromisoformat(o["time_utc"])).total_seconds() >= min_age):
                    todo[o["market"]] = o["player"]
            for market, player in list(todo.items())[:10]:
                try:
                    r = tt_live.requests.get(f"{GATEWAY}/v1/markets/{market}/settlement",
                                             params={"_": time.time_ns()}, timeout=8)
                    v = r.json().get("settlement") if r.status_code == 200 else None
                    if v is not None:
                        self._match_result[market] = float(v)
                        self.log("TT result from Polymarket:", player, market, v)
                except Exception:  # noqa  (asked again next time)
                    pass
        except Exception as e:  # noqa
            self.log("tt refresh error", repr(e))

    def _live_state(self):
        """(open live bets, today's settled live P/L) from data/tt/live_orders.csv + results."""
        res = {r["slug"]: r for r in _read(f"{DIR}/rec_results.csv")}
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        open_n, day_pl = 0, 0.0
        for o in tt_live.rows():
            try:
                sh, px = float(o["filled_shares"] or 0), float(o["fill_px"] or 0)
            except ValueError:
                continue
            if sh <= 0:
                continue
            v = self._long_payout(o["slug"], o["market"], res)
            if v is None:
                open_n += 1
                continue
            pay = v if o["side"] == "long" else 1 - v
            if o["time_utc"][:10] == today:
                day_pl += sh * (pay - px) - FEE_THETA * sh * px * (1 - px)
        return open_n, day_pl

    def _maybe_live(self, slug, mslug, name, side, set_no, fair, real, score):
        league = slug.split("-")[0].replace("aec", "")
        why = None
        if league in PAPER_ONLY_LEAGUES or league not in LIVE_LEAGUES:
            why = f"paper only: league {league}"
        elif set_no in PAPER_ONLY_SETS:
            why = f"paper only: set {set_no}"
        # Dec 30 2026: pay at most 2c over the price the bot judged (thin books made orders buy up 8-12c)
        limit = min(math.floor((fair - LIVE_MIN_EDGE) * 100 + 1e-9) / 100, 0.96, round(real + 0.02, 2))
        if not why and limit < real:
            why = f"edge too small at the real price ({(fair - real) * 100:.1f}c)"
        now = None
        if not why:
            # recheck the price first even when the cap or stop blocks the bet, so realistic paper can count it
            block = None
            open_n, day_pl = self._live_state()
            if not tt_live.enabled():           # live bets off: realistic paper keeps running, nothing is sent
                block = "live bets are off"
            elif day_pl <= -tt_live.DAILY_STOP:
                block = f"daily stop (today {day_pl:+.2f})"
            elif open_n >= tt_live.MAX_OPEN:
                block = f"{open_n} bets already open"
            why, now = self._recheck(mslug, side, real)
            if block and not why:
                why = block
                if now <= limit + 1e-9:
                    self._realistic(slug, mslug, name, side, set_no, score, fair, now, "not sent: " + block)
        if why:
            self.log("TT-LIVE skip", name, why)
            self._skip("match", slug, mslug, name, side, set_no, score, fair, real, limit, now, why)
            return
        filled, px, note, qty = tt_live.buy(mslug, side, limit)
        tt_live.record(slug=slug, market=mslug, player=name, side=side, set_no=set_no, fair=round(fair, 4),
                       limit=limit, qty=qty, status="filled" if filled else "no fill", filled_shares=filled,
                       fill_px=px if px is not None else "", note=note[:240])
        if filled:
            self._realistic(slug, mslug, name, side, set_no, score, fair, px or limit, "real fill")
        self.log("TT-LIVE BET" if filled else "TT-LIVE no fill", name, score,
                 f"limit {limit:.2f} filled {filled} @ {px}", note[:80])
        if filled:
            notify.bet(f"TT BET: {name} {notify.american(px)}",
                       f"${filled * (px or limit):.2f} on {name} to win the match. Score {score or '0-0'}.")

    def live_summary(self):
        res = {r["slug"]: r for r in _read(f"{DIR}/rec_results.csv")}
        w = l = 0
        pl = staked = 0.0
        for o in tt_live.rows():
            try:
                sh, px = float(o["filled_shares"] or 0), float(o["fill_px"] or 0)
            except ValueError:
                continue
            v = self._long_payout(o["slug"], o["market"], res)
            if sh <= 0 or v is None:
                continue
            pay = v if o["side"] == "long" else 1 - v
            w += pay > 0.5
            l += pay <= 0.5
            staked += sh * px
            pl += sh * (pay - px) - FEE_THETA * sh * px * (1 - px)
        if w + l:
            return f"LIVE (real money): {w}-{l}  P/L ${pl:+.2f} on ${staked:.2f} bet ({pl / staked * 100:+.1f}%)"
        return "LIVE (real money): no settled bets yet"

    def realistic_summary(self):
        res = {r["slug"]: r for r in _read(f"{DIR}/rec_results.csv")}
        w = n = 0
        pl = 0.0
        for b in _read(REAL_PAPER):
            v = self._long_payout(b["slug"], b["market"], res)
            if v is None:
                continue
            px, pay = float(b["price"]), v if b["side"] == "long" else 1 - v
            n += 1
            w += pay > 0.5
            pl += pay / px - 1 - fee(px) / px
        if n:
            return f"REALISTIC PAPER (only bets live could buy, since Dec 31): {w}-{n - w}  ROI {pl / n * 100:+.1f}%"
        return "REALISTIC PAPER (only bets live could buy, since Dec 31): no settled bets yet"

    # ------------------------------------------------------------------ set winner markets (paper + live)
    def see_set(self, ev, set_market, set_no, yes_name, long_name, short_name, score, bid, offer, depth_bid,
                depth_offer):
        try:
            slug = ev.get("slug", "")
            if slug not in self.prior or bid == "" or offer == "":
                return
            bid, offer = float(bid), float(offer)
            if not 0 < bid < offer < 1:
                return
            sa, sb, x, y = parse(score)
            if sa + sb + 1 != set_no:
                return
            _write(SET_SNAPS, ["time_utc", "slug", "set_market", "set_no", "yes_player", "score", "bid", "offer"],
                   [datetime.now(timezone.utc).isoformat(), slug, set_market, set_no, yes_name, score, bid, offer])
            if offer - bid > MAX_SPREAD:
                return
            p = solve(self.prior[slug])
            yes_is_long = bool(set(yes_name.lower().replace(",", " ").split()) &
                               set(long_name.lower().replace(",", " ").split()))
            fair_long = p_set(x, y, p)
            fair_yes = fair_long if yes_is_long else 1 - fair_long
            for side, name, price, fair, depth in (("yes", yes_name, offer, fair_yes, depth_offer),
                                                   ("no", short_name if yes_is_long else long_name, 1 - bid,
                                                    1 - fair_yes, depth_bid)):
                key = (slug, set_no, side)
                if key in self.taken_sets or price < MIN_PRICE or fair - price < MIN_EDGE:
                    continue
                self.taken_sets.add(key)
                _write(SET_BETS, SET_COLS, [datetime.now(timezone.utc).isoformat(), slug, set_market, set_no, name, side,
                                            score, self.prior[slug], round(fair, 4), round(price, 4),
                                            round(fair - price, 4), round(offer - bid, 4), depth or 0])
                self.log("TT-SET-PAPER", name, f"set {set_no}", score, f"fair {fair:.2f} price {price:.2f}")
                self._maybe_live_set(slug, set_market, set_no, name, side, fair, price, score)
        except Exception as e:  # noqa
            self.log("tt set paper error", repr(e))

    # ------------------------------------------------------------------ set winner live (real orders)
    _set_result = {}

    def _set_settled(self, market):
        """1 / 0 once Polymarket has settled the set market, else None."""
        if market in self._set_result:
            return self._set_result[market]
        try:
            r = tt_live.requests.get(f"{GATEWAY}/v1/markets/{market}/settlement", timeout=8)
            v = float(r.json()["settlement"]) if r.status_code == 200 else None
        except Exception:  # noqa
            v = None
        if v is not None:
            self._set_result[market] = v
        return v

    def _live_set_state(self, rows):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        open_n, day_pl = 0, 0.0
        for o in rows:
            try:
                sh, px = float(o["filled_shares"] or 0), float(o["fill_px"] or 0)
            except ValueError:
                continue
            if sh <= 0:
                continue
            v = self._set_settled(o["set_market"])
            if v is None:
                open_n += 1
                continue
            won = (v >= 0.5) if o["side"] == "yes" else (v < 0.5)
            if o["time_utc"][:10] == today:
                day_pl += sh * ((1 if won else 0) - px) - FEE_THETA * sh * px * (1 - px)
        return open_n, day_pl

    def _maybe_live_set(self, slug, mslug, set_no, name, side, fair, real, score):
        try:
            if not (tt_live.enabled() and os.path.exists(os.path.join(tt_live.ROOT, "TT_SET_LIVE_ON"))):
                return
            why = None
            limit = min(math.floor((fair - LIVE_MIN_EDGE) * 100 + 1e-9) / 100, round(SET_MAX_PRICE - 0.01, 2),
                        round(real + 0.02, 2))      # Dec 30 2026: at most 2c over the price judged
            rows = _read(SET_ORDERS)
            league = slug.split("-")[0].replace("aec", "")
            if league in SET_PAPER_ONLY_LEAGUES:
                why = f"{league} sets are paper only"
            elif fair - real < SET_LIVE_MIN_EDGE - 1e-9:
                why = f"edge {(fair - real) * 100:.0f}c is under 12c (paper only)"
            elif real >= SET_MAX_PRICE:
                why = f"price {real:.2f} is -300 or shorter (filter)"
            elif limit < real:
                why = f"edge too small at the real price ({(fair - real) * 100:.1f}c)"
            elif any(r["set_market"] == mslug and r["side"] == side and float(r.get("filled_shares") or 0) > 0
                     for r in rows):
                why = "already bet this set"
            else:
                open_n, day_pl = self._live_set_state(rows)
                if day_pl <= -SET_DAILY_STOP:
                    why = f"daily stop (today {day_pl:+.2f})"
                elif open_n >= SET_MAX_OPEN:
                    why = f"{open_n} set bets already open"
            now = None
            if not why:
                why, now = self._recheck(mslug, side, real)
            if why:
                self.log("TT-SET-LIVE skip", name, f"set {set_no}", why)
                self._skip("set", slug, mslug, name, side, set_no, score, fair, real, limit, now, why)
                return
            filled, px, note, qty = tt_live.buy(mslug, "long" if side == "yes" else "short", limit)
            _write(SET_ORDERS, SET_ORDER_COLS,
                   [datetime.now(timezone.utc).isoformat(), slug, mslug, set_no, name, side, score, round(fair, 4),
                    round(real, 4), limit, qty, "filled" if filled else "no fill", filled, px if px is not None else "",
                    note[:240]])
            self.log("TT-SET-LIVE BET" if filled else "TT-SET-LIVE no fill", name, f"set {set_no}", score,
                     f"limit {limit:.2f} filled {filled} @ {px}", note[:80])
            if filled:
                notify.bet(f"TT SET BET: {name} set {set_no} {notify.american(px)}",
                           f"${filled * (px or limit):.2f} on {name} to win set {set_no}. Score {score or '0-0'}.")
        except Exception as e:  # noqa  (never break the recorder)
            self.log("tt set live error", repr(e))

    def settle_sets(self, results_path=f"{DIR}/rec_results.csv"):
        try:
            done = {(r["slug"], r["set_no"], r["side"]) for r in _read(SET_SETTLED)}
            res = {r["slug"]: r for r in _read(results_path)}
            g = defaultdict(lambda: [0, 0, 0.0])
            for b in _read(SET_BETS):
                k = (b["slug"], b["set_no"], b["side"])
                r = res.get(b["slug"])
                if k in done or not r:
                    continue
                sets = re.findall(r"(\d+)\s*-\s*(\d+)", r.get("final_score") or "")
                n = int(b["set_no"])
                if len(sets) < n or winner_long(r.get("final_score")) is None:
                    continue
                a, c = map(int, sets[n - 1])
                long_won_set = a > c
                yes_is_long = bool(set(b["player"].lower().replace(",", " ").split()) &
                                   set((r.get("long") or "").lower().replace(",", " ").split()))
                player_is_long = yes_is_long  # player column is the side we backed
                won = long_won_set if player_is_long else not long_won_set
                px = float(b["price"])
                pl = ((1 / px - 1) if won else -1) - fee(px) / px
                _write(SET_SETTLED, SET_COLS + ["won", "pl_per_1"], [b[c2] for c2 in SET_COLS] + [int(won), round(pl, 4)])
                done.add(k)
            for r in _read(SET_SETTLED):
                for key in ("ALL", f"set {r['set_no']}"):
                    v = g[key]
                    v[0] += int(r["won"])
                    v[1] += 1
                    v[2] += float(r["pl_per_1"])
            lines = ["", "SET WINNER (paper only):"]
            for k, (w, n, pl) in sorted(g.items(), key=lambda kv: (kv[0] != "ALL", kv[0])):
                lines.append(f"{k:24s} {w}-{n - w}  ROI {pl / n * 100:+.1f}%")
            return lines
        except Exception as e:  # noqa
            self.log("tt set settle error", repr(e))
            return []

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
        lines.append("")
        lines.append(self.live_summary())
        lines.append(self.realistic_summary())
        lines += self.settle_sets()
        with open(SUMMARY, "w") as f:
            f.write("\n".join(lines) + "\n")
