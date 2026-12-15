import json,math,numpy as np
exec(open('fitw.py').read().split("groups=['longshot'")[0])
R=json.load(open('rows.json')); stmap={r['slug']:r['start'] for r in R}
for r in F: r['start']=stmap[r['slug']]
def ll(p,y): p=np.clip(p,.01,.99); return float(-np.mean(y*np.log(p)+(1-y)*np.log(1-p)))
def blend_eval(rows,key,w):
    y=np.array([r['y'] for r in rows]); m=np.array([lg(r['mkt']) for r in rows]); e=np.array([lg(r[key]) for r in rows])
    p=1/(1+np.exp(-((1-w)*m+w*e))); return ll(p,y)
for lo,hi in (('2026-11-17','2026-12-01'),('2026-12-01','2026-12-08'),('2026-12-08','2026-12-12'),('2026-12-12','2026-12-31')):
    rs=[r for r in F if 'elo_s' in r and lo<=r['start']<hi]
    if not rs: continue
    print(lo,hi,len(rs),'market',round(blend_eval(rs,'elo_s',0),4),' 30% elo',round(blend_eval(rs,'elo_s',.3),4),' 50% elo',round(blend_eval(rs,'elo_s',.5),4),' elo only',round(blend_eval(rs,'elo_s',1),4))
rs=[r for r in F if 'pin' in r]
print('\nPinnacle subset',len(rs))
for w in (0,.25,.5,.75,1): print('  weight on Pinnacle',w, round(blend_eval(rs,'pin',w),4))
