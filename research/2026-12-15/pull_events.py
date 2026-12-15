import json,requests
S=requests.Session(); S.headers['User-Agent']='x'
out={};off=0
while True:
    r=S.get('https://gamma-api.polymarket.com/events',params={'series_slug':'atp','closed':'true','limit':100,'offset':off,'order':'startTime','ascending':'false'},timeout=60)
    d=r.json() if r.status_code==200 else []
    if not d: break
    for e in d: out[e['slug']]=e
    old=min((e.get('startTime') or '9') for e in d)
    print(off,len(d),old,flush=True)
    if old<'2026-11-17': break
    off+=len(d)
json.dump(list(out.values()),open('events.json','w')); print(len(out))
