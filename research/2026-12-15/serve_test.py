import json,sys,urllib.request,datetime as dt,math
sys.path.insert(0,'.')
import model
H={'Max Purcell':(.878,.260),'Oleg Prihodko':(.775,.204),'Yaroslav Demin':(.742,.262),'Naoya Honda':(.786,.260),
'Seong-Chan Hong':(.769,.282),'Spencer Johnson':(.839,.228),'Juan Pablo Ficovich':(.742,.253),'Juan Sebastian Gomez':(.570,.276),
'Federico Arnaboldi':(.696,.260),'Benjamin Willwerth':(.711,.182),'Svyatoslav Gulin':(.760,.309),'Fausto Tabacco':(.563,.363),
'Yanaki Milev':(.727,.295),'Giulio Perego':(.750,.167),'Valentin Basel':(.637,.227),'Nicolas Hollender':(.721,.248),
'Matisse Bobichon':(.821,.152),'Millen Hurrion':(.732,.230),'Leonardo Rossi':(.740,.228),'Loann Massard':(.726,.253),
'Robin Catry':(.816,.223),'Alec Deckers':(.859,.184),'Federico Iannaccone':(.712,.362),'Martin Borisiouk':(.854,.211),
'Florent Bax':(.809,.159),'Thijs Boogaard':(.750,.212),'Jesse Delaney':(.616,.239),'Kunanan Pantaratorn':(.639,.286),
'Tomas Martinez':(.624,.354),'Enrique Bogo':(.514,.139)}
M=[m for m in json.load(open('/tmp/ch_matches.json')) if m['p1'] in H and m['p2'] in H]
def get(u): return json.load(urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"x"}),timeout=20))
def pre(tok,st):
    d=[p for p in get(f"https://data-api.polymarket.com/v2/prices-history?token_id={tok}&start={st-6*3600}&end={st}")['data'] if p.get('resolution_seconds')]
    return d[-1]['price'] if d else None
AVGH=0.735
def s_for_hold(h):
    lo,hi=.4,.8
    for _ in range(40):
        m=(lo+hi)/2
        lo,hi=(m,hi) if model.game_hold(m)<h else (lo,m)
    return (lo+hi)/2
def side(prior,s_avg):
    model.S_AVG['t']=s_avg
    r=model.side_probs(prior,'t',[(0,0)]); return r['three_sets'],model.p_over(r['games'],21.5),r['match']
def ll(p,y): p=min(max(p,.02),.98); return -math.log(p if y else 1-p)
rows=[]
for m in M:
    st=int(dt.datetime.fromisoformat(m['start'].replace('Z','+00:00')).timestamp())
    pw,p3,po=pre(m['tok'],st),pre(m['sttok'],st),pre(m['gttok'],st)
    if None in (pw,p3,po): print('skip',m['p1']); continue
    (h1,b1),(h2,b2)=H[m['p1']],H[m['p2']]
    hA=h1-(b2-(1-AVGH)); hB=h2-(b1-(1-AVGH))
    cur=side(pw,0.61)
    hyb=side(pw,s_for_hold((hA+hB)/2))
    # full hold model: gap from data too
    sA,sB=s_for_hold(hA),s_for_hold(hB)
    f=model.make_solver(sA,sB); win=.5*f(0,0,0,0,'A')+.5*f(0,0,0,0,'B')
    full=side(win,s_for_hold((hA+hB)/2))
    rows.append(dict(n=f"{m['p1']} v {m['p2']}",y3=m['three'],yo=m['over'],yw=m['w1'],mkt=(p3,po,pw),cur=cur,hyb=hyb,full=full,hold=(round(hA,3),round(hB,3))))
for r in rows: print(r['n'][:34].ljust(34),'3s',int(r['y3']),'mkt',round(r['mkt'][0],2),'cur',round(r['cur'][0],2),'hyb',round(r['hyb'][0],2),'| ov',int(r['yo']),'mkt',round(r['mkt'][1],2),'cur',round(r['cur'][1],2),'hyb',round(r['hyb'][1],2),'| win mkt',round(r['mkt'][2],2),'full',round(r['full'][2],2),int(r['yw']))
n=len(rows); print('n',n)
for name in ('mkt','cur','hyb','full'):
    a=sum(ll(r[name][0],r['y3']) for r in rows)/n; b=sum(ll(r[name][1],r['yo']) for r in rows)/n; c=sum(ll(r[name][2],r['yw']) for r in rows)/n
    print(f'{name:5} logloss 3sets {a:.3f}  over21.5 {b:.3f}  winner {c:.3f}')
