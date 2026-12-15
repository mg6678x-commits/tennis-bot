import json,math,numpy as np,sys
sys.path.insert(0,'.')
import model
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import KFold
F=json.load(open('feats.json'))
lg=lambda p: math.log(min(max(p,.01),.99)/(1-min(max(p,.01),.99)))
cache={}
def implied(p):
    k=round(p,2)
    if k not in cache:
        r=model.side_probs(k,'men',[(0,0)]); cache[k]=(r['three_sets'],model.p_over(r['games'],21.5))
    return cache[k]
for tgt,idx in (('three',0),('over',1)):
    rows=[r for r in F if r[tgt] is not None]
    x=np.array([[lg(implied(r['mkt'])[idx])] for r in rows]); y=np.array([int(r[tgt]) for r in rows])
    m=LogisticRegression(C=100).fit(x,y); a,b=m.intercept_[0],m.coef_[0][0]
    # out-of-sample check
    L0=L1=0
    for tr,te in KFold(5,shuffle=True,random_state=0).split(x):
        mm=LogisticRegression(C=100).fit(x[tr],y[tr]); p=mm.predict_proba(x[te])[:,1]; q=1/(1+np.exp(-x[te][:,0]))
        L1+=-np.sum(y[te]*np.log(p)+(1-y[te])*np.log(1-p)); L0+=-np.sum(y[te]*np.log(q)+(1-y[te])*np.log(1-q))
    print(tgt,'a',round(a,3),'b',round(b,3),'logloss raw',round(L0/len(y),4),'calibrated',round(L1/len(y),4))
