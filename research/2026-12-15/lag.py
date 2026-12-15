import csv,collections,glob,datetime as dt,statistics as S
R=[]
for f in sorted(glob.glob('data/snapshots_*.csv')): R+=list(csv.DictReader(open(f)))
g=collections.defaultdict(list)
for r in R: g[r['game_id']].append(r)
def mid(r):
    try:
        a=float(r['home_ask']); b=float(r['home_bid']) if r['home_bid'] else None
        return (a+b)/2 if b is not None else a
    except: return None
def T(r): return dt.datetime.fromisoformat(r['time_utc'])
def games(s): 
    tot=[]
    for x in s.split():
        a,b=x.split('-')[:2]; tot.append((int(a.split('(')[0]),int(b.split('(')[0])))
    return tot
ev=[]
for k,v in g.items():
    v.sort(key=lambda r:r['time_utc'])
    for i in range(1,len(v)-3):
        a,b=v[i-1],v[i]
        if a['score']==b['score']: continue
        if not (a['fair_home'] and b['fair_home']): continue
        fa,fb=float(a['fair_home']),float(b['fair_home'])
        dfair=fb-fa
        if abs(dfair)<0.06: continue    # big model swing ~ a break or set
        if (T(b)-T(a)).total_seconds()>90: continue
        p0,p1=mid(a),mid(b)
        # follow while score same or changed (take +1,+2,+3 rows within 4 min)
        fut=[(int((T(x)-T(b)).total_seconds()),mid(x),x['score']) for x in v[i+1:i+5] if (T(x)-T(b)).total_seconds()<=240]
        if p0 is None or p1 is None or not fut: continue
        s=1 if dfair>0 else -1
        ev.append(dict(game=k,score=b['score'],dfair=dfair*s,move1=(p1-p0)*s,fut=[(t,(m-p0)*s,sc==b['score']) for t,m,sc in fut if m is not None],gap_before=(fa-p0)*s,gap_after=(fb-p1)*s,p0=p0))
print('events',len(ev))
m1=[e['move1'] for e in ev]; df=[e['dfair'] for e in ev]
print('model swing median',round(S.median(df),3),'price move at first snapshot median',round(S.median(m1),3))
# later move, only when score unchanged
for lag in (60,120,180):
    xs=[]
    for e in ev:
        c=[m for t,m,same in e['fut'] if same and abs(t-lag)<=25]
        if c: xs.append(c[0]-e['move1'])
    if xs: print(f'extra move by +{lag}s (score unchanged): n={len(xs)} median {S.median(xs):+.3f} mean {S.mean(xs):+.3f} share>+3pts {sum(x>.03 for x in xs)/len(xs):.0%}')
print('model-minus-price gap before',round(S.median([e['gap_before'] for e in ev]),3),'after',round(S.median([e['gap_after'] for e in ev]),3))
ga=[e['gap_after']-e['gap_before'] for e in ev]
print('gap widened by >5pts in',sum(x>.05 for x in ga),'of',len(ga))
import json; json.dump(ev,open('/tmp/lag_events.json','w'))
