import json,requests,datetime as dt,concurrent.futures as cf,re
S=requests.Session(); S.headers['User-Agent']='x'
E=json.load(open('events.json'))
def P(x): 
    try: return json.loads(x) if isinstance(x,str) else x
    except: return None
rows=[]
for e in E:
    if e.get('startTime','')<'2026-11-17': continue
    ms=e.get('markets',[])
    ml=[m for m in ms if m.get('sportsMarketType')=='moneyline']
    if not ml: continue
    ml=ml[0]; o=P(ml['outcomes']); pr=P(ml['outcomePrices']); tk=P(ml['clobTokenIds'])
    if not(o and pr and tk) or len(o)!=2: continue
    pr=[float(x) for x in pr]
    if max(pr)<.95: continue
    st=[m for m in ms if m.get('sportsMarketType')=='tennis_set_totals']
    gt=[m for m in ms if m.get('sportsMarketType')=='tennis_match_totals' and float(m.get('line') or 0)==21.5]
    def res(m):
        if not m: return None,None
        p=[float(x) for x in P(m[0]['outcomePrices'])]
        return (p[0]>.5 if max(p)>.95 else None), P(m[0]['clobTokenIds'])[0]
    three,t3=res(st); over,tov=res(gt)
    teams={t.get('name'):t for t in e.get('teams') or []}
    def cc(n):
        t=teams.get(n) or {}
        m=re.search(r'country-flags/([a-z]{2,3})\.png',t.get('logo') or '')
        return m.group(1) if m else None
    rows.append(dict(slug=e['slug'],title=e.get('title'),tourn=(e.get('title') or '').split(':')[0].strip(),start=e['startTime'],
        p1=o[0],p2=o[1],c1=cc(o[0]),c2=cc(o[1]),w1=pr[0]>.5,three=three,over=over,tok1=tk[0],tok3=t3,tokov=tov,score=e.get('score')))
print(len(rows))
def hist(tok,st):
    if not tok: return None
    try:
        d=S.get('https://data-api.polymarket.com/v2/prices-history',params={'token_id':tok,'start':st-36*3600,'end':st},timeout=30).json()['data']
        d=[(p['timestamp'],p['price']) for p in d if p.get('resolution_seconds')]
        return d
    except Exception: return None
def work(r):
    st=int(dt.datetime.fromisoformat(r['start'].replace('Z','+00:00')).timestamp())
    r['st']=st
    for k in ('tok1','tok3','tokov'): r['h_'+k]=hist(r[k],st)
    return r
with cf.ThreadPoolExecutor(16) as ex: rows=list(ex.map(work,rows))
json.dump(rows,open('rows.json','w'))
print('with ml hist',sum(bool(r['h_tok1']) for r in rows))
