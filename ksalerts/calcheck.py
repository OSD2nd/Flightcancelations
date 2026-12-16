"""Weekly calibration check: which way of setting each airport's numbers would have been most accurate?

Replays the track record day by day; every day is scored with settings learned only from the 30 days
before it, so it can't mark its own homework. Methods compared:
  old         the fixed starting weights (4% with no warning signs)
  shift       each airport's everyday risk follows its own last 30 days (in use since Dec 16, 2026)
  shift+lead  the same, plus a separate rescale for 3 days / night before / morning of
  refit:0.05  relearn every weight from the airport's own record (gently)
  refit:0.02  the same, more freely
Writes data/calibration.json; the weather model test page shows it. Run: python -m ksalerts.calcheck
"""
import json, math, sys, collections
from datetime import datetime, date, timedelta
from . import features as F, tracking, clock

cfg=json.load(open('config.json')); clock.setup(cfg)
now=clock.now(); d=tracking.collect(now.date(), days_back=120, now=now)
def settle(o):
    if not o or 'uncertain' in o.lower() or 'not weather' in o.lower(): return None
    return 1 if ('ancel' in o or 'ivert' in o) else 0
lg=lambda p:math.log(max(.005,min(.995,p))/(1-max(.005,min(.995,p)))); sg=lambda z:1/(1+math.exp(-z))
P=datetime.fromisoformat
fl=[(k,v,settle(v.get('outcome'))) for k,v in d.items() if settle(v.get('outcome')) is not None and v.get('p')]
LEADS=(72,24,12,3)
def pt(v,k,h):
    t0=P(k[:10]+'T'+v['sched']); xs=[p for p in v['p'] if (t0-P(p[0])).total_seconds()/3600>=h]
    return xs[-1] if xs else None
rows=[]   # day, ap, lead, published p (without shift), feats, outcome, hours
for k,v,o in fl:
    for h in LEADS:
        q=pt(v,k,h)
        if not q: continue
        raw=sg(lg(q[1]/100)-(q[4] if len(q)>4 and q[4] else 0))
        t0=P(k[:10]+'T'+v['sched']); hh=(t0-P(q[0])).total_seconds()/3600
        rows.append(dict(day=k[:10],ap=k[11:14],lead=h,p=raw,f=q[2] if len(q)>2 else {},o=o,hh=hh))
days=sorted({r['day'] for r in rows})
def shift(train,ap,k0=20):
    xs=[(r['p'],r['o']) for r in train if r['ap']==ap and r['lead']==24]
    if not xs: return 0
    rate=sum(o for _,o in xs)/len(xs); a,b=-6,6
    for _ in range(40):
        m=(a+b)/2
        if sum(sg(lg(p)+m) for p,_ in xs)/len(xs)<rate: a=m
        else: b=m
    return m*len(xs)/(len(xs)+k0)
def fitlog(xs,a0=1,c0=0,lam=0.05,it=300):
    a,c=a0,c0
    for _ in range(it):
        ga=gc=0
        for x,o in xs:
            e=sg(a*x+c)-o; ga+=e*x; gc+=e
        n=max(1,len(xs)); ga=ga/n+lam*(a-a0); gc=gc/n+lam*(c-c0); a-=0.5*ga; c-=0.5*gc
    return a,c
def refit(train,ap,lam):
    X=[];y=[]
    for r in train:
        if r['ap']!=ap: continue
        x={k:0.0 for k in F.FEATURES}; x.update({k:v for k,v in r['f'].items() if k in x}); X.append(x); y.append(r['o'])
    if len(y)<20: return None
    w=dict(F.PRIOR); names=['bias']+F.FEATURES; n=len(y)
    for _ in range(400):
        g=collections.defaultdict(float)
        for x,t in zip(X,y):
            e=F.probability(x,w)-t; g['bias']+=e
            for k in F.FEATURES:
                if x[k]: g[k]+=e*x[k]
        for k in names: w[k]-=0.5*(g[k]/n+lam*(w[k]-F.PRIOR[k]))
    return w
def evaluate(method,window=30):
    res=[]
    for D in days:
        lo=(date.fromisoformat(D)-timedelta(days=window)).isoformat()
        train=[r for r in rows if lo<=r['day']<D]; test=[r for r in rows if r['day']==D]
        if not train: continue
        cache={}
        for r in test:
            ap=r['ap']
            if method=='old': p=r['p']
            elif method=='shift': p=sg(lg(r['p'])+cache.setdefault(('s',ap),shift(train,ap)))
            elif method=='shift+lead':
                s=cache.setdefault(('s',ap),shift(train,ap))
                key=('c',ap,r['lead'])
                if key not in cache:
                    xs=[(lg(t['p'])+s,t['o']) for t in train if t['ap']==ap and t['lead']==r['lead']]
                    cache[key]=fitlog(xs) if len(xs)>=15 else (1,0)
                a,c=cache[key]; p=sg(a*(lg(r['p'])+s)+c)
            elif method.startswith('refit'):
                lam=float(method.split(':')[1])
                w=cache.setdefault(('w',ap),refit(train,ap,lam))
                if w is None: p=sg(lg(r['p'])+cache.setdefault(('s',ap),shift(train,ap)))
                else:
                    x={k:0.0 for k in F.FEATURES}; x.update({k:v for k,v in r['f'].items() if k in x})
                    p=F.lead_shrink(F.probability(x,w),r['hh'],w)
            res.append((r['lead'],p,r['o']))
    out={}
    for h in LEADS:
        xs=[(p,o) for l,p,o in res if l==h]
        if not xs: continue
        out[str(h)]=dict(n=len(xs), error=round(sum((p-o)**2 for p,o in xs)/len(xs),3),
                         right=round(sum((p>=.5)==o for p,o in xs)/len(xs),3),
                         sure=round(sum(p<.2 or p>.8 for p,o in xs)/len(xs),3))
    return out
def main():
    res={m:evaluate(m) for m in ['old','shift','shift+lead','refit:0.05','refit:0.02']}
    out={'checked':now.strftime('%Y-%m-%d %H:%M'),'flights':len(fl),'days':len(days),'in_use':'shift','methods':res}
    with open('data/calibration.json','w') as f: json.dump(out,f,indent=1)
    for m,r in res.items():
        print(f'{m:12}',' | '.join(f"{h}h err {x['error']:.3f} right {x['right']*100:.0f}%" for h,x in r.items()))
    print(f"{len(fl)} flights over {len(days)} days -> data/calibration.json")


if __name__ == '__main__':
    main()
