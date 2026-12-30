#!/usr/bin/env python3
"""Weather price + forecast recorder (Dec 28 2026). Paper only: no orders, no keys.

Every 5 min : every open Polymarket US weather market (best bid / ask from the events list)
Every 30 min: top-of-book sizes for the same markets
Every hour  : the latest National Blend (NBM) station forecast for every resolution station (IEM)
Each run    : the official NWS daily climate report values (IEM) for every station, to grade later

Files (data/weather/):
  prices_YYYY-MM-DD.csv   ts, event, kind, city, station, date, market, bucket text, lo, hi, bid, ask, bid_qty, ask_qty
  markets.csv             one row per market: rules text and parsed bucket (written once)
  nbm_YYYY-MM-DD.csv      ts, station, runtime, ftime, tmp, txn, xnd, p06, p12, wsp, gst, s06, psn, pra
  cli.csv                 station, date, high, low, precip, snow, wind, gust (updated each run)
"""
import csv
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests

GATEWAY = "https://gateway.polymarket.us"
IEM = "https://mesonet.agron.iastate.edu"
OUT = "data/weather"
RUN_SECONDS = int(os.environ.get("REC_SECONDS", str(5 * 3600 + 40 * 60)))
S = requests.Session()
S.headers["User-Agent"] = "wx-recorder (paper research)"
PRICE_COLS = ["ts", "event", "kind", "city", "station", "date", "market", "bucket", "lo", "hi", "bid", "ask",
              "bid_qty", "ask_qty"]
NBM_COLS = ["ts", "station", "runtime", "ftime", "tmp", "txn", "xnd", "p06", "p12", "wsp", "gst", "s06", "psn", "pra"]
MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                      "september", "october", "november", "december"], 1)}
STATIONS = set()      # filled from the market rules


def get(url, params=None, timeout=15):
    if url.startswith(GATEWAY):   # Dec 30 2026: gateway answers are cached up to 30 s; "_" makes them fresh
        params = dict(params or {}, _=time.time_ns())
    for i in range(3):
        try:
            r = S.get(url, params=params, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                time.sleep(2 * (i + 1))
                continue
            return None
        except Exception:
            time.sleep(1)
    return None


def write(path, cols, rows):
    if not rows:
        return
    os.makedirs(OUT, exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(cols)
        w.writerows(rows)


def parse(m, ev):
    """Kind, station, date and the bucket [lo, hi] (inclusive) from a market's rules text."""
    d = m.get("description") or ""
    t = ev.get("title") or ""
    kind = ("high" if t.startswith("Highest") else "low" if t.startswith("Lowest") else
            "wind" if "wind" in t.lower() else "rain" if "rain" in t.lower() else "snow" if "snow" in t.lower()
            else "other")
    st = (re.findall(r"\((K[A-Z0-9]{3})\)", d) or [""])[0]
    date = (re.findall(r"(20\d\d-\d\d-\d\d)", d) or [""])[0]
    if not date:
        x = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December)"
                      r" (\d{1,2}), (20\d\d)", d)
        if x:
            date = f"{x.group(3)}-{MONTHS[x.group(1).lower()]:02d}-{int(x.group(2)):02d}"
    lo = hi = ""
    a = re.search(r"less than or equal to (-?\d+)", d) or re.search(r"is (-?\d+) mph or below", d)
    b = re.search(r"greater than or equal to (-?\d+)", d) or re.search(r"is (-?\d+) mph or (above|higher|more)", d)
    c = re.search(r"between (-?\d+)\D+?(-?\d+)", d)
    if c:
        lo, hi = int(c.group(1)), int(c.group(2))
    elif a:
        lo, hi = -999, int(a.group(1))
    elif b:
        lo, hi = int(b.group(1)), 999
    city = re.sub(r"^(Highest temperature in|Lowest temperature in|Peak wind in) ", "", t)
    city = re.sub(r" on .*", "", city)
    if kind in ("rain", "snow"):
        x = re.search(r"if (.+?) records", d)
        city = x.group(1) if x else ""
        lo, hi = ("0.01", "") if kind == "rain" else ("0.1", "")
    return kind, city, st, date, lo, hi


def events(now):
    out, off = [], 0
    while off < 600:
        d = get(f"{GATEWAY}/v1/events", {"tagSlug": "weather", "limit": 100, "offset": off, "closed": "false",
                                         "startTimeMin": (now - timedelta(hours=36)).isoformat(),
                                         "startTimeMax": (now + timedelta(days=5)).isoformat()})
        ev = (d or {}).get("events") or []
        out += ev
        if len(ev) < 100:
            break
        off += 100
    return out


def qv(q):
    return (q or {}).get("value", "") if isinstance(q, dict) else ""


def book_sizes(slug):
    d = get(f"{GATEWAY}/v1/markets/{slug}/book")
    md = (d or {}).get("marketData") or {}
    top = lambda lst, f: f(lst, key=lambda x: float(x["px"]["value"])) if lst else None
    b, o = top(md.get("bids"), max), top(md.get("offers"), min)
    return (b or {}).get("qty", ""), (o or {}).get("qty", "")


def record_prices(now, seen, with_sizes):
    rows, meta = [], []
    for ev in events(now):
        for m in ev.get("markets") or []:
            slug = m.get("slug", "")
            if m.get("closed"):
                continue
            kind, city, st, date, lo, hi = parse(m, ev)
            if st:
                STATIONS.add(st)
            if slug not in seen:
                seen.add(slug)
                meta.append([now.isoformat(), ev.get("slug", ""), slug, kind, city, st, date, lo, hi,
                             (m.get("description") or "")[:600].replace("\n", " ")])
            bq = aq = ""
            if with_sizes:
                bq, aq = book_sizes(slug)
            rows.append([now.isoformat(), ev.get("slug", ""), kind, city, st, date, slug,
                         m.get("titleShort") or "", lo, hi, qv(m.get("bestBidQuote")), qv(m.get("bestAskQuote")),
                         bq, aq])
    write(f"{OUT}/prices_{now:%Y-%m-%d}.csv", PRICE_COLS, rows)
    write(f"{OUT}/markets.csv", ["first_seen", "event", "market", "kind", "city", "station", "date", "lo", "hi",
                                  "rules"], meta)
    return len(rows)


def record_nbm(now):
    rows = []
    for st in sorted(STATIONS):
        d = get(f"{IEM}/api/1/mos.json", {"station": st, "model": "NBS"}, timeout=30)
        for r in (d or {}).get("data") or []:
            rows.append([now.isoformat(), st, r.get("runtime"), r.get("ftime"), r.get("tmp"), r.get("txn"),
                         r.get("xnd"), r.get("p06"), r.get("p12"), r.get("wsp"), r.get("gst"), r.get("s06"),
                         r.get("psn"), r.get("pra")])
        time.sleep(0.5)
    write(f"{OUT}/nbm_{now:%Y-%m-%d}.csv", NBM_COLS, rows)
    return len(rows)


def record_cli():
    """NWS daily climate reports (the markets' official result). A day's report is only final the next
    morning, so a day is kept once it is 36 h past its start (Dec 29 2026 fix: same-day preliminary
    reports were saved as final, e.g. Austin Dec 28 high 32F). Recent days are refreshed each run."""
    path = f"{OUT}/cli.csv"
    cols = ["station", "date", "high", "low", "precip", "snow", "wind", "gust"]
    rows = {}
    if os.path.exists(path):
        with open(path) as f:
            rows = {(r["station"], r["date"]): [r[c] for c in cols] for r in csv.DictReader(f)}
    now = datetime.now(timezone.utc)
    final = (now - timedelta(hours=36)).date().isoformat()     # this day and earlier are final
    recent = (now - timedelta(days=4)).date().isoformat()      # re-read these in case they changed
    rows = {k: v for k, v in rows.items() if k[1] <= final}    # drop preliminary days saved before
    n = 0
    for st in sorted(STATIONS):
        d = get(f"{IEM}/json/cli.py", {"station": st, "year": now.year}, timeout=60)
        for r in (d or {}).get("results") or []:
            day = r.get("valid") or ""
            if day > final or ((st, day) in rows and day < recent):
                continue
            new = [st, day, r.get("high"), r.get("low"), r.get("precip"), r.get("snow"),
                   r.get("highest_wind_speed"), r.get("highest_gust_speed")]
            new = ["" if x is None else str(x) for x in new]
            if rows.get((st, day)) != new:
                rows[(st, day)] = new
                n += 1
        time.sleep(0.5)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        w.writerows(v for _, v in sorted(rows.items()))
    os.replace(tmp, path)
    return n


def main():
    t0 = time.time()
    seen = set()
    if os.path.exists(f"{OUT}/markets.csv"):
        with open(f"{OUT}/markets.csv") as f:
            seen = {r["market"] for r in csv.DictReader(f)}
    last_sizes = last_nbm = 0.0
    n = record_prices(datetime.now(timezone.utc), seen, True)
    print("prices", n, "stations", sorted(STATIONS), flush=True)
    print("cli new rows", record_cli(), flush=True)
    while time.time() - t0 < RUN_SECONDS and not os.path.exists(".stop_requested"):   # autosave.py restart
        loop = time.time()
        now = datetime.now(timezone.utc)
        try:
            sizes = loop - last_sizes >= 1800
            n = record_prices(now, seen, sizes)
            if sizes:
                last_sizes = loop
            if loop - last_nbm >= 3600:
                last_nbm = loop
                print(now.strftime("%H:%M"), "prices", n, "nbm rows", record_nbm(now), flush=True)
        except Exception as e:  # noqa
            print("error", repr(e)[:200], flush=True)
        while time.time() - loop < 300 and not os.path.exists(".stop_requested"):
            time.sleep(5)
    print("cli new rows", record_cli(), flush=True)


if __name__ == "__main__":
    main()
