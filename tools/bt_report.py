import json,collections
R=[json.loads(l) for l in open("bt/rows.jsonl")]
S=[r for r in R if r.get('snaps') and r.get('p1_won') is not None]
print('rows',len(R),'with data',len(S),collections.Counter(r['cat'] for r in S))
FEE=0.02
for mins in ('240','120','60','30','15','5'):
    gaps=[];bets=[]
    for r in S:
        s=r['snaps'].get(mins)
        if not s:continue
        for side in (1,2):
            fair=s['fair1'] if side==1 else 1-s['fair1']
            p=s['poly1'] if side==1 else s['poly2']
            if not(0.03<p<0.97):continue
            g=fair-p;gaps.append(abs(g))
            if g>=0.03:
                won=r['p1_won'] if side==1 else not r['p1_won']
                prof=(1-p)/p*(1-FEE) if won else -1
                bets.append((g,prof,r['cat']))
    n=len(bets);pf=sum(b[1] for b in bets)
    big=sum(g>=0.03 for g in gaps)
    print(f"T-{mins:>3}m sides={len(gaps)} gap>=3pts={big} ({100*big/max(1,len(gaps)):.0f}%) mean|gap|={100*sum(gaps)/max(1,len(gaps)):.1f}  bets={n} win={sum(b[1]>0 for b in bets)} profit/$1={pf:+.2f} roi={100*pf/max(1,n):+.0f}%")
