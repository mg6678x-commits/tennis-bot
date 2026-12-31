"""Polymarket live tennis edge alerts -> ntfy push notifications.

MODE=discover : listen for ~20 min, then send ONE summary push showing what the
                Polymarket sports feed and market structure really look like.
MODE=alert    : watch live tennis games, compare model fair odds with the live
                market price, push an alert when your edge rules are met.

Needs: NTFY_TOPIC (secret). Optional: ODDSPAPI_KEY (Pinnacle check, sharp.py),
MODE, RUN_SECONDS, DISCOVER_SECONDS.
Alert-only. It never places bets.
"""
import asyncio
import csv
import json
import math
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
import websockets

import closes
import model
import recorder
import lagtest
import live_orders
import shadow
import sharp
import us_market
import prematch_watch

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
MODE = os.environ.get("MODE", "discover").strip().lower()
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", str(5 * 3600 + 50 * 60)))
STOP_FILE = ".stop_requested"   # Dec 29 2026: tools/autosave.py creates it to restart the bot on new code
# (the phone app's data, data/dashboard/bets.csv, is built by tools/dash_export.py before each autosave)
DISCOVER_SECONDS = int(os.environ.get("DISCOVER_SECONDS", "1200"))
TENNIS_WORDS = [w.strip() for w in os.environ.get(
    "TENNIS_LEAGUES", "atp,wta,itf,tennis,challenger,utr").lower().split(",")]
ELO_FILE = os.environ.get("ELO_FILE", "Challenger_Elo_ratings.csv")
ALERT_LOG = "data/alerts_log.csv"  # paper bets, committed to the repo
ALERT_COLS = ["time_utc", "game", "side", "score", "fair", "price", "edge", "stake",
              "level", "pre_match", "sets_won", "games_diff", "tiebreak", "serving",
              "price_5m_before"]
PAPER_PREMATCH_LOG = "data/paper_prematch_log.csv"  # silent test (Dec 19 2026): ITF pre-match favorites at 70-90%
# Dec 27 2026 (user OK): same test with level, title and the Polymarket US price, for the
# singles + parlay paper test (tools/prematch_report.py). Never bets.
PAPER_PREMATCH_V2_LOG = "data/paper_prematch_v2_log.csv"
PREMATCH_V2_COLS = ["time_utc", "game", "side", "prior", "score", "level", "tour", "title", "us_slug", "us_ask",
                    "us_bid_long", "us_offer_long"]
PAPER_FILTERED_LOG = "data/paper_filtered_log.csv"   # Dec 29 2026: W35 / first-round edge alerts (paper only)
EDGE_SKIP_LEVELS = set(filter(None, os.environ.get("EDGE_SKIP_LEVELS", "W35").split(",")))
EDGE_SKIP_R32 = os.environ.get("EDGE_SKIP_R32", "1") == "1"
PAPER_SET2_TIGHT_LOG = "data/paper_set2_tight_log.csv"  # skipped (Dec 24 2026): won set 1, level/behind in set 2
PAPER_DOG45_LOG = "data/paper_dogs45_log.csv"       # silent test (Dec 19 2026): live underdogs 45-50c with 12%+ edge
PAPER_DOG_LOG = "data/paper_dogs_log.csv"  # silent test: old underdog rule + 30% stop, no phone alert
PRIOR_FILE = "prior_cache.json"
MAX_EDGE = 0.25  # edges above this are treated as bad data, not bets
# Testing phase: every alert says $1.05 until we have 30-40 graded bot bets.
TEST_STAKE = float(os.environ.get("TEST_STAKE", "1.05"))
# Levels held at a flat $1.05 whatever the edge (M15 and W15 added Dec 17 2026).
FLAT_STAKE_LEVELS = ("M15", "W15")


def cap_stake(stake, title, slug):
    return min(stake, 1.05) if level_of(title, slug) in FLAT_STAKE_LEVELS else stake


def stake_txt(stake):
    if TEST_STAKE and stake > TEST_STAKE:
        return f"Stake ${TEST_STAKE:.2f} (test phase; rules say ${stake:.2f})"
    return f"Stake ${stake:.2f}"

SPORTS_WS = "wss://sports-api.polymarket.com/ws"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
FEE = 0.02

SKIP_WORDS = ("next gen", "nextgen", "fast4", "fast 4")
SIDE_LOG = "data/side_alerts_log.csv"
# Third-set alert: a 75%+ favorite won set 1, lost set 2, and is now cheap.
# (favorite's pre-match chance from, how often they won set 3, highest price to pay)
# From about 7,400 finished matches, Oct-Dec 2026. Prices are 8 points under the win rate.
DECIDER_LOG = "data/decider_alerts_log.csv"
SET1_LOG = "data/set1_alerts_log.csv"      # set 1 winner at 70-95c, right after set 1
SET1_RANGE = (0.70, 0.95)
# Set 1 winner phone alerts turned off Dec 17 2026 (priced about right: won 86.5% at 87c).
# Still logged silently for the record; no push and no test order.
SET1_PUSH = False
# Set 3 (decider) bets off (user, Dec 19 2026): 14-10 -$2.59; alert said ~73%, actual 58% vs 62% price.
# Still logged; the edge check keeps running for that match.
SET3_BET = False
# Set 2 winner bets (user, Dec 20 2026): logged set 2 winner alerts went 17-4 +26% (Challenger
# and WTA, the matches with set markets on Polymarket US). Flat smallest stake; one per match.
SET2_BET = True
DECIDER_BANDS = ((0.90, 0.86, 0.78), (0.83, 0.71, 0.63), (0.75, 0.64, 0.56))
BEST_OF_5 = ("australian open", "wimbledon", "us open", "french open", "roland garros", "davis cup")
SIDE_KINDS = ("tennis_first_set_winner", "tennis_set_winner", "tennis_set_totals",
              "tennis_match_totals", "tennis_set_handicap")


# UTR matches: watched and logged like the rest, but never pushed to the phone.
# Their paper bets go to data/utr_*.csv instead of the normal logs.
# W15 matches: fully silent again from Dec 23 2026 (user: "Turn w15 off"). Still logged as paper in data/w15_*.
SILENT_PREFIXES = ("utr-",)
SILENT_LEVELS = ("W15",)
_SILENT_SLUGS = {}   # slug -> "w15" (filled when the market is looked up)


def silent_kind(slug):
    s = str(slug or "").lower()
    if s.startswith(SILENT_PREFIXES):
        return "utr"
    if s.startswith("wta-"):
        return "wta"      # WTA silenced Dec 15 2026 until it has its own results
    return _SILENT_SLUGS.get(s)


def is_silent(slug):
    return silent_kind(slug) is not None


def edge_silent(slug):
    """W15 edge alerts are silent again (no push, no bet) from Dec 23 2026; set W15_EDGE=1 to undo."""
    if os.environ.get("W15_EDGE", "0") == "1":
        return silent_kind(slug) not in (None, "w15")
    return silent_kind(slug) is not None


def log_path(path, slug):
    """Normal log for real alerts; data/<utr|w15>_<name> for silent matches."""
    kind = silent_kind(slug)
    if kind:
        return os.path.join(os.path.dirname(path), f"{kind}_" + os.path.basename(path))
    return path


def level_of(title, slug):
    """Tournament level: W15/M25/... for ITF, else Challenger/ATP/WTA/UTR."""
    kind = silent_kind(slug)
    if kind == "w15":
        return "W15"
    if kind == "utr":
        return "UTR"
    m = re.match(r"\s*([WM]\d{2,3})\b", title or "")
    if m:
        return m.group(1)
    s = (slug or "").lower()
    if s.startswith("wta-"):
        return "WTA 125" if "125" in (title or "") else "WTA"
    return "Challenger" if s.startswith("atp-") else "?"


def migrate_alert_log():
    """Give the old alert log the new columns (old rows get blanks)."""
    if not os.path.exists(ALERT_LOG):
        return
    with open(ALERT_LOG, newline="") as f:
        rows = list(csv.reader(f))
    if not rows or rows[0] == ALERT_COLS:
        return
    head = rows[0]
    with open(ALERT_LOG, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(ALERT_COLS)
        for r in rows[1:]:
            d = dict(zip(head, r))
            w.writerow([d.get(c, "") for c in ALERT_COLS])


def logit(p):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def unlogit(x):
    return 1 / (1 + math.exp(-x))


# ------------------------------------------------------------------ utils
def log(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), *a, flush=True)


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z ]", " ", s).split()


def push(title, body, priority="default", url=None, order=False):
    """Phone push. With live trading on, only placed bets are pushed (order=True);
    every other alert is still logged and recorded, just not sent to the phone."""
    if live_orders.mute_alerts() and not order:
        log("MUTED (live: only placed bets are pushed):", title)
        return
    if not NTFY_TOPIC:
        log("NO NTFY_TOPIC SET:", title, body)
        return
    # Stamp the send time so a late-arriving alert is easy to spot (Eastern time)
    sent = datetime.now(timezone.utc) - timedelta(hours=5)
    stamp = sent.strftime('%I:%M %p').lstrip('0')
    body = (f"Placed {stamp} ET.\n" if order else
            f"Sent {stamp} ET. Ignore if more than 5 min old.\n") + body
    headers = {"Title": title.encode("ascii", "ignore").decode(),
               "Priority": priority, "Tags": "tennis"}
    if url:  # tap the alert (or its button) to open the market
        headers["Click"] = url
        headers["Actions"] = f"view, Open market, {url}"
    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=body.encode("utf-8"),
            headers=headers,
            timeout=15,
        )
    except Exception as e:  # noqa
        log("push failed", e)


def get_json(url, params=None):
    try:
        r = requests.get(url, params=params, timeout=15)
        if r.status_code == 200:
            return r.json()
        log("HTTP", r.status_code, url)
    except Exception as e:  # noqa
        log("GET failed", url, e)
    return None


def js(v):
    """Gamma returns some list fields as JSON strings."""
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return v
    return v


# --------------------------------------------------------------- Elo file
def load_elo():
    players = {}
    if not os.path.exists(ELO_FILE):
        return players
    with open(ELO_FILE, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            toks = norm(r.get("Player", ""))
            if not toks:
                continue
            def num(k):
                try:
                    return float(r.get(k) or "")
                except ValueError:
                    return None
            players.setdefault(toks[-1], []).append({
                "toks": toks, "overall": num("Overall Elo"),
                "hard": num("Hard rating"), "clay": num("Clay rating")})
    return players


def find_elo(players, name, surface):
    toks = norm(name)
    if not toks:
        return None
    cands = players.get(toks[-1], [])
    if len(toks) > 1:  # use first name / initial when available
        cands = [c for c in cands if c["toks"][0][0] == toks[0][0]]
    if len(cands) != 1:  # none or ambiguous (look-alike names) -> no Elo
        return None
    c = cands[0]
    if c["overall"] is None:
        return None
    surf = c.get(surface)
    return (c["overall"] + surf) / 2 if surf else c["overall"]


# ------------------------------------------------------------ score parse
def set_done(a, b):
    return (a >= 6 and a - b >= 2) or (b >= 6 and b - a >= 2) or sorted((a, b)) == [6, 7]


def parse_sets(score):
    """Return list of (gamesHome, gamesAway) per set, or None if the format is
    not recognised as set-by-set game scores (e.g. '6-3, 2-1')."""
    if not score or not isinstance(score, str):
        return None
    score = re.sub(r"\([^)]*\)", "", score)  # drop tiebreak points, e.g. 7-6(7-4)
    pairs = re.findall(r"(\d{1,2})\s*-\s*(\d{1,2})", score)
    if not pairs:
        return None
    sets = [(int(a), int(b)) for a, b in pairs]
    if len(sets) == 1:
        a, b = sets[0]
        # A single pair is ambiguous (sets won vs games in first set): reject
        # if it looks like a sets tally.
        if max(a, b) <= 2 and not set_done(a, b):
            return None
    if len(sets) > 3 or any(max(a, b) > 7 for a, b in sets):
        return None
    return sets


# ---------------------------------------------------------------- markets
class MarketBook:
    """Finds a game's moneyline market and reads prices."""

    def __init__(self):
        self.cache = {}

    def lookup(self, slug):
        if slug in self.cache:
            return self.cache[slug]
        data = get_json(f"{GAMMA}/events", {"slug": slug})
        ev = data[0] if isinstance(data, list) and data else None
        if not ev:
            return None  # not cached, so a failed request is retried
        info = None
        side = []
        for m in ev.get("markets", []):
            kind = (m.get("sportsMarketType") or "").lower()
            outs, toks = js(m.get("outcomes")), js(m.get("clobTokenIds"))
            if (kind in SIDE_KINDS and not m.get("closed") and isinstance(outs, list)
                    and isinstance(toks, list) and len(outs) == 2 and len(toks) == 2):
                side.append({"kind": kind, "question": m.get("question", ""),
                             "outcomes": outs, "tokens": toks, "line": m.get("line"),
                             "start": closes.start_of(ev, m)})
        if ev:
            for m in ev.get("markets", []):
                outs = js(m.get("outcomes"))
                toks = js(m.get("clobTokenIds"))
                q = (m.get("question") or "").lower()
                kind = (m.get("sportsMarketType") or "").lower()
                if not (isinstance(outs, list) and isinstance(toks, list)
                        and len(outs) == 2 and len(toks) == 2):
                    continue
                if any(w in q for w in ("set ", "o/u", "handicap", "total", "spread")):
                    continue
                if kind and kind != "moneyline":
                    continue
                # event name from the description, e.g. "UTR PTT Nashville Women 02"
                # (UTR titles don't say men's or women's; the description does)
                desc = ev.get("description") or m.get("description") or ""
                found = re.search(r"\bin the (.+?)(?:, originally|\.|$)", desc.split("\n")[0])
                info = {"title": ev.get("title", ""), "event": found.group(1) if found else "",
                        "outcomes": outs,
                        "tokens": toks, "question": m.get("question", ""),
                        "prices": js(m.get("outcomePrices")),
                        "start": closes.start_of(ev, m)}
                info["side"] = side
                for t in ev.get("teams") or []:  # "home" / "away" names
                    if t.get("ordering") in ("home", "away"):
                        info[t["ordering"]] = t.get("name")
                break
        if info and level_of(info.get("title", ""), slug) in SILENT_LEVELS:
            _SILENT_SLUGS[str(slug).lower()] = level_of(info["title"], slug).lower()
        self.cache[slug] = info
        return info

    @staticmethod
    def ask(token):
        """Price you pay to buy now (CLOB side=SELL is the best ask)."""
        d = get_json(f"{CLOB}/price", {"token_id": token, "side": "SELL"})
        try:
            return float(d["price"])
        except Exception:
            return None

    @staticmethod
    def bid(token):
        """Price you get selling now (CLOB side=BUY is the best bid)."""
        d = get_json(f"{CLOB}/price", {"token_id": token, "side": "BUY"})
        try:
            return float(d["price"])
        except Exception:
            return None


def match_side(name, outcomes):
    """Which outcome index (0/1) corresponds to this player name, else None."""
    toks = norm(name)
    hits = []
    for i, o in enumerate(outcomes):
        otoks = norm(o)
        if toks and otoks and (toks[-1] in otoks or otoks[-1] in toks):
            hits.append(i)
    return hits[0] if len(hits) == 1 else None


# Retry after a miss (live only, user OK Dec 17 2026): if a real order on an alert did
# not fill, try the same match again on later score updates while the edge lasts.
# Minimum edge by level for edge alerts/bets (Dec 18 2026: W15 14-10 and W35 8-6 lost money;
# at 5%+ W15 went 8-2). Other levels keep the normal rules.
MIN_EDGE_BY_LEVEL = {"W15": 0.05, "W35": 0.08}
RETRY_GAP = 60          # s between tries on one match
RETRY_MAX = int(os.environ.get("RETRY_MAX", "") or 1)   # tries per match (first one included); Dec 30 2026 (user OK): 1 = no retries
RETRY_WINDOW = 30 * 60  # s after the first try
EVAL_WORKERS = 6        # matches checked side by side, so price lookups don't hold up the score feed
_PX_POOL = ThreadPoolExecutor(max_workers=8)   # both players' prices fetched at once


# ------------------------------------------------------------------- bot
class Bot:
    def __init__(self):
        self.elo = load_elo()
        self.markets = MarketBook()
        self.games = {}
        self.last_alert = {}
        self.priors = {}
        self.seen_leagues = {}
        self.samples = []
        self.sample_slugs = []
        self.unparsed = {}
        self.alerted = set()  # matches already alerted (also from earlier runs)
        self.filtered = set()     # (slug, side) edge alerts skipped by the W35 / R32 filters
        self.set2_tight = set()   # (slug, side) set-2 edge spots skipped this run
        self.set2_bet = set()   # matches with a set 2 winner bet this run
        self.retry = {}       # (kind, slug) -> {"first", "last", "tries"}: live retries after a miss
        self._pool = ThreadPoolExecutor(max_workers=EVAL_WORKERS)
        self._busy = {}       # match -> newest waiting update (None if none)
        self._plock = threading.Lock()
        self._io = threading.Lock()
        self.side_checked = {}
        self.side_pre = {}    # (game, market question) -> pre-match price of outcome 0
        if os.path.exists(SIDE_LOG):
            with open(SIDE_LOG, newline="") as f:
                self.alerted |= {r.get("game") for r in csv.DictReader(f)}
        self.paper_dogs = set()   # silent underdog paper test (never pushes)
        self.paper_pre = self._logged_games(PAPER_PREMATCH_LOG)
        self.paper_dog45 = self._logged_games(PAPER_DOG45_LOG)
        if os.path.exists(PAPER_DOG_LOG):
            with open(PAPER_DOG_LOG, newline="") as f:
                self.paper_dogs = {r.get("game") for r in csv.DictReader(f)}
        self.decider_alerted = set()
        if os.path.exists(DECIDER_LOG):
            with open(DECIDER_LOG, newline="") as f:
                self.decider_alerted = {r.get("game") for r in csv.DictReader(f)}
        self.alerted |= self.decider_alerted
        self.set1_alerted = set()
        for path in (SET1_LOG, "data/utr_" + os.path.basename(SET1_LOG),
                     "data/w15_" + os.path.basename(SET1_LOG),
                     "data/wta_" + os.path.basename(SET1_LOG)):
            if os.path.exists(path):
                with open(path, newline="") as f:
                    self.set1_alerted |= {r.get("game") for r in csv.DictReader(f)}
        self.px = {}          # slug -> [(time, asks)] for the last ~10 minutes
        self.lag = lagtest.LagLogger(self, log)  # score-lag test, record only
        migrate_alert_log()
        if os.path.exists(ALERT_LOG):
            with open(ALERT_LOG, newline="") as f:
                self.alerted |= {r.get("game") for r in csv.DictReader(f)}
        for base in (ALERT_LOG, SIDE_LOG, DECIDER_LOG, PAPER_DOG_LOG):
            for kind in ("utr", "w15", "wta"):
                utr = os.path.join(os.path.dirname(base), f"{kind}_" + os.path.basename(base))
                if not os.path.exists(utr):
                    continue
                with open(utr, newline="") as f:
                    games = {r.get("game") for r in csv.DictReader(f)}
                if base == PAPER_DOG_LOG:
                    self.paper_dogs |= games
                else:
                    self.alerted |= games
                    if base == DECIDER_LOG:
                        self.decider_alerted |= games
        if os.path.exists(PRIOR_FILE):
            try:
                self.priors = json.load(open(PRIOR_FILE))
            except Exception:
                self.priors = {}

    def is_tennis(self, g):
        lg = str(g.get("leagueAbbreviation", "")).lower()
        slug = str(g.get("slug", "")).lower()
        return any(w in lg or slug.startswith(w) or f"-{w}-" in slug for w in TENNIS_WORDS)

    @staticmethod
    def _logged_games(path):
        try:
            with open(path) as f:
                return {r.get("game") for r in csv.DictReader(f)}
        except Exception:
            return set()

    def _prematch_v2(self, g, info, slug, fav, fav_p):
        """Background: log the pre-match favourite with its level and the US price right now."""
        row = [datetime.now(timezone.utc).isoformat(), slug, fav, round(fav_p, 4), g.get("score"),
               level_of(info.get("title", ""), slug), self.tour_for(g, info), info.get("title", "")]
        home, away = g.get("homeTeam"), g.get("awayTeam")

        def run():
            us_slug = ask = bid = offer = ""
            try:
                us = us_market.find(slug, home, away)
                if us:
                    a, bid, offer, _ = us_market.ask_for(us, fav)
                    us_slug, ask = us["slug"], a if a is not None else ""
            except Exception as e:  # noqa
                log("prematch v2 US lookup failed", slug, repr(e)[:80])
            self._paper_write(PAPER_PREMATCH_V2_LOG, PREMATCH_V2_COLS,
                              row + [us_slug, ask, "" if bid is None else bid, "" if offer is None else offer])
        threading.Thread(target=run, daemon=True).start()

    @staticmethod
    def _paper_write(path, cols, row):
        """Silent paper-test log: never pushes, never bets."""
        try:
            os.makedirs("data", exist_ok=True)
            new = not os.path.exists(path)
            with open(path, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(cols)
                w.writerow(row)
        except Exception as e:  # noqa
            log("paper log error", repr(e))

    def save_priors(self):
        try:
            with self._io:
                data = dict(self.priors)
                with open(PRIOR_FILE, "w") as f:
                    json.dump(data, f)
        except Exception:
            pass

    # ---- live retries after a miss
    def can_retry(self, kind, slug, name=None):
        """True if this match already had a try that did not fill and may be tried again
        (same player only: never the other side of a match we tried)."""
        if not live_orders.orders_only():
            return False
        r = self.retry.get((kind, slug))
        if not r or slug in shadow.FILLED or not shadow.on_us(slug):
            return False
        if name is not None and r.get("name") != name:
            return False
        now = time.time()
        return (now - r["last"] >= RETRY_GAP and r["tries"] < RETRY_MAX
                and now - r["first"] <= RETRY_WINDOW)

    def note_try(self, kind, slug, name=None):
        now = time.time()
        r = self.retry.setdefault((kind, slug), {"first": now, "last": now, "tries": 0, "name": name})
        r["last"] = now
        r["tries"] += 1

    # ---- checks run off the score feed, one at a time per match, newest update first
    def schedule(self, g):
        key = g.get("slug") or str(g.get("gameId"))
        with self._plock:
            if key in self._busy:
                self._busy[key] = g        # still checking this match: keep only the newest update
                return
            self._busy[key] = None
        self._pool.submit(self._run_eval, key, g)

    def _run_eval(self, key, g):
        while True:
            try:
                self.evaluate(g)
            except Exception as e:  # noqa
                log("evaluate error", repr(e))
            with self._plock:
                nxt = self._busy.get(key)
                if nxt is None:
                    self._busy.pop(key, None)
                    return
                self._busy[key] = None
            g = nxt

    # ---- prior (pre-match fair probability that home wins)
    def prior_for(self, g, info, home_idx):
        """Pre-match market probability that home wins. Elo has 0% weight."""
        gid = str(g.get("gameId") or g.get("slug"))
        if gid in self.priors:
            return self.priors[gid]
        ask = opp = None
        start = info.get("start")
        if start and start <= datetime.now(timezone.utc):
            # price history 5 min before the start, even if we joined late
            found = [closes.price_before(info["tokens"][i], start - timedelta(minutes=5))
                     for i in (home_idx, 1 - home_idx)]
            if all(found):
                ask, opp = found[0][0] / 100, found[1][0] / 100
        sets = parse_sets(g.get("score"))
        if not (ask and opp) and sets and len(sets) == 1 and sum(sets[0]) <= 1:
            ask = MarketBook.ask(info["tokens"][home_idx])
            opp = MarketBook.ask(info["tokens"][1 - home_idx])
        if ask and opp and 0.9 < ask + opp < 1.15:
            p = ask / (ask + opp)
            self.priors[gid] = p
            self.save_priors()
            return p
        return None

    def elo_flag(self, g, info, prior_home):
        """Note when Elo differs from the market by 10+ points (men only)."""
        surface = "clay" if "clay" in (info["title"] or "").lower() else "hard"
        rh = find_elo(self.elo, g.get("homeTeam", ""), surface)
        ra = find_elo(self.elo, g.get("awayTeam", ""), surface)
        if not (rh and ra) or self.tour_for(g, info) != "men":
            return ""
        elo = model.elo_prob(rh, ra)
        if abs(elo - prior_home) < 0.10:
            return ""
        return (f"Elo flag: pre-match {g.get('homeTeam')} {elo*100:.0f}% by Elo "
                f"vs {prior_home*100:.0f}% market\n")

    def tour_for(self, g, info):
        text = (f"{g.get('leagueAbbreviation','')} {g.get('slug','')} {info['title']} "
                f"{info.get('event', '')}").lower()
        if "wta" in text or "women" in text or re.search(r"\bw\d{2,3}\b", text):
            return "women"
        return "men"

    # ---- one game update
    def on_game(self, g):
        if not isinstance(g, dict):
            return
        rx = time.monotonic()     # when this score update arrived (for the speed log)
        lg = str(g.get("leagueAbbreviation", "")).lower()
        self.seen_leagues[lg] = self.seen_leagues.get(lg, 0) + 1
        if not self.is_tennis(g):
            return
        if not g.get("slug"):
            slug = slug_for_game(g)
            if not slug:
                return
            g["slug"] = slug
        gid = str(g.get("gameId") or g.get("slug"))
        # the sports feed no longer sends player names: take them from the market
        if g.get("slug") and not (g.get("homeTeam") and g.get("awayTeam")):
            info = self.markets.lookup(g["slug"])
            if info and info.get("home") and info.get("away"):
                g["homeTeam"], g["awayTeam"] = info["home"], info["away"]
        self.games[gid] = g
        self.lag.on_game(g)
        if len(self.samples) < 8 and (not self.samples or json.dumps(g)[:200] not in
                                      [s[:200] for s in self.samples]):
            self.samples.append(json.dumps(g)[:600])
        slug = g.get("slug")
        if slug and slug not in self.sample_slugs and len(self.sample_slugs) < 3:
            self.sample_slugs.append(slug)
        if MODE != "alert":
            return
        if not g.get("live") or g.get("ended"):
            return
        g["_rx"] = rx
        self.schedule(g)

    def evaluate(self, g):
        text = f"{g.get('slug','')} {g.get('homeTeam','')} {g.get('awayTeam','')}".lower()
        if any(w in text for w in SKIP_WORDS):
            return
        sets = parse_sets(g.get("score"))
        if sets is None:
            gid = str(g.get("gameId"))
            if gid not in self.unparsed:
                self.unparsed[gid] = g.get("score")
            return
        info = self.markets.lookup(g.get("slug", ""))
        if not info:
            return
        home_idx = match_side(g.get("homeTeam", ""), info["outcomes"])
        if home_idx is None:
            return  # can't safely map players to outcomes (lookalike names etc.)
        if not is_silent(g.get("slug", "")) or not edge_silent(g.get("slug", "")):
            shadow.prewarm(g.get("slug"), g.get("homeTeam"), g.get("awayTeam"))   # US lookup ready before alerts
        prior = self.prior_for(g, info, home_idx)
        if prior is None:
            return
        slug0 = g.get("slug", "")
        if slug0.startswith("itf") and slug0 not in self.paper_pre and not is_silent(slug0):
            fav_p = max(prior, 1 - prior)
            if 0.70 <= fav_p < 0.90:
                self.paper_pre.add(slug0)
                fav = g.get("homeTeam") if prior >= 0.5 else g.get("awayTeam")
                self._paper_write(PAPER_PREMATCH_LOG, ["time_utc", "game", "side", "prior", "score"],
                                  [datetime.now(timezone.utc).isoformat(), slug0, fav, round(fav_p, 4),
                                   g.get("score")])
                self._prematch_v2(g, info, slug0, fav, fav_p)
        tour = self.tour_for(g, info)
        p_home = model.boost_score(prior, model.live_match_prob(prior, tour, sets))
        if p_home is None:
            return
        asks = list(_PX_POOL.map(MarketBook.ask, info["tokens"]))
        if None in asks:
            return
        # glitch guard: both sides should roughly sum to 1
        if not (0.92 <= sum(asks) <= 1.10):
            return
        now_t = time.time()
        hist = self.px.setdefault(g.get("slug"), [])
        hist.append((now_t, asks))
        while hist and now_t - hist[0][0] > 660:
            hist.pop(0)
        if self.decider(g, info, sets, prior, tour, home_idx, asks):
            return
        self.set1_winner(g, info, sets, home_idx, asks, prior)   # separate slot, doesn't stop the edge check
        for side, label_idx in ((0, home_idx), (1, 1 - home_idx)):
            fair = p_home if side == 0 else 1 - p_home
            price = asks[label_idx]
            if price >= 0.97 or price <= 0.03:
                continue
            edge = fair - price   # rules use the raw edge: a fee-adjusted cutoff dropped bets that still made money (backtest Dec 19 2026)
            if edge > MAX_EDGE:
                # Too good to be true: usually a wrong score, a home/away mix-up
                # or a stale feed. Don't tell you to bet; just flag it once.
                key = (str(g.get("gameId")), "suspicious")
                if key not in self.last_alert and not is_silent(g.get("slug")):
                    self.last_alert[key] = time.time()
                    push("Check data: huge edge",
                         f"{g.get('homeTeam')} vs {g.get('awayTeam')} score {sets}: model says "
                         f"{fair*100:.0f}% vs app {price*100:.0f}%. Probably bad data - NOT a bet signal.",
                         "low")
                continue
            slug = g.get("slug")
            retrying = False
            if slug in self.alerted:
                if not self.can_retry("edge", slug):
                    continue   # one edge alert per match; a set 1 winner bet doesn't block it
                retrying = True    # live: the earlier try didn't fill, try again
            if 0.45 <= price < 0.50 and edge >= 0.12 and slug not in self.paper_dog45 \
                    and not is_silent(slug):
                self.paper_dog45.add(slug)
                self._paper_write(PAPER_DOG45_LOG, ["time_utc", "game", "side", "score", "fair", "price", "edge"],
                                  [datetime.now(timezone.utc).isoformat(), slug,
                                   g.get("homeTeam") if side == 0 else g.get("awayTeam"),
                                   " ".join(f"{a}-{b}" for a, b in sets), round(fair, 4), price, round(edge, 4)])
            if price < 0.50:
                # Underdog: no alert any more. Log it silently so we can test
                # "hold, but sell if the price falls 30% from entry" (grade with tools/grade_dogs.py).
                if slug not in self.paper_dogs and slug not in self.alerted \
                        and edge >= (0.08 if price < 0.45 else 0.02):
                    self.paper_dogs.add(slug)
                    dname = g.get("homeTeam") if side == 0 else g.get("awayTeam")
                    os.makedirs("data", exist_ok=True)
                    dog_log = log_path(PAPER_DOG_LOG, slug)
                    newf = not os.path.exists(dog_log)
                    with open(dog_log, "a", newline="") as f:
                        w = csv.writer(f)
                        if newf:
                            w.writerow(["time_utc", "game", "side", "score", "fair", "price", "edge"])
                        w.writerow([datetime.now(timezone.utc).isoformat(), slug_of(g), dname,
                                    " ".join(f"{a}-{b}" for a, b in sets),
                                    round(fair, 4), price, round(edge, 4)])
                    log("PAPER-DOG", dname, f"price {price:.2f} fair {fair:.2f}")
                continue
            stake = model.stake_for(edge, price, live=True)
            if stake is None:
                continue
            lvl = level_of((info or {}).get("title", ""), slug)
            if edge < MIN_EDGE_BY_LEVEL.get(lvl, 0):
                continue   # weak women's ITF levels need a bigger edge (user OK Dec 18 2026)
            # Dec 29 2026 (user OK): no live edge bets on W35 or in first rounds (R32). On US prices,
            # Dec 17-29: those went 49-28 -6.8%; everything else 90-38 +7.0%. Paper-logged only.
            skip = ""
            rnd = ""
            if lvl in EDGE_SKIP_LEVELS or EDGE_SKIP_R32:
                try:
                    us = us_market.find(slug, g.get("homeTeam"), g.get("awayTeam"))
                    rnd = (us_market.round_of(us) or "") if us else ""
                except Exception:
                    rnd = ""
            if lvl in EDGE_SKIP_LEVELS:
                skip = f"level {lvl}"
            elif EDGE_SKIP_R32 and rnd == "32":
                skip = "first round (R32)"
            if skip:
                if (slug, side) not in self.filtered:
                    self.filtered.add((slug, side))
                    self._paper_write(PAPER_FILTERED_LOG, ["time_utc", "game", "side", "score", "price", "edge",
                                                           "level", "reason", "round"],
                                      [datetime.now(timezone.utc).isoformat(), slug,
                                       g.get("homeTeam") if side == 0 else g.get("awayTeam"),
                                       " ".join(f"{a}-{b}" for a, b in sets), price, round(edge, 4), lvl, skip, rnd])
                    log("SKIP-FILTER", slug, side, skip)
                continue
            # Dec 24 2026 (user OK): no match-winner edge bets in set 2 when our player won set 1
            # but is level or behind in set 2 (39-16, about -7% ROI). Paper-logged only.
            if os.environ.get("SET2_TIGHT_SKIP", "1") == "1" and len(sets) == 2 and set_done(*sets[0]):
                my1, op1 = sets[0] if side == 0 else sets[0][::-1]
                my2, op2 = sets[1] if side == 0 else sets[1][::-1]
                if my1 > op1 and my2 - op2 <= 0:
                    if (slug, side) not in self.set2_tight:
                        self.set2_tight.add((slug, side))
                        self._paper_write(PAPER_SET2_TIGHT_LOG,
                                          ["time_utc", "game", "side", "score", "fair", "price", "edge", "level"],
                                          [datetime.now(timezone.utc).isoformat(), slug,
                                           g.get("homeTeam") if side == 0 else g.get("awayTeam"),
                                           " ".join(f"{a}-{b}" for a, b in sets), round(fair, 4), price,
                                           round(edge, 4), lvl])
                        log("SKIP-SET2-TIGHT", slug, side, f"edge {edge:.3f}")
                    continue
            capped = cap_stake(stake, (info or {}).get("title", ""), slug)
            flat = capped < stake or price >= 0.75   # spots the rules hold to the smallest stake
            stake = capped
            name = g.get("homeTeam") if side == 0 else g.get("awayTeam")
            if retrying:
                if edge_silent(slug) or not self.can_retry("edge", slug, name):
                    continue
                score_txt = " ".join(f"{a}-{b}" for a, b in sets)
                self.note_try("edge", slug, name)
                log("RETRY", name, f"price {price:.2f} fair {fair:.2f} score {score_txt}")
                shadow.order("edge", slug, name, info["tokens"][label_idx], price,
                             model.price_limit(fair, price), stake, MarketBook.ask, log,
                             home=g.get("homeTeam"), away=g.get("awayTeam"), score=score_txt,
                             url=closes.market_url(slug), rx=g.get("_rx"), retry=True, fair=fair, flat=flat, level=lvl)
                continue
            self.alerted.add(slug)
            if not edge_silent(slug):
                self.note_try("edge", slug, name)
            ev = model.net_edge(fair, price) / price   # return per $1 after the real US taker fee
            score_txt = " ".join(f"{a}-{b}" for a, b in sets)
            body = (
                f"{g.get('homeTeam')} vs {g.get('awayTeam')}\n"
                f"Score (home-away): {score_txt}\n"
                f"BET: {name} to win\n"
                f"Fair {model.american(fair)} ({fair*100:.0f}%) vs app {model.american(price)} ({price*100:.0f}%)\n"
                f"Edge {edge*100:.1f} pts, EV after fee {ev*100:+.0f}%\n"
                f"{stake_txt(stake)}. Don't pay more than "
                f"{model.american(model.price_limit(fair, price))}.\n"
                f"{self.elo_flag(g, info, prior)}"
                f"Check names, score, fatigue and court speed first."
            )
            if not edge_silent(slug):
                push(f"EDGE ${min(stake, TEST_STAKE or stake):.2f}: {name}", body, "high", closes.market_url(g.get("slug")))
                shadow.order("edge", slug, name, info["tokens"][label_idx], price,
                             model.price_limit(fair, price), stake, MarketBook.ask, log,
                         home=g.get("homeTeam"), away=g.get("awayTeam"), score=score_txt, url=closes.market_url(slug), rx=g.get("_rx"),
                         fair=fair, flat=flat, level=lvl)
            log("ALERT" if not edge_silent(slug) else "SILENT-ALERT", body.replace("\n", " | "))
            os.makedirs("data", exist_ok=True)
            alert_log = ALERT_LOG if not edge_silent(slug) else log_path(ALERT_LOG, slug)
            new = not os.path.exists(alert_log)
            with open(alert_log, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(ALERT_COLS)
                w.writerow([datetime.now(timezone.utc).isoformat(), slug_of(g), name,
                            score_txt, round(fair, 4), price, round(edge, 4), stake]
                           + self.alert_extras(g, info, sets, prior, side, label_idx))
        self.side_markets(g, info, sets, prior, tour, home_idx)

    def alert_extras(self, g, info, sets, prior, side, label_idx):
        """Extra details saved with each alert, to find what losing alerts share."""
        mine = [(a, b) if side == 0 else (b, a) for a, b in sets]
        done, cur = mine[:-1], mine[-1]
        won = sum(a > b for a, b in done)
        pre = prior if side == 0 else 1 - prior
        serving = g.get("serving", g.get("server", g.get("serve", "")))
        before = ""
        hist = self.px.get(g.get("slug")) or []
        old = [h for h in hist if time.time() - h[0] >= 300]
        if old:
            before = old[-1][1][label_idx]
        return [level_of(info.get("title", ""), g.get("slug")), round(pre, 4),
                f"{won}-{len(done) - won}", cur[0] - cur[1],
                "yes" if cur[0] >= 6 and cur[1] >= 6 else "no", serving, before]

    # ---- favorite at one set all, going into the third
    def decider(self, g, info, sets, prior, tour, home_idx, asks):
        slug = g.get("slug")
        retrying = False
        if slug in closes.OPEN_SLUGS:
            return False
        if slug in self.decider_alerted:
            if not self.can_retry("set3", slug):
                return False
            retrying = True
        if tour == "men" and any(w in (info["title"] or "").lower() for w in BEST_OF_5):
            return False
        if len(sets) < 2 or not (set_done(*sets[0]) and set_done(*sets[1])):
            return False
        if len(sets) == 3 and sum(sets[2]) > 1:
            return False                      # only as the third set starts
        fav = 0 if prior >= 0.5 else 1        # 0 = home
        won = [0 if a > b else 1 for a, b in sets[:2]]
        if won != [fav, 1 - fav]:
            return False
        chance = max(prior, 1 - prior)
        band = next((b for b in DECIDER_BANDS if chance >= b[0]), None)
        if not band:
            return False
        _, rate, limit = band
        price = asks[home_idx if fav == 0 else 1 - home_idx]
        if price > limit or rate - price > MAX_EDGE:   # too cheap usually means bad data
            return False
        name = g.get("homeTeam") if fav == 0 else g.get("awayTeam")
        score_txt = " ".join(f"{a}-{b}" for a, b in sets)
        if retrying:
            if not SET3_BET or is_silent(slug) or not self.can_retry("set3", slug, name):
                return False
            self.note_try("set3", slug, name)
            log("RETRY set3", name, f"price {price:.2f} score {score_txt}")
            shadow.order("set3", slug, name, info["tokens"][home_idx if fav == 0 else 1 - home_idx],
                         price, limit, 1.05, MarketBook.ask, log,
                         home=g.get("homeTeam"), away=g.get("awayTeam"), score=score_txt,
                         url=closes.market_url(slug), rx=g.get("_rx"), retry=True)
            return True
        self.decider_alerted.add(slug)
        live3 = SET3_BET and not is_silent(slug)
        if live3:
            self.alerted.add(slug)
            self.note_try("set3", slug, name)
        body = (f"{g.get('homeTeam')} vs {g.get('awayTeam')}\n"
                f"Score (home-away): {score_txt}\n"
                f"1-1 in sets. Pre-match favorite {name} ({model.american(chance)}).\n"
                f"BET: {name} to win at {model.american(price)}\n"
                f"History: wins the third set about {rate*100:.0f}% of the time.\n"
                f"Stake $1.05. Don't pay more than {model.american(limit)}.\n"
                f"Skip if already bet on this match, or they look hurt.")
        if live3:
            push(f"SET 3 $1.05: {name}", body, "high", closes.market_url(slug))
            shadow.order("set3", slug, name, info["tokens"][home_idx if fav == 0 else 1 - home_idx],
                         price, limit, 1.05, MarketBook.ask, log,
                         home=g.get("homeTeam"), away=g.get("awayTeam"), score=score_txt, url=closes.market_url(slug), rx=g.get("_rx"))
        log("DECIDER" if live3 else "SILENT-DECIDER", body.replace("\n", " | "))
        os.makedirs("data", exist_ok=True)
        decider_log = log_path(DECIDER_LOG, slug)
        new = not os.path.exists(decider_log)
        with open(decider_log, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time_utc", "game", "side", "score", "pre_match", "rate", "price", "stake"])
            w.writerow([datetime.now(timezone.utc).isoformat(), slug, name, score_txt,
                        round(chance, 4), rate, price, 1.05])
        return live3   # off: don't stop the edge check

    def set1_winner(self, g, info, sets, home_idx, asks, prior=None):
        """Set 1 winner at 70-95c right after set 1. In testing (80 ITF matches,
        Dec 13-15 2026) set 1 winners at 70-95c went 68-4: the market underrates them."""
        slug = g.get("slug")
        if slug in self.set1_alerted:      # own slot: other alerts and open bets don't block it
            return False
        if len(sets) != 2 or not set_done(*sets[0]) or sum(sets[1]) > 1:
            return False                      # only as set 2 starts
        lead_home = sets[0][0] > sets[0][1]
        if str(slug).startswith("atp-") and prior is not None and (prior >= 0.5) != lead_home:
            # Challengers (890 past matches): set 1 winners who were pre-match favorites
            # went 335-37 at 70-95c (+3%); pre-match underdogs who won set 1 lost money.
            return False
        idx = home_idx if lead_home else 1 - home_idx
        price = asks[idx]
        if not (SET1_RANGE[0] <= price <= SET1_RANGE[1]):
            return False
        name = g.get("homeTeam") if lead_home else g.get("awayTeam")
        self.set1_alerted.add(slug)
        score_txt = " ".join(f"{a}-{b}" for a, b in sets)
        body = (f"{g.get('homeTeam')} vs {g.get('awayTeam')}\n"
                f"Score (home-away): {score_txt}\n"
                f"BET: {name} to win at {model.american(price)} ({price*100:.0f}%)\n"
                f"Won set 1. In testing, set 1 winners in this range won about 90%.\n"
                f"Stake $1.05. Don't pay more than {model.american(SET1_RANGE[1])}.\n"
                f"Skip if they look hurt.")
        if SET1_PUSH and not is_silent(slug):
            push(f"SET 1 WINNER $1.05: {name}", body, "high", closes.market_url(slug))
            shadow.order("set1", slug, name, info["tokens"][idx], price,
                         min(price + 0.03, SET1_RANGE[1]), 1.05,
                         MarketBook.ask, log,
                         home=g.get("homeTeam"), away=g.get("awayTeam"), score=score_txt, url=closes.market_url(slug), rx=g.get("_rx"))
        log("SET1" if SET1_PUSH and not is_silent(slug) else "SILENT-SET1", body.replace("\n", " | "))
        os.makedirs("data", exist_ok=True)
        path = log_path(SET1_LOG, slug)
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time_utc", "game", "side", "score", "price", "stake"])
            w.writerow([datetime.now(timezone.utc).isoformat(), slug, name, score_txt, price, 1.05])
        return True

    # ---- set winner / total sets / total games / set handicap
    def side_market_fair(self, kind, m, probs, home_name):
        """Model chance (raw, before anchoring) that outcome 0 of market m wins."""
        o0_home = match_side(home_name, [m["outcomes"][0], "~"]) == 0
        if kind == "tennis_first_set_winner":
            p = probs.get("set1")
        elif kind == "tennis_set_winner":
            p = probs.get(f"set{int(float(m['line'] or 2))}")
        elif kind == "tennis_set_totals":
            return probs["three_sets"]          # outcome 0 = "Over 2.5"
        elif kind == "tennis_match_totals":
            try:
                return model.p_over(probs["games"], float(m["line"]))
            except (TypeError, ValueError):
                return None
        else:                                   # set handicap: outcome 0 is -1.5
            return probs["a_2_0"] if o0_home else probs["b_2_0"]
        if p is None:
            return None
        return p if o0_home else 1 - p

    def side_markets(self, g, info, sets, prior, tour, home_idx):
        slug = g.get("slug")
        if slug in self.alerted or slug in closes.OPEN_SLUGS:
            return
        if time.time() - self.side_checked.get(slug, 0) < 45:
            return                                # at most one check per 45 s
        self.side_checked[slug] = time.time()
        live = model.side_probs(prior, tour, sets)
        pre = model.side_probs(prior, tour, [(0, 0)])
        if not live or not pre:
            return
        home_name = info["outcomes"][home_idx]
        score_txt = " ".join(f"{a}-{b}" for a, b in sets)
        for m in info.get("side", []):
            kind = m["kind"]
            key = (slug, m["question"])
            if key not in self.side_pre:      # market's own pre-match price
                found = (closes.price_before(m["tokens"][0], m["start"] - timedelta(minutes=5))
                         if m["start"] else None)
                self.side_pre[key] = found[0] / 100 if found else None
            mkt0 = self.side_pre[key]
            raw_live = self.side_market_fair(kind, m, live, home_name)
            raw_pre = self.side_market_fair(kind, m, pre, home_name)
            if mkt0 is None or raw_live is None or raw_pre is None:
                continue
            if raw_live <= 0.01 or raw_live >= 0.99:
                continue                          # already decided
            # keep the market's own pre-match view (sets are correlated etc.),
            # move it only by what the score has changed since then
            anchor = logit(mkt0)
            group = model.cal_group(level_of(info.get("title", ""), slug))
            if group and kind in ("tennis_set_totals", "tennis_match_totals",
                                  "tennis_set_handicap"):
                # blend the market's pre-match price with the model corrected on this
                # level's own results (these markets often sit at a stale ~50c)
                model_pre = model.calibrate_side(kind, raw_pre, pre, group)
                if model_pre is not None:
                    stale = 0.47 <= mkt0 <= 0.52
                    anchor = logit(model_pre) if stale else 0.5 * (logit(mkt0) + logit(model_pre))
            fair0 = unlogit(anchor + logit(raw_live) - logit(raw_pre))
            self.side_seen = getattr(self, "side_seen", 0) + 1
            asks = [MarketBook.ask(t) for t in m["tokens"]]
            if None in asks or not (0.95 <= sum(asks) <= 1.06):
                continue                          # thin or one-sided book
            for i in (0, 1):
                fair = fair0 if i == 0 else 1 - fair0
                price = asks[i]
                if price >= 0.97 or price <= 0.03:
                    continue
                edge = fair - price
                if edge > MAX_EDGE:
                    continue
                if kind == "tennis_set_handicap":
                    stake = 1.05 if edge >= 0.08 else None
                else:
                    stake = model.stake_for(edge, price, live=True)
                if stake is None:
                    continue
                stake = cap_stake(stake, info.get("title", ""), slug)
                self.alerted.add(slug)
                outcome = m["outcomes"][i]
                body = (f"TEST side market\n{g.get('homeTeam')} vs {g.get('awayTeam')}\n"
                        f"Score (home-away): {score_txt}\n"
                        f"BET: {outcome} ({m['question']})\n"
                        f"Fair {model.american(fair)} ({fair*100:.0f}%) vs app "
                        f"{model.american(price)} ({price*100:.0f}%), edge {edge*100:.1f} pts\n"
                        f"{stake_txt(stake)}. Don't pay more than "
                        f"{model.american(model.price_limit(fair, price))}.")
                set_n = int(float(m.get("line") or 2)) if kind == "tennis_set_winner" else \
                    (1 if kind == "tennis_first_set_winner" else None)
                bet2 = (SET2_BET and set_n == 2 and slug.startswith(("atp", "wta"))
                        and slug not in self.set2_bet)
                if bet2:
                    self.set2_bet.add(slug)
                    shadow.order("set2", slug, outcome, m["tokens"][i], price,
                                 model.price_limit(fair, price), 1.05, MarketBook.ask, log,
                                 home=g.get("homeTeam"), away=g.get("awayTeam"), score=score_txt,
                                 url=closes.market_url(slug), rx=g.get("_rx"), set_n=2, flat=True)
                elif not is_silent(slug):
                    push(f"SIDE ${min(stake, TEST_STAKE or stake):.2f}: {outcome}", body, "high", closes.market_url(slug))
                    shadow.order("side", slug, outcome, m["tokens"][i], price,
                                 model.price_limit(fair, price), stake, MarketBook.ask, log,
                         home=g.get("homeTeam"), away=g.get("awayTeam"), score=score_txt, url=closes.market_url(slug), rx=g.get("_rx"))
                log("SIDE" if not is_silent(slug) else "SILENT-SIDE", body.replace("\n", " | "))
                os.makedirs("data", exist_ok=True)
                side_log = log_path(SIDE_LOG, slug)
                new = not os.path.exists(side_log)
                with open(side_log, "a", newline="") as f:
                    w = csv.writer(f)
                    if new:
                        w.writerow(["time_utc", "game", "market", "outcome", "token",
                                    "score", "fair", "price", "edge", "stake"])
                    w.writerow([datetime.now(timezone.utc).isoformat(), slug, m["question"],
                                outcome, m["tokens"][i], score_txt, round(fair, 4), price,
                                round(edge, 4), stake])
                return

    # ---- live score for the sell tracker
    def live_lookup(self, slug, side, title=""):
        """Return (set scores, side_is_home, tour) for a live game, else None."""
        g = next((x for x in list(self.games.values())
                  if x.get("slug") == slug and x.get("live") and not x.get("ended")), None)
        if not g:
            return None
        sets = parse_sets(g.get("score"))
        if sets is None:
            return None
        side_t = norm(side)
        home_t, away_t = norm(g.get("homeTeam", "")), norm(g.get("awayTeam", ""))
        if not side_t:
            return None
        in_home = side_t[-1] in home_t
        in_away = side_t[-1] in away_t
        if in_home == in_away:      # can't tell which player it is
            return None
        return sets, in_home, self.tour_for(g, {"title": title})

    # ---- discovery summary
    def discovery_report(self):
        lines = ["LEAGUES SEEN: " + ", ".join(f"{k or '?'}={v}" for k, v in
                                              sorted(self.seen_leagues.items(), key=lambda x: -x[1])[:15])]
        lines.append(f"TENNIS GAMES: {len(self.games)}")
        for s in self.samples[:4]:
            lines.append("MSG: " + s[:400])
        for slug in self.sample_slugs[:2]:
            data = get_json(f"{GAMMA}/events", {"slug": slug})
            ev = data[0] if isinstance(data, list) and data else None
            if not ev:
                lines.append(f"GAMMA {slug}: no event found")
                continue
            ms = [f"{(m.get('sportsMarketType') or '?')}|{m.get('question','')[:50]}|{js(m.get('outcomes'))}"
                  for m in ev.get("markets", [])[:6]]
            lines.append(f"GAMMA {slug}: " + " ;; ".join(ms))
        text = "\n".join(lines)
        return text[:3900]


# The sports feed sends Challenger (and some WTA) games without a market slug,
# only a gameId. Polymarket's event list has the gameId, so map it back.
SLUG_SERIES = ("atp", "wta", "utr-games")   # utr-games added Dec 16 2026: UTR was being dropped
_GAME_SLUGS = {}
_slugs_at = [0.0]


def refresh_game_slugs(force=False):
    if not force and time.time() - _slugs_at[0] < 120:
        return
    _slugs_at[0] = time.time()
    for series in SLUG_SERIES:
        try:
            # Polymarket returns at most 100 events a page (UTR has 300+ open), so page through
            for offset in range(0, 1000, 100):
                r = requests.get(f"{GAMMA}/events", params={"series_slug": series, "closed": "false",
                                                            "limit": 100, "offset": offset}, timeout=15)
                evs = r.json() if r.status_code == 200 else []
                for ev in evs:
                    if ev.get("gameId") and ev.get("slug"):
                        _GAME_SLUGS[str(ev["gameId"])] = ev["slug"]
                if len(evs) < 100:
                    break
        except Exception as e:
            log("slug map error", series, repr(e))


def slug_for_game(g):
    gid = str(g.get("gameId") or "")
    if not gid:
        return None
    if gid not in _GAME_SLUGS:
        refresh_game_slugs()
    return _GAME_SLUGS.get(gid)


def slug_of(g):
    return g.get("slug") or g.get("gameId")


def _held_loop():
    """Keep the held matches and the bankroll fresh (start, then every 2 min)."""
    while True:
        live_orders.refresh_held(log)
        live_orders.refresh_balance(log)
        time.sleep(120)


async def run():
    threading.Thread(target=_held_loop, daemon=True).start()
    prematch_watch.start(log)   # pre-match US prices for the paper parlay test (Dec 28 2026)
    shadow.notify = lambda title, body, url=None: push(title, body, "high", url, order=True)
    bot = Bot()
    refresh_game_slugs(force=True)
    duration = DISCOVER_SECONDS if MODE == "discover" else RUN_SECONDS
    end = time.time() + duration
    push(f"Tennis bot started ({MODE})", f"Running up to {duration//60} min. Tap to test the link.",
         "low", "https://polymarket.us/live")
    closer = asyncio.create_task(closes.loop(end, bot.live_lookup))  # closes + sell alerts
    rec = recorder.Recorder(bot, parse_sets, match_side, MarketBook)
    rec_task = asyncio.create_task(rec.loop(end))  # live data for the model (no bets)
    lag_task = asyncio.create_task(bot.lag.loop(end))  # score-lag test (no bets)
    sharp_task = asyncio.create_task(  # pre-match check against Pinnacle
        sharp.loop(end, bot.markets, match_side, push, log)) if MODE == "alert" else None
    while time.time() < end and not os.path.exists(STOP_FILE):
        try:
            async with websockets.connect(SPORTS_WS, ping_interval=None) as ws:
                log("connected")
                while time.time() < end and not os.path.exists(STOP_FILE):
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=30)
                    except asyncio.TimeoutError:
                        continue
                    if raw == "ping":
                        await ws.send("pong")
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    for g in (msg if isinstance(msg, list) else [msg]):
                        bot.on_game(g)
        except Exception as e:  # reconnect on any failure
            log("ws error", repr(e))
            await asyncio.sleep(5)
    closer.cancel()
    rec_task.cancel()
    lag_task.cancel()
    if sharp_task:
        sharp_task.cancel()
    closes.save_state(closes.load_state())
    named = sum(1 for g in bot.games.values() if g.get("homeTeam"))
    recorder.append("data/runs.csv",
                    ["ended_utc", "mode", "tennis_games_seen", "with_names",
                     "live_games_recorded"],
                    {"ended_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "mode": MODE, "tennis_games_seen": len(bot.games),
                     "with_names": named, "live_games_recorded": len(rec.last)})
    if MODE == "discover":
        push("Tennis bot: feed check", bot.discovery_report(), "default")
    else:
        if bot.unparsed:
            sample = list(bot.unparsed.values())[:5]
            push("Tennis bot: unreadable scores", f"Could not read score format: {sample}", "low")
        push("Tennis bot stopped", "Run ended (a new run starts on schedule).", "low")
    log("done")


if __name__ == "__main__":
    asyncio.run(run())
