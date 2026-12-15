import json,math,numpy as np
exec(open('fitw.py').read().split("groups=['longshot'")[0])
groups=['longshot','drift_open','drift_6h','altitude','clay','indoor','home','fatigue_count','fatigue_rest','fatigue_last','hour']
X,y=report(F,'ALL, no Elo (Elo file leaks results before Dec 1)',groups)
# simple price-bucket calibration check: favorites vs underdogs
m=np.array([r['mkt'] for r in F]); 
for lo,hi in ((.03,.25),(.25,.4),(.4,.6),(.6,.75),(.75,.97)):
    s=(m>=lo)&(m<hi); print(f'   price {lo:.2f}-{hi:.2f}: n={s.sum():3d} avg price {m[s].mean():.3f} won {y[s].mean():.3f}')
for k,lab in (('alt','altitude >1km'),):
    s=np.array([r['alt']>1 for r in F]); fav=np.maximum(m,1-m); favwon=np.where(m>=.5,y,1-y)
    print(f'   favorites at altitude: n={s.sum()} price {fav[s].mean():.3f} won {favwon[s].mean():.3f} | elsewhere price {fav[~s].mean():.3f} won {favwon[~s].mean():.3f}')
for k in ('indoor','clay'):
    s=np.array([r[k]==1 for r in F]); fav=np.maximum(m,1-m); favwon=np.where(m>=.5,y,1-y)
    print(f'   favorites {k}: n={s.sum()} price {fav[s].mean():.3f} won {favwon[s].mean():.3f} | not {k}: price {fav[~s].mean():.3f} won {favwon[~s].mean():.3f}')
s=np.array([(r['home1']-r['home2'])!=0 for r in F]); hp=np.array([r['mkt'] if r['home1'] else 1-r['mkt'] for r in F]); hw=np.array([r['y'] if r['home1'] else 1-r['y'] for r in F])
print(f'   home player: n={s.sum()} price {hp[s].mean():.3f} won {hw[s].mean():.3f}')
