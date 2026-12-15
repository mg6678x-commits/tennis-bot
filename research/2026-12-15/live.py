import json,math,numpy as np,sys,collections
sys.path.insert(0,'.')
import model
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold
R=json.load(open('/tmp/fitrows.json'))
lg=lambda p: math.log(min(max(p,.01),.99)/(1-min(max(p,.01),.99)))
rows=[]
for r in R:
    f=model.live_match_prob(r['prior'],r['tour'] if r['tour'] in ('men','women') else 'men',[tuple(x) for x in r['sets']])
    if f is None or f<=0.005 or f>=0.995: continue
    r['fair']=f; rows.append(r)
cnt=collections.Counter(r['slug'] for r in rows)
w=np.array([1/cnt[r['slug']] for r in rows]); y=np.array([r['y'] for r in rows]); g=np.array([r['slug'] for r in rows])
lp=np.array([lg(r['prior']) for r in rows]); lf=np.array([lg(r['fair']) for r in rows]); lm=np.array([lg(r['mid']) for r in rows])
def wll(p): p=np.clip(p,.01,.99); return float(np.sum(w*-(y*np.log(p)+(1-y)*np.log(1-p)))/w.sum())
print(len(rows),'snapshots',len(cnt),'matches')
print('model as-is',round(wll(1/(1+np.exp(-lf))),4),'| market mid',round(wll(1/(1+np.exp(-lm))),4))
def cvfit(X):
    out=np.zeros(len(y))
    for tr,te in GroupKFold(5).split(X,y,g):
        m=LogisticRegression(C=100,max_iter=1000).fit(X[tr],y[tr],sample_weight=w[tr]); out[te]=m.predict_proba(X[te])[:,1]
    return wll(out)
X1=np.c_[lp,lf-lp]
print('corrected model (prior + score change, refit)',round(cvfit(X1),4))
m=LogisticRegression(C=100,max_iter=1000).fit(X1,y,sample_weight=w); print('   weights: prior',round(m.coef_[0][0],2),'score change',round(m.coef_[0][1],2),'intercept',round(m.intercept_[0],2))
X2=np.c_[lm]; print('market refit',round(cvfit(X2),4))
X3=np.c_[lm,lf-lm]; print('market + model gap',round(cvfit(X3),4))
m=LogisticRegression(C=100,max_iter=1000).fit(X3,y,sample_weight=w); print('   weights: market',round(m.coef_[0][0],2),'model-minus-market',round(m.coef_[0][1],2))
# calibration by state: leader after set 1
def state(r):
    s=r['sets']; done=[x for x in s if (max(x)>=6 and abs(x[0]-x[1])>=2) or sorted(x)==[6,7]]
    return f"sets {sum(a>b for a,b in done)}-{sum(b>a for a,b in done)}"
by=collections.defaultdict(list)
for r in rows: by[state(r)].append(r)
for k,v in sorted(by.items()):
    ww=np.array([1/cnt[r['slug']] for r in v])
    print(f'  {k}: n={len({r["slug"] for r in v}):3d} model {np.average([r["fair"] for r in v],weights=ww):.3f} market {np.average([r["mid"] for r in v],weights=ww):.3f} actual {np.average([r["y"] for r in v],weights=ww):.3f}')

print('\nkeep pre-match price as is, scale only the score change by k:')
for k in (1.0,1.25,1.5,1.75,2.0,2.25,2.5):
    print('  k',k,round(wll(1/(1+np.exp(-(lp+k*(lf-lp))))),4))
