"""Backtest: did betting Polymarket when it was 3+ pts under Pinnacle's fair price pay?
Uses 1 OddsPapi credit (fixture list); Pinnacle history and Polymarket history are free."""
import json, os, re, sys, time, unicodedata, bisect
from datetime import datetime, timedelta, timezone
import requests

K = os.environ["ODDSPAPI_KEY"]
API = "https://api.oddspapi.io/v4"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
OUT = "bt"
os.makedirs(OUT, exist_ok=True)


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z ]", " ", s).split()


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


fx_file = f"{OUT}/fixtures.json"
if not os.path.exists(fx_file):
    r = requests.get(f"{API}/fixtures", params={"sportId": 12, "from": "2026-12-05T00:00:00Z",
                                                "to": "2026-12-14T06:00:00Z", "apiKey": K}, timeout=90)
    json.dump(r.json(), open(fx_file, "w"))
fx = json.load(open(fx_file))
cats = ("Challenger", "WTA 125K", "ITF Men", "ITF Women")
fx = [f for f in fx if f.get("categoryName") in cats and f.get("statusName") == "Finished"
      and "/" not in (f.get("participant1Name") or "")]
print("finished fixtures", len(fx), flush=True)

res_file = f"{OUT}/rows.jsonl"
done = set()
if os.path.exists(res_file):
    done = {json.loads(l)["id"] for l in open(res_file)}


def series(d, mid, oid):
    try:
        pts = d["bookmakers"]["pinnacle"]["markets"][mid]["outcomes"][oid]["players"]["0"]
    except KeyError:
        return []
    return sorted((ts(p["createdAt"]), p["price"], p.get("active")) for p in pts)


def at(s, t):
    i = bisect.bisect_right([x[0] for x in s], t) - 1
    return s[i] if i >= 0 else None


def poly(f):
    a = norm(f["participant1Name"].split(",")[0])[-1]
    b = norm(f["participant2Name"].split(",")[0])[-1]
    try:
        r = requests.get(f"{GAMMA}/public-search", params={"q": f["participant1Name"].split(",")[0],
                         "limit_per_type": 20, "events_status": "all"}, timeout=20).json()
    except Exception:
        return None
    day = f["startTime"][:10]
    prev = (datetime.fromisoformat(day) - timedelta(days=1)).date().isoformat()
    for e in r.get("events", []):
        t = norm(e.get("title", ""))
        sl = e.get("slug", "")
        if a in t and b in t and (day in sl or prev in sl):
            ev = requests.get(f"{GAMMA}/events", params={"slug": sl}, timeout=20).json()
            if not ev:
                continue
            for m in ev[0].get("markets", []):
                if (m.get("sportsMarketType") or "").lower() not in ("moneyline", ""):
                    continue
                outs = json.loads(m["outcomes"]) if isinstance(m["outcomes"], str) else m["outcomes"]
                toks = json.loads(m["clobTokenIds"]) if isinstance(m["clobTokenIds"], str) else m["clobTokenIds"]
                prices = json.loads(m["outcomePrices"]) if isinstance(m["outcomePrices"], str) else m["outcomePrices"]
                q = (m.get("question") or "").lower()
                if len(outs) != 2 or any(w in q for w in ("set", "o/u", "handicap", "total")):
                    continue
                i1 = [k for k, o in enumerate(outs) if a in norm(o)]
                if len(i1) != 1:
                    continue
                return sl, toks[i1[0]], toks[1 - i1[0]], [float(p) for p in prices], i1[0]
    return None


def hist(tok, start):
    params = {"token_id": tok, "start": int(start - 6 * 3600), "end": int(start + 300)}
    for extra in ({"bucket_seconds": 60}, {}):
        try:
            d = requests.get("https://data-api.polymarket.com/v2/prices-history",
                             params={**params, **extra}, timeout=20).json()
        except Exception:
            continue
        pts = [p for p in (d or {}).get("data") or [] if p.get("resolution_seconds")]
        if pts:
            return sorted((p["timestamp"], float(p["price"])) for p in pts)
    return []


n = 0
for f in fx:
    if f["fixtureId"] in done:
        continue
    start = ts(f["startTime"])
    row = {"id": f["fixtureId"], "cat": f["categoryName"], "start": f["startTime"],
           "p1": f["participant1Name"], "p2": f["participant2Name"]}
    try:
        h = requests.get(f"{API}/historical-odds", params={"fixtureId": f["fixtureId"],
                         "bookmakers": "pinnacle", "apiKey": K}, timeout=90)
        if h.status_code == 429:
            time.sleep(6)
            h = requests.get(f"{API}/historical-odds", params={"fixtureId": f["fixtureId"],
                             "bookmakers": "pinnacle", "apiKey": K}, timeout=90)
        d = h.json() if h.status_code == 200 else {}
    except Exception:
        d = {}
    s1, s2 = series(d, "121", "121"), series(d, "121", "122")
    pm = poly(f) if s1 and s2 else None
    if pm:
        sl, t1, t2, final, i1 = pm
        row["slug"] = sl
        row["p1_won"] = final[i1] > 0.5 if max(final) > 0.9 else None
        h1, h2 = hist(t1, start), hist(t2, start)
        snaps = {}
        for mins in (240, 120, 60, 30, 15, 5):
            t = start - mins * 60
            a, b = at(s1, t), at(s2, t)
            x, y = at(h1, t), at(h2, t)
            if a and b and x and y and a[2] and b[2]:
                i_1, i_2 = 1 / a[1], 1 / b[1]
                snaps[mins] = {"fair1": i_1 / (i_1 + i_2), "poly1": x[1], "poly2": y[1],
                               "pin_age_min": (t - a[0]) / 60, "poly_age_min": (t - x[0]) / 60}
        # Pinnacle close (last before start) for CLV
        a, b = at(s1, start), at(s2, start)
        if a and b:
            row["close_fair1"] = (1 / a[1]) / (1 / a[1] + 1 / b[1])
        row["snaps"] = snaps
    with open(res_file, "a") as fo:
        fo.write(json.dumps(row) + "\n")
    n += 1
    if n % 20 == 0:
        print("done", n, flush=True)
    time.sleep(4.8)
print("finished", flush=True)
