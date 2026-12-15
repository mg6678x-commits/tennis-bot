import json,re,unicodedata,statistics as S,datetime as dt,math,csv,collections
R=json.load(open('rows.json')); E=json.load(open('events.json'))
T={ # country, surface, indoor, altitude m
'Copenhagen':('dnk','hard',1,10),'Monastir 2':('tun','hard',0,10),'Monastir 3':('tun','hard',0,10),'Ankara':('tur','hard',1,938),
'Trnava':('svk','hard',1,146),'Trnava 2':('svk','hard',1,146),'Nonthaburi 3':('tha','hard',0,5),'Nonthaburi 4':('tha','hard',0,5),
'Soma Bay 2':('egy','hard',0,10),'Hersonissos 4':('grc','hard',0,20),'Hersonissos 5':('grc','hard',0,20),'Yokohama':('jpn','hard',0,40),
'Playford':('aus','hard',0,30),'Rio de Janeiro':('bra','clay',0,10),'Temuco':('chl','hard',0,114),'San Salvador':('slv','hard',0,660),
'Florianopolis':('bra','clay',0,10),'La Paz':('bol','clay',0,3640),'La Paz 2':('bol','clay',0,3640),'Drummondville':('can','hard',1,90),
'Chisinau 2':('mda','hard',1,85),'Chisinau Indoors':('mda','hard',1,85),'Montevideo':('ury','clay',0,40),'Bogota 2':('col','clay',0,2600),
'Bogota (Los Lagartos)':('col','clay',0,2600),'Champaign':('usa','hard',1,230),'Kobe':('jpn','hard',1,10),'Metz':('fra','hard',1,190),
'Helsinki':('fin','hard',1,20),'Sydney':('aus','hard',0,30),'Guanzate':('ita','hard',1,330),'Blumenau':('bra','clay',0,20)}
def norm(s):
    s=unicodedata.normalize('NFKD',s or ''); s=''.join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r'[^a-z ]',' ',s).split()
elo={}
for r in json.load(open('elo.json'))[1:]:
    n=norm(r[0]); 
    if not n: continue
    def num(x):
        try: return float(x)
        except: return None
    elo[(n[0][0],n[-1])]=(num(r[2]),num(r[3]),num(r[4]))
def elo_of(name):
    n=norm(name); return elo.get((n[0][0],n[-1])) if n else None
# pinnacle closes
pin={}
for l in open('bt_rows.jsonl'):
    x=json.loads(l)
    if x.get('slug') and x.get('close_fair1') is not None: pin[x['slug']]=(x['p1'],x['close_fair1'])
for r in csv.DictReader(open('sharp_log.csv')):
    if r['slug']: pin[r['slug']]=(r['p1'],float(r['pin_fair_p1']))  # latest scan wins
# player schedule for fatigue
def games_of(score):
    if not score: return None
    t=0
    for a,b in re.findall(r'(\d+)-(\d+)',re.sub(r'\(\d+-\d+\)','',score)): t+=int(a)+int(b)
    return t
sched=collections.defaultdict(list)
for e in E:
    st=e.get('startTime'); ms=[m for m in e.get('markets',[]) if m.get('sportsMarketType')=='moneyline']
    if not st or not ms: continue
    try: o=json.loads(ms[0]['outcomes'])
    except: continue
    ts=dt.datetime.fromisoformat(st.replace('Z','+00:00')).timestamp()
    g=games_of(e.get('score')); nsets=len(re.findall(r'\d+-\d+',re.sub(r'\(\d+-\d+\)','',e.get('score') or '')))
    for p in o: sched[p].append((ts,g,nsets))
out=[]
for r in R:
    tn=T.get(r['tourn'])
    if not tn: continue
    h=r['h_tok1']
    if not h or len(h)<3: continue
    st=r['st']
    pre=[p for t,p in h if t<=st]
    if not pre: continue
    close=pre[-1]
    last30=[p for t,p in h if st-1800<=t<=st]
    if last30 and max(last30)-min(last30)>.08: continue   # likely already started
    if not(.03<close<.97): continue
    opn=h[0][1]
    def at(sec):
        c=[p for t,p in h if t<=st-sec]; return c[-1] if c else opn
    f=dict(slug=r['slug'],tourn=r['tourn'],y=int(r['w1']),three=r['three'],over=r['over'],mkt=close,open=opn,
           drift=close-opn,drift6=close-at(6*3600),t6=at(6*3600),hour=dt.datetime.utcfromtimestamp(st).hour,
           country=tn[0],clay=int(tn[1]=='clay'),indoor=tn[2],alt=tn[3]/1000,
           home1=int(r['c1']==tn[0]),home2=int(r['c2']==tn[0]))
    for k,tok in (('m3','h_tok3'),('mov','h_tokov')):
        hh=r.get(tok) or []; pp=[p for t,p in hh if t<=st]; f[k]=pp[-1] if pp else None
    e1,e2=elo_of(r['p1']),elo_of(r['p2'])
    if e1 and e2 and e1[0] and e2[0]:
        sf=1 if tn[1]=='hard' else 2
        a=e1[sf] or e1[0]; b=e2[sf] or e2[0]
        f['elo']=1/(1+10**((e2[0]-e1[0])/400)); f['elo_s']=1/(1+10**((b-a)/400))
    pn=pin.get(r['slug'])
    if pn:
        n1=norm(pn[0]); f['pin']=pn[1] if n1 and n1[-1] in norm(r['p1']) else 1-pn[1]
    for i,p in ((1,r['p1']),(2,r['p2'])):
        prev=[x for x in sched[p] if x[0]<st-3600]
        prev.sort()
        f[f'n3_{i}']=sum(1 for x in prev if x[0]>st-72*3600)
        f[f'n7_{i}']=sum(1 for x in prev if x[0]>st-7*86400)
        last=prev[-1] if prev else None
        f[f'hrs_{i}']=min((st-last[0])/3600,240) if last else 240
        f[f'lastg_{i}']=(last[1] or 0) if last and st-last[0]<48*3600 else 0
        f[f'last3s_{i}']=int(last[2]==3) if last and st-last[0]<48*3600 else 0
    out.append(f)
json.dump(out,open('feats.json','w'))
print(len(out),'matches','elo',sum('elo' in f for f in out),'pin',sum('pin' in f for f in out),'m3',sum(f['m3'] is not None for f in out),'mov',sum(f['mov'] is not None for f in out))
print('alt>1km',sum(f['alt']>1 for f in out),'home either',sum(f['home1'] or f['home2'] for f in out))
