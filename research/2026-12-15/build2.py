import json,requests,datetime as dt,concurrent.futures as cf,re
S=requests.Session(); S.headers['User-Agent']='x'
E=json.load(open('events_itf_wta.json'))
rows=[]
for e in E:
    t=e.get('title') or ''
    m=re.match(r'\s*([WM]\d{2,3})\b',t); lvl=m.group(1) if m else ('WTA' if e['slug'].startswith('wta-') else None)
    if not lvl or not e.get('startTime'): continue
    ml=[x for x in e.get('markets',[]) if x.get('sportsMarketType')=='moneyline']
    if not ml: continue
    ml=ml[0]
    try:
        o=json.loads(ml['outcomes']); p=[float(x) for x in json.loads(ml['outcomePrices'])]; tk=json.loads(ml['clobTokenIds'])
    except Exception: continue
    if max(p)<.95: continue
    sc=re.sub(r'\(\d+-\d+\)','',e.get('score') or '')
    sets=[(int(a),int(b)) for a,b in re.findall(r'(\d+)-(\d+)',sc)]
    if len(sets) not in (2,3): continue
    # skip retirements / odd: each set must be complete
    ok=all((max(a,b)>=6 and abs(a-b)>=2) or sorted((a,b))==[6,7] or (i==2 and max(a,b)>=10) for i,(a,b) in enumerate(sets))
    if not ok: continue
    w1=sum(a>b for a,b in sets)>sum(b>a for a,b in sets)
    if w1!=(p[0]>.5): continue      # score/winner mismatch -> skip
    mtb=len(sets)==3 and max(sets[2])>=10     # match tiebreak instead of 3rd set
    games=sum(a+b for a,b in sets[:2])+(1 if mtb else (sum(sets[2]) if len(sets)==3 else 0))
    st=int(dt.datetime.fromisoformat(e['startTime'].replace('Z','+00:00')).timestamp())
    side={}
    for x in e.get('markets',[]):
        k=x.get('sportsMarketType')
        if k in ('tennis_set_totals','tennis_match_totals'):
            try:
                pp=[float(v) for v in json.loads(x['outcomePrices'])]
                side[f"{k}:{x.get('line')}"]=(json.loads(x['clobTokenIds'])[0], pp[0]>.5)
            except Exception: pass
    rows.append(dict(slug=e['slug'],lvl=lvl,st=st,tok=tk[0],y=int(w1),three=int(len(sets)==3),mtb=int(mtb),games=games,side=side))
print(len(rows))
def close(r):
    try:
        d=S.get('https://data-api.polymarket.com/v2/prices-history',params={'token_id':r['tok'],'start':r['st']-12*3600,'end':r['st']},timeout=30).json()['data']
        d=[(p['timestamp'],p['price']) for p in d if p.get('resolution_seconds')]
        last30=[p for t,p in d if t>=r['st']-1800]
        if not d or (last30 and max(last30)-min(last30)>.08): r['mkt']=None
        else: r['mkt']=d[-1][1]
    except Exception: r['mkt']=None
    return r
with cf.ThreadPoolExecutor(16) as ex: rows=list(ex.map(close,rows))
rows=[r for r in rows if r['mkt'] and .03<r['mkt']<.97]
json.dump(rows,open('itf_wta_rows.json','w'))
import collections; print(len(rows),collections.Counter(r['lvl'] for r in rows), 'match tiebreak 3rd sets',sum(r['mtb'] for r in rows))
