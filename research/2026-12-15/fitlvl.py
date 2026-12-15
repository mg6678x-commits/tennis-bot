import json,math,numpy as np,sys,collections
sys.path.insert(0,'.')
import model
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import KFold
R=[r for r in json.load(open('itf_wta_rows.json')) if abs(r['mkt']-.5)>=.011]
# add challenger rows from earlier dataset
for r in json.load(open('feats.json')):
    if r['three'] is None or r['over'] is None: continue
    R.append(dict(lvl='Challenger',mkt=r['mkt'],y=r['y'],three=int(r['three']),over21=int(r['over']),mtb=0))
for r in R:
    if 'over21' not in r: r['over21']=int(r['games']>21.5)
lg=lambda p: math.log(min(max(p,.01),.99)/(1-min(max(p,.01),.99)))
cache={}
def imp(p,tour):
    k=(round(p,2),tour)
    if k not in cache:
        x=model.side_probs(k[0],tour,[(0,0)]); cache[k]=(x['three_sets'],model.p_over(x['games'],21.5),x['a_2_0'],x['b_2_0'])
    return cache[k]
groups={'Challenger':['Challenger'],'M15':['M15'],'M25':['M25'],'W15':['W15'],'W35':['W35'],'W50+WTA':['W50','WTA']}
cal={}
for g,lv in groups.items():
    rs=[r for r in R if r['lvl'] in lv]
    tour='men' if g in('Challenger','M15','M25') else 'women'
    print(f'\n== {g}: {len(rs)} matches ({tour} model), match-tiebreak 3rd sets {sum(r["mtb"] for r in rs)}')
    print('   fav price | n | fav 2-0 real (model) | 3 sets real (model) | over 21.5 real (model)')
    for lo,hi in ((.5,.6),(.6,.7),(.7,.8),(.8,.9),(.9,1)):
        b=[r for r in rs if lo<=max(r['mkt'],1-r['mkt'])<hi]
        if len(b)<5: continue
        f20=np.mean([ (r['y'] if r['mkt']>=.5 else 1-r['y']) and not r['three'] for r in b])
        m20=np.mean([imp(r['mkt'],tour)[2] if r['mkt']>=.5 else imp(r['mkt'],tour)[3] for r in b])
        print(f'   {lo:.1f}-{hi:.1f} | {len(b):3d} | {f20:.2f} ({m20:.2f}) | {np.mean([r["three"] for r in b]):.2f} ({np.mean([imp(r["mkt"],tour)[0] for r in b]):.2f}) | {np.mean([r["over21"] for r in b]):.2f} ({np.mean([imp(r["mkt"],tour)[1] for r in b]):.2f})')
    out={}
    for key,idx in (('three',0),('over','over21')):
        x=np.array([[lg(imp(r['mkt'],tour)[0 if key=='three' else 1])] for r in rs]); y=np.array([r['three'] if key=='three' else r['over21'] for r in rs])
        m=LogisticRegression(C=100).fit(x,y); a,b=m.intercept_[0],m.coef_[0][0]
        L0=L1=0
        for tr,te in KFold(5,shuffle=True,random_state=0).split(x):
            mm=LogisticRegression(C=100).fit(x[tr],y[tr]); p=mm.predict_proba(x[te])[:,1]; q=1/(1+np.exp(-x[te][:,0]))
            L1+=-np.sum(y[te]*np.log(p)+(1-y[te])*np.log(1-p)); L0+=-np.sum(y[te]*np.log(q)+(1-y[te])*np.log(1-q))
        out[key]=(round(a,3),round(b,3)); print(f'   {key}: a={a:.3f} b={b:.3f}  error raw {L0/len(y):.4f} -> corrected {L1/len(y):.4f}')
    cal[g]=out
json.dump(cal,open('cal_levels.json','w')); print(cal)
