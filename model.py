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


def stake_for(edge, price, live=True):
    """Current stake rules. edge and price are probabilities (0-1)."""
    edge = round(edge, 4)
    if live and (price < 0.45 or price >= 0.75):  # the biggest leaks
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
