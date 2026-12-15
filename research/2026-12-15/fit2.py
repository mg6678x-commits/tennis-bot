import json,sys,collections,math
sys.path.insert(0,'.')
import model
rows=json.load(open('/tmp/fitrows.json'))
cnt=collections.Counter(r['slug'] for r in rows)
def ll(p,y): p=min(max(p,.01),.99); return -(y*math.log(p)+(1-y)*math.log(1-p))
cache={}
def fair(prior,sets,s):
    k=(round(prior,3),tuple(map(tuple,sets)),s)
    if k not in cache:
        model.S_AVG['x']=s
        cache[k]=model.live_match_prob(prior,'x',[tuple(x) for x in sets])
    return cache[k]
groups=collections.defaultdict(list)
for r in rows: groups[r['lvl'] if r['lvl']!='W35' else 'W50'].append(r)
groups['ALL']=rows
grid=[0.52,0.54,0.56,0.58,0.60,0.62,0.64,0.66]
for g,rs in sorted(groups.items()):
    tw=sum(1/cnt[r['slug']] for r in rs)
    def score(fn):
        L=B=0
        for r in rs:
            p=fn(r)
            if p is None: continue
            w=1/cnt[r['slug']]; L+=w*ll(p,r['y']); B+=w*(p-r['y'])**2
        return L/tw,B/tw
    cur=score(lambda r: fair(r['prior'],r['sets'],model.S_AVG[r['tour']] if r['tour'] in ('men','women') else .58))
    mkt=score(lambda r: r['mid'])
    res=[(s,)+score(lambda r,s=s: fair(r['prior'],r['sets'],s)) for s in grid]
    best=min(res,key=lambda x:x[1])
    print(f"{g:4} matches {len({r['slug'] for r in rs}):3} | market LL {mkt[0]:.3f} B {mkt[1]:.3f} | current LL {cur[0]:.3f} B {cur[1]:.3f} | best s={best[0]} LL {best[1]:.3f} B {best[2]:.3f}")
    print('     grid LL',[round(x[1],3) for x in res])
