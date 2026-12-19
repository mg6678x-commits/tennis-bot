"""In-play tennis win-probability model (best of 3, standard 7-point tiebreaks).

Point-by-point Markov model. Each player has a serve-point win probability.
The skill gap is calibrated so the pre-match match probability equals the
fair number you give it, then the live score is plugged in.
"""
from functools import lru_cache

# Average serve-point win probability (both players combined). Rough defaults:
# men's Challenger ~0.61 (holds ~75%), women's ITF ~0.54 (holds ~60%).
S_AVG = {"men": 0.61, "women": 0.54}


def other(x):
    return "B" if x == "A" else "A"


def game_hold(s):
    """Probability the server wins a game with serve-point probability s."""
    p, q = s, 1 - s
    deuce = p * p / (1 - 2 * p * q)
    return p ** 4 * (1 + 4 * q + 10 * q * q) + 20 * p ** 3 * q ** 3 * deuce


def make_solver(sA, sB):
    hA, hB = game_hold(sA), game_hold(sB)

    def pg(srv):  # P(A wins the game)
        return hA if srv == "A" else 1 - hB

    def tb(first):  # P(A wins tiebreak), `first` serves first point
        x, y = sA * (1 - sB), (1 - sA) * sB
        p_tie = x / (x + y)

        @lru_cache(None)
        def g(a, b):
            if a >= 7 and a - b >= 2:
                return 1.0
            if b >= 7 and b - a >= 2:
                return 0.0
            n = a + b
            srv = first if ((n + 1) // 2) % 2 == 0 else other(first)
            pa = sA if srv == "A" else 1 - sB
            if a >= 6 and b >= 6:
                d = a - b
                if d == 0:
                    return p_tie
                if d == 1:
                    return pa + (1 - pa) * p_tie
                if d == -1:
                    return pa * p_tie
            return pa * g(a + 1, b) + (1 - pa) * g(a, b + 1)

        return g(0, 0)

    @lru_cache(None)
    def f(sa, sb, ga, gb, srv):
        if sa == 2:
            return 1.0
        if sb == 2:
            return 0.0
        nxt = other(srv)
        if ga == 6 and gb == 6:
            t = tb(srv)
            return t * f(sa + 1, sb, 0, 0, nxt) + (1 - t) * f(sa, sb + 1, 0, 0, nxt)
        pa = pg(srv)
        # A wins this game
        if ga + 1 >= 6 and ga + 1 - gb >= 2:
            winA = f(sa + 1, sb, 0, 0, nxt)
        else:
            winA = f(sa, sb, ga + 1, gb, nxt)
        # B wins this game
        if gb + 1 >= 6 and gb + 1 - ga >= 2:
            winB = f(sa, sb + 1, 0, 0, nxt)
        else:
            winB = f(sa, sb, ga, gb + 1, nxt)
        return pa * winA + (1 - pa) * winB

    return f


def prob_from_state(sA, sB, sets_a, sets_b, games_a, games_b, server=None):
    f = make_solver(sA, sB)
    if server in ("A", "B"):
        return f(sets_a, sets_b, games_a, games_b, server)
    # server of the next game unknown: average the two cases
    return 0.5 * f(sets_a, sets_b, games_a, games_b, "A") + 0.5 * f(
        sets_a, sets_b, games_a, games_b, "B"
    )


def calibrate(match_prob, s_avg):
    """Find serve-point probs (sA, sB) so P(A wins match from 0-0) = match_prob."""
    match_prob = min(max(match_prob, 0.02), 0.98)
    lo, hi = -0.25, 0.25
    for _ in range(50):
        mid = (lo + hi) / 2
        p = prob_from_state(s_avg + mid, s_avg - mid, 0, 0, 0, 0)
        if p < match_prob:
            lo = mid
        else:
            hi = mid
    d = (lo + hi) / 2
    return s_avg + d, s_avg - d


def live_match_prob(prior_match_prob, tour, set_scores, server=None):
    """prior_match_prob: fair pre-match P(A wins). tour: 'men' or 'women'.
    set_scores: list of (gamesA, gamesB) per set; the last may be in progress.
    Returns P(A wins match) from the current state, or None if state invalid.
    """
    sA, sB = calibrate(prior_match_prob, S_AVG[tour])
    sa = sb = 0
    ga = gb = 0
    for i, (a, b) in enumerate(set_scores):
        done = (a >= 6 and a - b >= 2) or (b >= 6 and b - a >= 2) or (
            sorted((a, b)) == [6, 7]
        )
        if done:
            if a > b:
                sa += 1
            else:
                sb += 1
        else:
            if i != len(set_scores) - 1:
                return None  # unfinished set in the middle: bad data
            ga, gb = a, b
    if sa == 2 or sb == 2:
        return 1.0 if sa == 2 else 0.0
    return prob_from_state(sA, sB, sa, sb, ga, gb, server)


# Live correction: the point model treats games as independent, so it underrates
# how often the player ahead stays ahead. Tested on 5,467 live snapshots from 106
# matches (Dec 13-15 2026): scaling the score's effect by 1.5 beat the raw model
# and the market price. Pre-match price is kept as is.
SCORE_BOOST = 1.5


def boost_for(slug):
    """Score boost by level: fitted on ITF matches. Challenger/WTA data did not show it
    (Challenger favorites who lose set 1 are priced about right or too low), so 1.0 there."""
    s = str(slug or "").lower()
    return 1.0 if s.startswith(("atp-", "wta-")) else SCORE_BOOST


def boost_score(prior, p_live, k=None):
    import math
    if p_live is None or p_live <= 0.001 or p_live >= 0.999:
        return p_live
    lg = lambda x: math.log(min(max(x, 0.001), 0.999) / (1 - min(max(x, 0.001), 0.999)))
    z = lg(prior) + (SCORE_BOOST if k is None else k) * (lg(p_live) - lg(prior))
    return 1 / (1 + math.exp(-z))


# ---------- pre-match Elo blend (men only) ----------

def elo_prob(r_a, r_b):
    return 1 / (1 + 10 ** (-1.15 * (r_a - r_b) / 400))


def blend(market_p, elo_p):
    return 0.7 * market_p + 0.3 * elo_p


# ---------- odds and stakes ----------

def american(p):
    p = min(max(p, 0.001), 0.999)
    if p >= 0.5:
        return f"-{round(100 * p / (1 - p))}"
    return f"+{round(100 * (1 - p) / p)}"


# Polymarket US taker fee per share = THETA x p x (1 - p), paid when the bet fills.
# API rate 0.0695; 70% of it is rebated daily through Dec 31 2026 (docs.polymarket.us/fees).
FEE_THETA = 0.0695
REBATE_UNTIL = (2027, 1, 1, 5)   # 12:00 AM ET Jan 1 2027, in UTC (y, m, d, h)


def fee_pts(price, now=None):
    """Fee as points of win chance (per share), after the rebate while it runs."""
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    rebate = 0.70 if now < datetime(*REBATE_UNTIL, tzinfo=timezone.utc) else 0.0
    return FEE_THETA * (1 - rebate) * price * (1 - price)


def net_edge(fair, price, now=None):
    """Edge after the real Polymarket US fee."""
    return fair - price - fee_pts(price, now)


def stake_for(edge, price, live=True):
    """Current stake rules. edge and price are probabilities (0-1)."""
    edge = round(edge, 4)
    if live and price < 0.50:  # live underdogs: 3-18 on alerts to Dec 14, model overrates them
        return None
    if live and price >= 0.75:  # big live favorites: only with a big edge
        return 1.05 if edge >= 0.08 else None
    if edge < (0.02 if live else 0.03):
        return None
    if edge >= 0.08:
        return 3.00
    if edge >= 0.05:
        return 2.00
    return 1.05


def price_limit(fair, price, live=True):
    """Highest price (0-1) at which this is still a bet."""
    while stake_for(fair - price - 0.01, price + 0.01, live) is not None:
        price += 0.01
    return price


# ---------- side markets: sets, set winners, total games ----------

def _set_dp(sA, sB):
    """Per-set and whole-match outcome distributions for serve probs sA, sB."""
    hA, hB = game_hold(sA), game_hold(sB)
    x, y = sA * (1 - sB), (1 - sA) * sB
    tbA = x / (x + y)  # tiebreak approximation: point-pair odds

    @lru_cache(None)
    def set_from(ga, gb, srv):
        """{(A won set, games still to play in set, server of next set): prob}"""
        if ga == 6 and gb == 6:
            return {(True, 1, other(srv)): tbA, (False, 1, other(srv)): 1 - tbA}
        pa = hA if srv == "A" else 1 - hB
        out = {}
        for won, p in ((True, pa), (False, 1 - pa)):
            a, b = (ga + 1, gb) if won else (ga, gb + 1)
            nxt = other(srv)
            if (a >= 6 and a - b >= 2) or (a == 7 and b == 5):
                items = {(True, 0, nxt): 1.0}
            elif (b >= 6 and b - a >= 2) or (b == 7 and a == 5):
                items = {(False, 0, nxt): 1.0}
            else:
                items = set_from(a, b, nxt)
            for (w, g, s), q in items.items():
                k = (w, g + 1, s)
                out[k] = out.get(k, 0) + p * q
        return out

    @lru_cache(None)
    def match_from(sa, sb, srv):
        """From the start of a set: {(A won, sets played from here, games from here): prob}"""
        out = {}
        for (w, g, s), p in set_from(0, 0, srv).items():
            a, b = (sa + 1, sb) if w else (sa, sb + 1)
            if a == 2 or b == 2:
                rest = {(a == 2, 0, 0): 1.0}
            else:
                rest = match_from(a, b, s)
            for (mw, n, rg), q in rest.items():
                k = (mw, n + 1, g + rg)
                out[k] = out.get(k, 0) + p * q
        return out

    return set_from, match_from


def side_probs(prior_match_prob, tour, set_scores):
    """Live chances for side markets, from home (A) player's view.
    Returns dict: match, set{n} (A wins set n), three_sets, a_2_0, b_2_0,
    games (dict total games -> prob). None if the score is invalid."""
    sA, sB = calibrate(prior_match_prob, S_AVG[tour])
    set_from, match_from = _set_dp(sA, sB)
    sa = sb = ga = gb = played = 0
    for i, (a, b) in enumerate(set_scores):
        done = (a >= 6 and a - b >= 2) or (b >= 6 and b - a >= 2) or sorted((a, b)) == [6, 7]
        played += a + b
        if done:
            sa, sb = (sa + 1, sb) if a > b else (sa, sb + 1)
        elif i != len(set_scores) - 1:
            return None
        else:
            ga, gb = a, b
    if sa == 2 or sb == 2:
        return None
    cur = sa + sb + 1                    # set being played
    res = {"match": 0.0, "three_sets": 0.0, "a_2_0": 0.0, "b_2_0": 0.0,
           f"set{cur}": 0.0, "games": {}}
    if cur == 1:
        res["set2"] = 0.0
    for srv, w0 in (("A", 0.5), ("B", 0.5)):   # next server unknown
        for (w, g, s), p in set_from(ga, gb, srv).items():
            a, b = (sa + 1, sb) if w else (sa, sb + 1)
            res[f"set{cur}"] += w0 * p * w
            if a == 2 or b == 2:
                rest = {(a == 2, 0, 0): 1.0}
            else:
                rest = match_from(a, b, s)
                if cur == 1:
                    res["set2"] += w0 * p * sum(
                        q for (w2, g2, s2), q in set_from(0, 0, s).items() if w2)
            for (mw, n, rg), q in rest.items():
                pq = w0 * p * q
                total_sets = sa + sb + 1 + n
                res["match"] += pq * mw
                res["three_sets"] += pq * (total_sets == 3)
                res["a_2_0"] += pq * (mw and total_sets == 2)
                res["b_2_0"] += pq * ((not mw) and total_sets == 2)
                t = played + g + rg
                res["games"][t] = res["games"].get(t, 0) + pq
    return res


# Pre-match correction for sets/games markets. The point model treats every game as
# independent, so it overrates 3-setters and overs (real matches are more lopsided).
# Fitted separately for each level on its own settled matches (Nov 17 - Dec 15 2026;
# Challenger 775, M15 409, M25 164, W15 330, W35 144, W50/WTA 256; stale 50c prices left out):
# calibrated = 1 / (1 + exp(-(a + b * logit(model))))
SIDE_CAL = {
    "Challenger": {"three": (-0.378, 1.530), "over": (-0.779, 1.583)},
    "M15": {"three": (-0.572, 1.048), "over": (-1.130, 0.788)},
    "M25": {"three": (-0.861, 0.669), "over": (-1.151, 0.806)},
    "W15": {"three": (-0.539, 1.024), "over": (-0.969, 1.003)},
    "W35": {"three": (-0.291, 2.641), "over": (-1.420, 3.087)},
    "W50+WTA": {"three": (-0.551, 1.467), "over": (-0.887, 1.780)},
}


def cal_group(level):
    """Map a tournament level (bot.level_of) to its correction, or None."""
    lv = (level or "").upper()
    if lv == "CHALLENGER":
        return "Challenger"
    if lv in ("M15", "M25", "W15", "W35"):
        return lv
    if lv.startswith("WTA") or lv in ("W50", "W60", "W75", "W100"):
        return "W50+WTA"
    return None


def _cal(p, ab):
    import math
    p = min(max(p, 0.01), 0.99)
    a, b = ab
    return 1 / (1 + math.exp(-(a + b * math.log(p / (1 - p)))))


def calibrate_side(kind, p, probs, group="Challenger"):
    """Corrected pre-match chance for outcome 0 of a sets/games market."""
    if p is None or group not in SIDE_CAL:
        return p
    cal = SIDE_CAL[group]
    if kind == "tennis_set_totals":
        return _cal(p, cal["three"])
    if kind == "tennis_match_totals":
        return _cal(p, cal["over"])
    if kind == "tennis_set_handicap":
        three = probs.get("three_sets")
        if three is None or three >= 0.99:
            return p
        new3 = _cal(three, cal["three"])
        return min(p * (1 - new3) / (1 - three), 0.99)   # fewer 3-setters = more 2-0 wins
    return p


def p_over(games, line):
    return sum(p for t, p in games.items() if t > line)
