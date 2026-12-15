import json,math,itertools,numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import KFold
F=json.load(open('feats.json'))
lg=lambda p: math.log(min(max(p,.02),.98)/(1-min(max(p,.02),.98)))
def build(rows):
    X={}
    m=np.array([lg(r['mkt']) for r in rows])
    X['mkt']=m[:,None]
    X['longshot']=(m*np.abs(m))[:,None]
    X['elo']=np.array([[lg(r['elo'])-lg(r['mkt'])] if 'elo' in r else [0] for r in rows])
    X['elo_surface']=np.array([[lg(r['elo_s'])-lg(r['mkt'])] if 'elo_s' in r else [0] for r in rows])
    X['drift_open']=np.array([[lg(r['mkt'])-lg(r['open'])] for r in rows])
    X['drift_6h']=np.array([[lg(r['mkt'])-lg(r['t6'])] for r in rows])
    X['altitude']=np.array([[r['alt']*lg(r['mkt'])] for r in rows])
    X['clay']=np.array([[r['clay']*lg(r['mkt'])] for r in rows])
    X['indoor']=np.array([[r['indoor']*lg(r['mkt'])] for r in rows])
    X['home']=np.array([[r['home1']-r['home2']] for r in rows])
    X['fatigue_count']=np.array([[r['n3_1']-r['n3_2'], r['n7_1']-r['n7_2']] for r in rows])
    X['fatigue_rest']=np.array([[ (min(r['hrs_1'],72)-min(r['hrs_2'],72))/24 ] for r in rows])
    X['fatigue_last']=np.array([[ (r['lastg_1']-r['lastg_2'])/10, r['last3s_1']-r['last3s_2']] for r in rows])
    X['hour']=np.array([[math.sin(r['hour']/24*2*math.pi)*lg(r['mkt']), math.cos(r['hour']/24*2*math.pi)*lg(r['mkt'])] for r in rows])
    return X,np.array([r['y'] for r in rows])
def cv(X,y,groups,reps=5):
    A=np.hstack([X[g] for g in groups]); L=[]
    for rep in range(reps):
        for tr,te in KFold(5,shuffle=True,random_state=rep).split(A):
            m=LogisticRegression(C=1.0,fit_intercept=False,max_iter=500).fit(A[tr],y[tr])
            p=np.clip(m.predict_proba(A[te])[:,1],.01,.99)
            L.append(-np.mean(y[te]*np.log(p)+(1-y[te])*np.log(1-p))*len(te))
    return sum(L)/(reps*len(y))
def report(rows,label,extra):
    X,y=build(rows)
    p=np.clip(np.array([r['mkt'] for r in rows]),.01,.99)
    base=-np.mean(y*np.log(p)+(1-y)*np.log(1-p))
    print(f'\n== {label}: {len(rows)} matches | market price as-is: {base:.4f} | market refit: {cv(X,y,["mkt"]):.4f}')
    res=[]
    for g in extra:
        res.append((cv(X,y,['mkt',g]),g))
    for s,g in sorted(res): print(f'   mkt + {g:15} {s:.4f}')
    # forward selection
    chosen=['mkt']; best=cv(X,y,chosen)
    while True:
        cand=[(cv(X,y,chosen+[g]),g) for g in extra if g not in chosen]
        if not cand: break
        s,g=min(cand)
        if s<best-0.0005: chosen.append(g); best=s
        else: break
    print('   best mix:',chosen,f'{best:.4f}')
    return X,y
groups=['longshot','elo','elo_surface','drift_open','drift_6h','altitude','clay','indoor','home','fatigue_count','fatigue_rest','fatigue_last','hour']
report(F,'ALL Challenger',groups)
report([r for r in F if 'elo' in r],'With Elo',groups)
report([r for r in F if 'pin' in r],'With Pinnacle (pin as feature)',groups)
