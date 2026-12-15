import csv,glob,json,re,sys,urllib.request,collections,math
sys.path.insert(0,'.')
import model, bot
R=[]
for f in sorted(glob.glob('data/snapshots_*.csv')): R+=list(csv.DictReader(open(f)))
W={}
for f in ('data/results.csv','data/recovered/results.csv'):
    for r in csv.DictReader(open(f)):
        if r['winner'] in ('home','away'): W[r['slug']]=1 if r['winner']=='home' else 0
lv={}
def level(slug):
    if slug not in lv:
        try:
            e=json.load(urllib.request.urlopen(urllib.request.Request("https://gamma-api.polymarket.com/events?slug="+slug,headers={"User-Agent":"x"}),timeout=15))[0]
            lv[slug]=bot.level_of(e['title'],slug)
            if slug not in W:
                m=[m for m in e['markets'] if m.get('sportsMarketType')=='moneyline' or True][0]
                o=json.loads(m['outcomes']);p=json.loads(m['outcomePrices'])
                if m.get('closed') and max(map(float,p))>.95: W.setdefault(slug,('O',o[[float(x) for x in p].index(max(map(float,p)))]))
        except Exception: lv[slug]='?'
    return lv[slug]
rows=[]
for r in R:
    if not r['prior_home'] or not r['score']: continue
    sets=bot.parse_sets(r['score'])
    if not sets: continue
    lvl=level(r['slug'])
    w=W.get(r['slug'])
    if isinstance(w,tuple): w=1 if w[1]==r['home'] else 0 if w[1]==r['away'] else None
    if w is None: continue
    try: mid=(float(r['home_ask'])+float(r['home_bid']))/2 if r['home_bid'] else float(r['home_ask'])
    except: continue
    rows.append(dict(slug=r['slug'],lvl=lvl,tour=r['tour'],prior=float(r['prior_home']),sets=sets,y=w,mid=mid))
json.dump(rows,open('/tmp/fitrows.json','w'))
print(len(rows),'rows',len(set(x['slug'] for x in rows)),'matches',collections.Counter(x['lvl'] for x in rows))
