import json,math,numpy as np,sys,collections
sys.path.insert(0,'.')
import model
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import KFold
F=json.load(open('feats.json'))
lg=lambda p: math.log(min(max(p,.02),.98)/(1-min(max(p,.02),.98)))
cache={}
def implied(p):
    k=round(p,2)
    if k not in cache:
        r=model.side_probs(k,'men',[(0,0)]); cache[k]=(r['three_sets'],model.p_over(r['games'],21.5))
    return cache[k]
def cvll(A,y,reps=5):
    L=0
    for rep in range(reps):
        for tr,te in KFold(5,shuffle=True,random_state=rep).split(A):
            m=LogisticRegression(C=1.0,max_iter=500).fit(A[tr],y[tr]); p=np.clip(m.predict_proba(A[te])[:,1],.01,.99)
            L+=-np.sum(y[te]*np.log(p)+(1-y[te])*np.log(1-p))
    return L/(reps*len(y))
for tgt,mk,idx in (('three','m3',0),('over','mov',1)):
    rows=[r for r in F if r[tgt] is not None and r[mk] is not None]
    y=np.array([int(r[tgt]) for r in rows])
    mk_p=np.array([r[mk] for r in rows])
    stale=np.array([abs(r[mk]-.49)<.011 or abs(r[mk]-.5)<.006 for r in rows])
    print(f'\n== {tgt}: {len(rows)} matches, actual rate {y.mean():.3f}, market avg {mk_p.mean():.3f}, stale-looking market prices {stale.mean():.0%}')
    fav=np.array([max(r['mkt'],1-r['mkt']) for r in rows])
    G={'market_price':np.array([[lg(r[mk])] for r in rows]),
       'from_winner_price':np.array([[lg(implied(r['mkt'])[idx])] for r in rows]),
       'fav_strength':np.array([[fav_ - .5] for fav_ in fav]),
       'altitude':np.array([[r['alt']] for r in rows]),'clay':np.array([[r['clay']] for r in rows]),'indoor':np.array([[r['indoor']] for r in rows]),
       'fatigue':np.array([[r['n3_1']+r['n3_2'],(r['lastg_1']+r['lastg_2'])/10,r['last3s_1']+r['last3s_2']] for r in rows]),
       'hour':np.array([[math.sin(r['hour']/24*2*math.pi),math.cos(r['hour']/24*2*math.pi)] for r in rows]),
       'home':np.array([[r['home1']+r['home2']] for r in rows])}
    p=np.clip(mk_p,.01,.99); print('   market price as-is',round(float(-np.mean(y*np.log(p)+(1-y)*np.log(1-p))),4))
    p=np.clip(np.array([implied(r['mkt'])[idx] for r in rows]),.01,.99); print('   your model from winner price',round(float(-np.mean(y*np.log(p)+(1-y)*np.log(1-p))),4))
    print('   always the average rate',round(float(-np.mean(y*np.log(y.mean())+(1-y)*np.log(1-y.mean()))),4))
    base=['from_winner_price']
    single=sorted((cvll(np.hstack([G[g] for g in base+[g]]),y),g) for g in G if g not in base)
    print('   base (model from winner price, refit)',round(cvll(G['from_winner_price'],y),4))
    for s,g in single: print(f'   + {g:15} {s:.4f}')
    chosen=list(base); best=cvll(G['from_winner_price'],y)
    while True:
        c=[(cvll(np.hstack([G[g] for g in chosen+[g]]),y),g) for g in G if g not in chosen]
        if not c: break
        s,g=min(c)
        if s<best-.0005: chosen.append(g); best=s
        else: break
    print('   best mix',chosen,round(best,4))
    for k in ('altitude','clay','indoor'):
        s=np.array([r['alt']>1 if k=='altitude' else r[k]==1 for r in rows])
        print(f'   {k}: n={s.sum()} rate {y[s].mean():.3f} vs others {y[~s].mean():.3f}')

print('\nCalibration by favorite strength (model vs actual):')
for tgt,idx in (('three',0),('over',1)):
    rows=[r for r in F if r[tgt] is not None]
    for lo,hi in ((.5,.6),(.6,.7),(.7,.8),(.8,.9),(.9,1)):
        rs=[r for r in rows if lo<=max(r['mkt'],1-r['mkt'])<hi]
        if rs: print(f'  {tgt} fav {lo:.1f}-{hi:.1f}: n={len(rs):3d} model {np.mean([implied(r["mkt"])[idx] for r in rs]):.3f} actual {np.mean([int(r[tgt]) for r in rs]):.3f}')
