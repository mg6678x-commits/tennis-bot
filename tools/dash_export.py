#!/usr/bin/env python3
"""Build bets.csv for the bot dashboard (Dec 29 2026): every paper and live bet of every bot, one row each.

usage: python3 tools/dash_export.py --tennis <tennis-bot folder> --btc <btc-recorder folder or trades.csv URL> \
           --out data/dashboard/bets.csv
Run by tools/autosave.py before each save, so the phone app (btc-recorder/docs) always has fresh numbers.

Columns: id, bot, mode (live / paper), time_utc, day_et, market, pick, price, odds (American), stake,
result (won / lost / sold / open), pl, pl_per_1.
- live: real orders, real fills and stakes, P/L after the taker fee (fee rebates not counted).
- paper: what each bot's rules would have done at $1 a bet at Polymarket US prices, after the taker fee.
  TT match paper only counts bets the live bot could have bought.
"""
import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

THETA = 0.0695                       # Polymarket US taker fee: THETA * shares * p * (1 - p)
GATEWAY = "https://gateway.polymarket.us"
COLS = ["id", "bot", "mode", "time_utc", "day_et", "market", "pick", "price", "odds", "stake", "result", "pl", "pl_per_1"]


def read(path):
    """Rows of a csv. In GitHub Actions, files under data/tt/ are written by another job (tt-recorder), so they
    are read from the latest main (the copy in this job's folder is hours old)."""
    if os.environ.get("GITHUB_ACTIONS") and "/data/tt/" in path.replace("\\", "/"):
        root, rel = path.split("/data/tt/", 1)
        try:
            out = subprocess.run(["git", "-C", root or ".", "show", f"refs/remotes/origin/main:data/tt/{rel}"],
                                 capture_output=True, text=True, timeout=60)
            if out.returncode == 0:
                return list(csv.DictReader(out.stdout.splitlines()))
        except Exception:  # noqa
            pass
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def day_et(t):
    try:
        d = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return (d.astimezone(timezone.utc) - timedelta(hours=5)).strftime("%Y-%m-%d")


def american(px):
    """Price as American odds text, e.g. 0.68 -> -213, 0.40 -> +150."""
    if px is None or not 0 < px < 1:
        return ""
    if px > 0.5:
        return f"-{round(100 * px / (1 - px))}"
    return f"+{round(100 * (1 - px) / px)}"


def fee(shares, px):
    return THETA * shares * px * (1 - px)


def row(bot, mode, t, market, pick, px, stake, result, pl):
    return dict(bot=bot, mode=mode, time_utc=t[:19] + "Z" if t and not t.endswith("Z") else t, day_et=day_et(t),
                market=market, pick=pick, price=round(px, 4) if px is not None else "", odds=american(px),
                stake=round(stake, 2), result=result,
                pl="" if pl is None else round(pl, 4),
                pl_per_1="" if pl is None or not stake else round(pl / stake, 4))


def per1(px, won):
    """P/L of a $1 bet at price px, after the fee."""
    sh = 1 / px
    return (sh if won else 0) - 1 - fee(sh, px)


_settle = {}
SETTLE_CACHE = ""          # json file of markets already settled (they never change), set in main()


def settlement(slug):
    """1 / 0 once Polymarket settled the market, else None. Settled ones are kept in SETTLE_CACHE."""
    if slug in _settle:
        return _settle[slug]
    v = None
    for i in range(3):
        try:
            req = urllib.request.Request(f"{GATEWAY}/v1/markets/{slug}/settlement",
                                         headers={"User-Agent": "Mozilla/5.0 (bot dashboard)"})
            with urllib.request.urlopen(req, timeout=10) as r:
                x = json.load(r).get("settlement")
            v = float(x) if x is not None else None
            break
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 * (i + 1))
                continue
            break                                   # 404 etc: not settled yet
        except Exception:  # noqa
            time.sleep(1)
    time.sleep(0.15)
    if v is not None:
        _settle[slug] = v
    return v


# ------------------------------------------------------------------ tennis edge bot
def tennis(T):
    res = {r["slug"]: r for r in read(f"{T}/data/results.csv")}
    rv = {r["slug"]: r["winner"] for r in read(f"{T}/data/resolved.csv")}

    def winner(s):
        x = res.get(s)
        return x[x["winner"]] if x and x.get("winner") in ("home", "away") else rv.get(s)

    level = {}
    for r in read(f"{T}/data/alerts_log.csv"):
        level.setdefault((r["game"], r["side"]), r.get("level") or "")
    out, seen = [], set()
    for r in read(f"{T}/data/shadow_us_orders.csv"):
        live = r.get("live") or ""
        name = f"{r['slug']}"
        w = winner(r["slug"])
        # live: every real fill
        if live.startswith("live"):
            sh = sum(float(x) for x in re.findall(r"filled_shares=([\d.]+)", live))
            pxs = [float(x) for x in re.findall(r"fill_px=([\d.]+)", live)]
            if sh > 0 and pxs:
                px = pxs[-1]
                if w:
                    won = w == r["outcome"]
                    pl = sh * ((1 if won else 0) - px) - fee(sh, px)
                    out.append(row("Tennis edge", "live", r["time_utc"], name, r["outcome"], px, sh * px,
                                   "won" if won else "lost", pl))
                else:
                    out.append(row("Tennis edge", "live", r["time_utc"], name, r["outcome"], px, sh * px, "open", None))
        # paper: first alert per match side, at the US price it would have filled at
        if not r["kind"].startswith("edge"):
            continue
        k = (r["slug"], r["outcome"])
        if k in seen or r.get("us_found") != "yes":
            continue
        if level.get(k) == "W15":
            continue
        pxs = [float(x) for x in re.findall(r"fill_px=([\d.]+)", live)]
        sh = sum(float(x) for x in re.findall(r"filled_shares=([\d.]+)", live)) if live.startswith("live") else 0
        if sh and pxs:
            px = pxs[-1]
        else:
            px, lim = fnum(r.get("us_ask")), fnum(r.get("limit"))
            if px is None or lim is None or not 0 < px < 1 or px > lim + 1e-9:
                continue
        seen.add(k)
        if w:
            won = w == r["outcome"]
            out.append(row("Tennis edge", "paper", r["time_utc"], name, r["outcome"], px, 1, "won" if won else "lost",
                           per1(px, won)))
        else:
            out.append(row("Tennis edge", "paper", r["time_utc"], name, r["outcome"], px, 1, "open", None))
    return out


# ------------------------------------------------------------------ pre-match favourites
def prematch(T):
    out = []
    sys.path.insert(0, f"{T}/tools")
    cwd = os.getcwd()
    try:
        os.chdir(T)
        import prematch_report
        legs = prematch_report.legs()
    except Exception as e:  # noqa
        print("prematch paper skipped:", repr(e)[:200], file=sys.stderr)
        legs = []
    finally:
        os.chdir(cwd)
    for x in legs:
        # only matches after the rule was chosen (Dec 27 2026): the older ones were used to pick it (they went 24-0)
        if x["t"] >= "2026-12-27T21" and 0.75 <= x["px"] < 0.90 and x["level"] not in ("M15", "W15"):
            out.append(row("Pre-match favs", "paper", x["t"], x["game"], x["side"], x["px"], 1,
                           "won" if x["won"] else "lost", per1(x["px"], x["won"])))
    for o in read(f"{T}/data/prematch_live_orders.csv"):
        sh, px = fnum(o.get("filled_shares")) or 0, fnum(o.get("fill_px"))
        if sh <= 0 or not px:
            continue
        v = settlement(o["us_slug"])
        if v is None:
            out.append(row("Pre-match favs", "live", o["time_utc"], o["event"], o["player"], px, sh * px, "open", None))
            continue
        won = (v >= 0.5) if o["side"] == "long" else (v < 0.5)
        out.append(row("Pre-match favs", "live", o["time_utc"], o["event"], o["player"], px, sh * px,
                       "won" if won else "lost", sh * ((1 if won else 0) - px) - fee(sh, px)))
    return out


# ------------------------------------------------------------------ table tennis
def tt(T):
    out = []
    for r in read(f"{T}/data/tt/paper_set_settled.csv"):
        px, pl = fnum(r.get("price")), fnum(r.get("pl_per_1"))
        if px is None or pl is None:
            continue
        out.append(row("TT sets", "paper", r["time_utc"], r.get("set_market") or r["slug"], r["player"], px, 1,
                       "won" if r.get("won") == "1" else "lost", pl))
    for o in read(f"{T}/data/tt/live_set_orders.csv"):
        sh, px = fnum(o.get("filled_shares")) or 0, fnum(o.get("fill_px"))
        if sh <= 0 or not px:
            continue
        v = settlement(o["set_market"])
        if v is None:
            out.append(row("TT sets", "live", o["time_utc"], o["set_market"], o["player"], px, sh * px, "open", None))
            continue
        won = (v >= 0.5) if o["side"] == "yes" else (v < 0.5)
        out.append(row("TT sets", "live", o["time_utc"], o["set_market"], o["player"], px, sh * px,
                       "won" if won else "lost", sh * ((1 if won else 0) - px) - fee(sh, px)))
    sys.path.insert(0, f"{T}/tools")
    try:
        from tt_paper import winner_long
    except Exception:  # noqa
        winner_long = None
    resr = {r["slug"]: r for r in read(f"{T}/data/tt/rec_results.csv")}
    # TT match paper = realistic paper (Dec 31 2026, user request): only bets live could have bought, i.e. real
    # fills (at the real price) + bets stopped only by the open-bet cap or daily stop, $1 each, since live began
    # Dec 28. The old paper line also counted bets live could never buy; it is still in data/tt/paper_settled.csv.
    for r in read(f"{T}/data/tt/realistic_backfill.csv") + read(f"{T}/data/tt/realistic_bets.csv"):
        px = fnum(r.get("price"))
        if not px or not 0 < px < 1:
            continue
        wl = winner_long((resr.get(r["slug"]) or {}).get("final_score")) if winner_long else None
        if wl is None and r.get("market"):
            v = settlement(r["market"])
            wl = None if v is None else v >= 0.5
        won = None if wl is None else (wl if r["side"] == "long" else not wl)
        out.append(row("TT match", "paper", r["time_utc"], r["slug"], r["player"], px, 1,
                       "open" if won is None else "won" if won else "lost", None if won is None else per1(px, won)))
    for o in read(f"{T}/data/tt/live_orders.csv"):
        sh, px = fnum(o.get("filled_shares")) or 0, fnum(o.get("fill_px"))
        if sh <= 0 or not px:
            continue
        wl = winner_long((resr.get(o["slug"]) or {}).get("final_score")) if winner_long else None
        if wl is None and o.get("market"):
            v = settlement(o["market"])          # Polymarket's own result when the recorder missed the end
            wl = None if v is None else v >= 0.5
        if wl is None:
            out.append(row("TT match", "live", o["time_utc"], o["slug"], o["player"], px, sh * px, "open", None))
            continue
        won = wl if o["side"] == "long" else not wl
        out.append(row("TT match", "live", o["time_utc"], o["slug"], o["player"], px, sh * px,
                       "won" if won else "lost", sh * ((1 if won else 0) - px) - fee(sh, px)))
    return out


# ------------------------------------------------------------------ BTC 5-minute bot
def btc(B):
    out, open_ = [], {}
    if B.startswith("https://"):
        try:
            with urllib.request.urlopen(f"{B}?t={int(datetime.now().timestamp())}", timeout=20) as f:
                rows = list(csv.DictReader(f.read().decode().splitlines()))
        except Exception as e:  # noqa
            print("btc trades not loaded:", repr(e)[:200], file=sys.stderr)
            rows = []
    else:
        rows = read(f"{B}/data/live/trades.csv")
    for r in rows:
        mode = "live" if r.get("mode") == "live" else "paper" if r.get("mode") == "off" else None
        if not mode:
            continue
        key = (mode, r["slug"])
        if r["event"] == "buy":
            sh, px = fnum(r["shares"]) or 0, fnum(r["price"])
            if sh > 0 and px:
                open_[key] = dict(t=r["time_utc"], side=r["side"], px=px, stake=sh * px, rule=r["rule"], pl=0.0, left=sh,
                                  how=None)
        elif r["event"] in ("sell", "settle") and key in open_:
            o = open_[key]
            o["pl"] += fnum(r["result"]) or 0
            if r["event"] == "sell":
                # a stop order can fill nothing or only part; the bet stays open until every share is gone
                got = fnum(r["shares"]) or 0
                o["left"] -= got
                if got > 0:
                    o["how"] = "sold"
            else:
                o["how"] = o["how"] or ("won" if (fnum(r["price"]) or 0) >= 0.5 else "lost")
                o["done"] = True
            if r["event"] == "settle" or o["left"] <= 0.001:
                out.append(row("BTC 5-min", mode, o["t"], r["slug"], f"{o['side']} (rule {o['rule']})", o["px"],
                               o["stake"], o["how"], o["pl"]))
                open_.pop(key)
    for (mode, slug), o in open_.items():
        out.append(row("BTC 5-min", mode, o["t"], slug, f"{o['side']} (rule {o['rule']})", o["px"], o["stake"],
                       "open", None))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tennis", required=True)
    ap.add_argument("--btc", required=True)
    ap.add_argument("--out", default="bets.csv")
    a = ap.parse_args()
    global SETTLE_CACHE
    SETTLE_CACHE = os.path.join(os.path.dirname(os.path.abspath(a.out)), "settled.json")
    try:
        _settle.update(json.load(open(SETTLE_CACHE)))
    except Exception:  # noqa
        pass
    rows = []
    for part in (lambda: tennis(a.tennis), lambda: prematch(a.tennis), lambda: tt(a.tennis), lambda: btc(a.btc)):
        try:
            rows += part()
        except Exception as e:  # noqa  (one bot's bad row must not stop the others)
            print("part failed:", repr(e)[:200], file=sys.stderr)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    seen, uniq = set(), []
    for r in sorted(rows, key=lambda r: r["time_utc"]):      # one row per bet, whatever the inputs hold
        k = (r["bot"], r["mode"], r["time_utc"], r["market"], r["pick"])
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    rows = uniq
    try:
        with open(SETTLE_CACHE, "w") as f:
            json.dump(_settle, f, sort_keys=True)
    except Exception:  # noqa
        pass
    for i, r in enumerate(rows, 1):
        r["id"] = str(i)
    with open(a.out, "w", newline="") as f:
        w = csv.DictWriter(f, COLS)
        w.writeheader()
        w.writerows(rows)
    from collections import Counter
    c = Counter((r["bot"], r["mode"], r["result"]) for r in rows)
    for k in sorted(c):
        print(k, c[k])


if __name__ == "__main__":
    main()
