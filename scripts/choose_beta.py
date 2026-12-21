"""Calibrate a risk weight on directed CSV, demo, or application DB data."""
from __future__ import annotations
import argparse, csv, math, os, random
from datetime import datetime
import networkx as nx

def _edge(length_m, risk, time_min):
    if not all(math.isfinite(x) for x in (length_m, risk, time_min)) or length_m <= 0 or time_min <= 0 or not 0 <= risk <= 1:
        raise ValueError("length/time must be positive and risk must be in [0,1]")
    return {"t": time_min, "L": length_m / 1000, "r": risk}

def load_edges_csv(path):
    g = nx.MultiDiGraph()
    with open(path, newline="", encoding="utf-8-sig") as f:
        rd = csv.DictReader(f); cols = set(rd.fieldnames or [])
        if not {"u","v","length_m","flood_prob"} <= cols or not ({"speed_kmh","travel_time_min"} & cols):
            raise ValueError("CSV requires u,v,length_m,flood_prob and speed_kmh or travel_time_min")
        for line,row in enumerate(rd,2):
            try:
                length=float(row["length_m"])
                time=float(row["travel_time_min"]) if row.get("travel_time_min") else length/1000/float(row["speed_kmh"])*60
                g.add_edge(row["u"],row["v"],**_edge(length,float(row["flood_prob"]),time))
            except (ValueError,TypeError,ZeroDivisionError) as e: raise ValueError(f"Invalid CSV row {line}: {e}") from e
    return g

def load_db_graph(at=None):
    """Load a directed graph from the application database, optionally at a specific snapshot time."""
    try:  # backend container puts /code on PYTHONPATH
        from app.core.db import get_connection
        from app.routing.service import R_UNKNOWN,T_FWD,T_REV,latest_time
    except ModuleNotFoundError:  # repository-root invocation
        from backend.app.core.db import get_connection
        from backend.app.routing.service import R_UNKNOWN,T_FWD,T_REV,latest_time
    g=nx.MultiDiGraph()
    with get_connection() as conn, conn.cursor() as cur:
        timestamp=at or latest_time(cur)
        if timestamp is None: raise ValueError("No road risk snapshot in road_segment_risk")
        cur.execute(f"SELECT w.gid,w.source,w.target,w.length_m,({T_FWD})/60.0,({T_REV})/60.0,COALESCE(r.risk,{R_UNKNOWN}) FROM ways w LEFT JOIN road_segment_risk r ON r.segment_id=w.gid AND r.thoi_diem=%s WHERE w.source IS NOT NULL AND w.target IS NOT NULL",(timestamp,))
        for gid,u,v,length,forward,reverse,risk in cur.fetchall():
            if forward is not None and forward > 0:
                g.add_edge(str(u),str(v),key=gid,**_edge(float(length),float(risk),float(forward)))
            if reverse is not None and reverse>0: g.add_edge(str(v),str(u),key=gid,**_edge(float(length),float(risk),float(reverse)))
    return g,timestamp

def make_demo_graph(n=30,seed=1):
    '''Make a demo grid graph with a risky arterial in the middle.'''
    
    rng,g,mid=random.Random(seed),nx.MultiDiGraph(),n//2
    for i in range(n):
        for j in range(n):
            for di,dj in ((1,0),(0,1)):
                a,b=(i,j),(i+di,j+dj)
                if b[0]>=n or b[1]>=n: continue
                arterial=(i==mid and di==0) or (j==mid and dj==0)
                speed=45 if arterial else rng.choice([34,38,42]); dist=math.hypot(i-mid,j-mid)
                risk=max(0,min(1,1-dist/7+rng.uniform(-.08,.08))) if dist<6 else 0
                if not arterial: risk*=.8
                data=_edge(150,risk,.15/speed*60)
                g.add_edge(str(a),str(b),**data); g.add_edge(str(b),str(a),**data)
    return g

def route(g,s,t,beta,threshold):
    path=nx.shortest_path(g,s,t,weight=lambda u,v,es:min(d['t']*(1+beta*d['r']) for d in es.values()))
    tm=risky=0.0
    for u,v in zip(path,path[1:]):
        d=min(g[u][v].values(),key=lambda x:x['t']*(1+beta*x['r'])); tm+=d['t']
        if d['r']>threshold: risky+=d['L']
    return tm,risky

def sample_pairs(g,count,min_minutes,threshold,rng):
    core=max(nx.strongly_connected_components(g),key=len); nodes=sorted(core)
    if len(nodes)<2: raise ValueError("Graph needs a strongly connected component with at least two nodes")
    pairs=[]; attempts=0; seen=set()
    while len(pairs)<count and attempts<max(1000,count*500):
        attempts+=1; s,t=rng.sample(nodes,2)
        if (s,t) in seen: continue
        seen.add((s,t))
        try: tm,risk=route(g,s,t,0,threshold)
        except nx.NetworkXNoPath: continue
        if tm>=min_minutes and risk>0: pairs.append({"s":s,"t":t,"tf":tm,"df":risk})
    if len(pairs)<max(2,count): raise ValueError(f"Found only {len(pairs)} affected OD pairs; lower --min-minutes or use different data")
    return pairs

def evaluate(g,pairs,beta,threshold):
    tf=ts=df=ds=0.; passed=0
    for p in pairs:
        tm,risk=route(g,p['s'],p['t'],beta,threshold)
        tf+=p['tf'];ts+=tm;df+=p['df'];ds+=risk
        passed+= (1-risk/p['df']>=.8 and tm/p['tf']-1<=.15)
    return {"beta":beta,"rho_agg":1-ds/df,"tau_agg":ts/tf-1,"pair_pass":passed/len(pairs),
            "n_pairs":len(pairs),"fastest_time_min":tf,"safest_time_min":ts,
            "fastest_risky_km":df,"safest_risky_km":ds}

def feasible_runs(rows):
    runs=[]; current=[]
    for row in rows:
        if row["feasible"] and row["beta"] > 0:
            current.append(row["beta"])
        elif current:
            runs.append((current[0],current[-1])); current=[]
    if current: runs.append((current[0],current[-1]))
    return runs

def main():
    """Use --db for use db snapshot, --edges for CSV, or --demo for a demo graph. Outputs a CSV and a plot of the tradeoff."""
    ap=argparse.ArgumentParser(description=__doc__)
    src=ap.add_mutually_exclusive_group(required=True);src.add_argument('--demo',action='store_true');src.add_argument('--edges');src.add_argument('--db',action='store_true',help='read ways and latest road_segment_risk snapshot')
    ap.add_argument('--at',help='DB snapshot timestamp (ISO format, e.g. 2022-10-24T22:10:00)')
    ap.add_argument('--pairs',type=int,default=100);ap.add_argument('--min-minutes',type=float,default=6);ap.add_argument('--thr',type=float,default=.7)
    ap.add_argument('--val-frac',type=float,default=.3);ap.add_argument('--seed',type=int,default=42);ap.add_argument('--beta-min',type=float,default=.01);ap.add_argument('--beta-max',type=float,default=100);ap.add_argument('--beta-steps',type=int,default=100);ap.add_argument('--out',default='beta_out')
    a=ap.parse_args()
    if a.pairs<2 or not 0<a.val_frac<1 or a.beta_min<=0 or a.beta_max<=a.beta_min or a.beta_steps<2: ap.error('invalid sample, split, or beta range')
    try:
        if a.at and not a.db: ap.error('--at is only valid with --db')
        snapshot=datetime.fromisoformat(a.at) if a.at else None
        loaded=load_db_graph(snapshot) if a.db else (load_edges_csv(a.edges) if a.edges else make_demo_graph())
        g,asof=loaded if a.db else (loaded,None)
        rng=random.Random(a.seed); pairs=sample_pairs(g,a.pairs,a.min_minutes,a.thr,rng);rng.shuffle(pairs)
        nv=max(1,min(len(pairs)-1,round(len(pairs)*a.val_frac))); val,cal=pairs[:nv],pairs[nv:]
        betas=[0.]+[a.beta_min*(a.beta_max/a.beta_min)**(i/(a.beta_steps-1)) for i in range(a.beta_steps)]
        rows=[evaluate(g,cal,b,a.thr) for b in betas]
        for r in rows:r['feasible']=r['rho_agg']>=.8 and r['tau_agg']<=.15
        runs=feasible_runs(rows)
        chosen=max(runs,key=lambda pair:pair[1]/pair[0]) if runs else None
        star=math.sqrt(chosen[0]*chosen[1]) if chosen else (0. if rows[0]['feasible'] else None)
        print(f"Pairs: {len(cal)} calibration / {len(val)} validation; snapshot={asof or 'CSV/demo'}")
        if star is not None:
            print(f"Feasible beta interval: [{chosen[0]:.6g}, {chosen[1]:.6g}]; beta*={star:.6g} (geometric mean)")
            result=evaluate(g,val,star,a.thr);print(f"Validation: rho={result['rho_agg']:.1%}, tau={result['tau_agg']:.1%}, pair pass={result['pair_pass']:.1%}; fastest risky={result['fastest_risky_km']:.3f} km, safest risky={result['safest_risky_km']:.3f} km")
        else: print('No feasible beta found on calibration sweep; validation skipped.')
        os.makedirs(a.out,exist_ok=True)
        with open(os.path.join(a.out,'beta_sweep.csv'),'w',newline='',encoding='utf-8') as f:
            w=csv.DictWriter(f,fieldnames=['beta','rho_agg','tau_agg','pair_pass','n_pairs','fastest_time_min','safest_time_min','fastest_risky_km','safest_risky_km','feasible']);w.writeheader();w.writerows(rows)
        with open(os.path.join(a.out,'beta_pairs.csv'),'w',newline='',encoding='utf-8') as f:
            w=csv.DictWriter(f,fieldnames=['pair_id','split','source','destination','fastest_time_min','fastest_risky_km']);w.writeheader()
            for split,subset in (("calibration",cal),("validation",val)):
                for i,pair in enumerate(subset,1): w.writerow({'pair_id':f'{split}_{i:03d}','split':split,'source':pair['s'],'destination':pair['t'],'fastest_time_min':pair['tf'],'fastest_risky_km':pair['df']})
        if star is not None:
            with open(os.path.join(a.out,'beta_validation.csv'),'w',newline='',encoding='utf-8') as f:
                w=csv.DictWriter(f,fieldnames=list(result));w.writeheader();w.writerow({'beta':star,**result})
        import matplotlib;matplotlib.use('Agg');import matplotlib.pyplot as plt
        fig,ax=plt.subplots();ax.plot([r['beta'] for r in rows],[r['rho_agg']*100 for r in rows],label='ρ: risky distance reduction (%)');ax.plot([r['beta'] for r in rows],[r['tau_agg']*100 for r in rows],label='τ: time increase (%)')
        ax.axhline(80,color='gray',ls='--');ax.axhline(15,color='red',ls='--');ax.set_xscale('symlog',linthresh=a.beta_min);ax.set_xlabel('β');ax.set_ylabel('Percent');ax.grid(True,alpha=.25)
        for i,(lo,hi) in enumerate(runs): ax.axvspan(lo,hi,color='green',alpha=.12,label='feasible range' if i==0 else None)
        if star is not None: ax.axvline(star,color='green',label=f'β*={star:.4g}')
        ax.legend();fig.tight_layout();fig.savefig(os.path.join(a.out,'beta_tradeoff.png'),dpi=160);plt.close(fig)
        print(f"Wrote outputs to {a.out}")
    except (ValueError,ImportError,RuntimeError) as e: ap.error(str(e))

if __name__=='__main__': main()

