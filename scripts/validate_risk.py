"""Static, street-level comparison of DEM, HAND and local relative depression.

Street labels are weak and undated: this does not validate event-time flood risk.
All spatial calculations are read-only; rel_m is computed in a query, never stored.
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import random
import re
import unicodedata
from collections import defaultdict

from app.core.db import get_connection

REQUIRED = {"name", "osm_name", "n_ways", "total_length_m", "label_level", "mechanism",
            "source_id", "source_url", "source_date", "event_date", "cluster", "rep_lon", "rep_lat"}
QS = (5, 10, 15, 20, 25, 30, 40)
METRICS = ("dem_m", "hand_m", "rel_m")


def normalize_name(value: str) -> str:
    value = " ".join((value or "").strip().lower().split())
    value = re.sub(r"^(đường|duong)\s+", "", value)
    value = "".join(c for c in unicodedata.normalize("NFD", value) if unicodedata.category(c) != "Mn")
    return value.replace("đ", "d")


def read_labels(path, mechanism="all"):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = REQUIRED - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"Missing required columns: {', '.join(sorted(missing))}")
        labels = []
        for line, row in enumerate(reader, 2):
            if row["label_level"].strip().lower() != "street":
                raise ValueError(f"row {line}: expected label_level=street")
            mech = row["mechanism"].strip().lower()
            if mechanism != "all" and mech != mechanism:
                continue
            row["norm"] = normalize_name(row["name"])
            row["cluster"] = row["cluster"].strip()
            row["group"] = row.get("group", "").strip()
            labels.append(row)
    if not labels:
        raise ValueError("No positive street labels after mechanism filter")
    return labels


def auc(pos, neg):
    """AUC for high-is-riskier scores; ties contribute 0.5."""
    if not pos or not neg:
        return float("nan")
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0 for p in pos for n in neg)
    return wins / (len(pos) * len(neg))


def quantile(values, q):
    vals = sorted(values)
    if not vals:
        return float("nan")
    at = (len(vals) - 1) * q
    lo, hi = int(at), min(int(at) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (at - lo)


def summarize_route(segments, network_thresholds):
    out = {"name": segments[0]["norm"], "n_segments": len(segments),
           "length_m": sum(s["length_m"] for s in segments),
           "highway": _mode([s["highway"] for s in segments])}
    for metric in METRICS:
        values = [s[metric] for s in segments if s[metric] is not None]
        out[f"{metric}_q25"] = quantile(values, .25) if values else None
        for q, threshold in network_thresholds[metric].items():
            out[f"{metric}_below_q{q}"] = sum(v <= threshold for v in values) / len(values) if values and not math.isnan(threshold) else None
    return out


def _mode(values):
    counts = defaultdict(int)
    for x in values:
        counts[x] += 1
    return max(counts, key=counts.get) if counts else ""


def compute_rel_m(conn, window_m):
    """Per-way DEM minus median DEM of all way centroids within W metres, self included."""
    with conn.cursor() as cur:
        cur.execute("""CREATE TEMP TABLE _validate_elev AS
                      SELECT s.segment_id,s.dem_m,ST_Centroid(w.the_geom)::geography AS g
                      FROM segment_station s JOIN ways w ON w.gid=s.segment_id WHERE s.dem_m IS NOT NULL""")
        cur.execute("CREATE INDEX _validate_elev_gix ON _validate_elev USING gist(g)")
        cur.execute("ANALYZE _validate_elev")
        cur.execute("""SELECT a.segment_id, a.dem_m - med.local_median
                      FROM _validate_elev a CROSS JOIN LATERAL (
                        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY b.dem_m) AS local_median
                        FROM _validate_elev b WHERE ST_DWithin(a.g,b.g,%s)
                      ) med WHERE med.local_median IS NOT NULL""", (window_m,))
        return dict(cur.fetchall())


def load_network(conn, window_m):
    rel = compute_rel_m(conn, window_m)
    with conn.cursor() as cur:
        cur.execute("""SELECT w.gid, w.name, COALESCE(w.length_m,ST_Length(w.the_geom::geography)),
                             COALESCE(c.tag_value,'unknown'), s.dem_m, s.hand_m
                      FROM ways w JOIN segment_station s ON s.segment_id=w.gid
                      LEFT JOIN configuration c ON c.tag_id=w.tag_id AND c.tag_key='highway'
                      WHERE w.name IS NOT NULL""")
        rows = cur.fetchall()
    roads = defaultdict(list)
    for gid, name, length, highway, dem, hand in rows:
        norm = normalize_name(name)
        if not norm:
            continue
        roads[norm].append({"gid":gid,"name":name,"norm":norm,"length_m":float(length or 0),
                            "highway":str(highway),"dem_m":dem,"hand_m":hand,"rel_m":rel.get(gid)})
    return roads


def choose_controls(roads, labels, min_segments, rng):
    positive_names = {x["norm"] for x in labels}
    positives = []
    for label in labels:
        segments = roads.get(label["norm"], [])
        if len(segments) < min_segments:
            print(f"WARNING: {label['name']} matched only {len(segments)} OSM segments (<{min_segments})")
            continue
        route = summarize_route(segments, {})
        route.update({"label_name":label["name"],"cluster":label["cluster"],"group":label.get("group", ""),"mechanism":label["mechanism"],"positive":True})
        positives.append(route)
    controls=[]
    all_routes={name:summarize_route(segs,{}) for name,segs in roads.items() if len(segs)>=min_segments and name not in positive_names}
    for p in positives:
        candidates=[r for r in all_routes.values() if r["highway"]==p["highway"] and p["length_m"]*.5<=r["length_m"]<=p["length_m"]*2]
        if candidates:
            control=rng.choice(candidates).copy();control.update({"label_name":p["label_name"],"cluster":p["cluster"],"group":"","mechanism":"control","positive":False})
            controls.append(control)
    return positives, controls


def calc_metrics(segments_by_route, all_roads):
    network_values={m:[s[m] for segs in all_roads.values() for s in segs if s[m] is not None] for m in METRICS}
    thresholds={m:{q:quantile(network_values[m],q/100) for q in QS} for m in METRICS}
    return {name:summarize_route(segs,thresholds) for name,segs in segments_by_route.items()}, thresholds


def build_route_sets(roads, labels, min_segments, rng):
    pos_segs={}; label_by_norm={}
    for label in labels:
        label_by_norm[label['norm']]=label
        if label['norm'] in roads and len(roads[label['norm']])>=min_segments:
            pos_segs[label['norm']]=roads[label['norm']]
    if not pos_segs:
        raise ValueError(f"No labeled street matched >= {min_segments} OSM segments")
    pos_names=set(pos_segs)
    pos_routes={};
    for name,segs in pos_segs.items():
        label=label_by_norm[name]; pos_routes[name]=segs
    # Match each positive to a distinct control where possible, same majority highway and length ratio.
    candidates={}
    for name,segs in pos_routes.items():
        p_len=sum(s['length_m'] for s in segs); p_hw=_mode([s['highway'] for s in segs])
        strict=[(n,rs) for n,rs in roads.items() if n not in pos_names and len(rs)>=min_segments and _mode([s['highway'] for s in rs])==p_hw and .5*p_len<=sum(s['length_m'] for s in rs)<=2*p_len]
        pool=strict or [(n,rs) for n,rs in roads.items() if n not in pos_names and len(rs)>=min_segments and .5*p_len<=sum(s['length_m'] for s in rs)<=2*p_len]
        candidates[name]=pool
    used=set(); neg_segs={}
    for name,pool in candidates.items():
        available=[x for x in pool if x[0] not in used]
        if not available: available=[x for x in pool if x[0] not in pos_names]
        if available:
            n,rs=rng.choice(available);neg_segs[n]=rs;used.add(n)
    return pos_routes,neg_segs,label_by_norm


def route_scores(routes, thresholds):
    out={}
    for name,segs in routes.items():
        r=summarize_route(segs,thresholds);out[name]=r
    return out


def evaluate(pos,neg,metric,q=None):
    if q is None:
        ps=[-r[f'{metric}_q25'] for r in pos.values() if r.get(f'{metric}_q25') is not None]
        ns=[-r[f'{metric}_q25'] for r in neg.values() if r.get(f'{metric}_q25') is not None]
        return auc(ps,ns)
    key=f'{metric}_below_q{q}'
    if not any(r.get(key) is not None for r in list(pos.values())+list(neg.values())):
        return [], []
    return [r[key]>=.30 for r in pos.values() if r.get(key) is not None], [r[key]>=.30 for r in neg.values() if r.get(key) is not None]


def permutation_p(pos,neg,metric,reps,rng):
    observed=evaluate(pos,neg,metric); values=list(pos.values())+list(neg.values()); n=len(pos); ge=0
    if math.isnan(observed):
        return float('nan')
    for _ in range(reps):
        rng.shuffle(values); a={str(i):v for i,v in enumerate(values[:n])};b={str(i):v for i,v in enumerate(values[n:])}
        if evaluate(a,b,metric)>=observed: ge+=1
    return (ge+1)/(reps+1)


def cluster_bootstrap(pos,neg,metric,reps,rng):
    clusters=defaultdict(list)
    for name,r in pos.items(): clusters[r['cluster']].append(r)
    names=list(clusters)
    if len(names)<2 or not any(r.get(f'{metric}_q25') is not None for r in pos.values()) or not any(r.get(f'{metric}_q25') is not None for r in neg.values()):return (float('nan'),float('nan'))
    estimates=[]
    for _ in range(reps):
        sampled=[rng.choice(names) for _ in names]
        p=[r for c in sampled for r in clusters[c]]
        n=[rng.choice(list(neg.values())) for _ in range(max(1,len(p)))]
        estimates.append(auc([-r[f'{metric}_q25'] for r in p],[-r[f'{metric}_q25'] for r in n]))
    estimates.sort();return estimates[int(.025*(reps-1))],estimates[int(.975*(reps-1))]


def sweep(pos,neg,metric):
    rows=[]
    for q in QS:
        pt,nt=evaluate(pos,neg,metric,q)
        if not pt or not nt:
            rows.append({"q":q,"tpr":float('nan'),"fpr":float('nan'),"lift":float('nan'),"tss":float('nan')});continue
        tpr=sum(pt)/len(pt);fpr=sum(nt)/len(nt)
        rows.append({"q":q,"tpr":tpr,"fpr":fpr,"lift":tpr/fpr if fpr else (tpr/(q/100) if q else 0),"tss":tpr-fpr})
    return rows


def write_outputs(outdir, auc_rows, sweep_rows, route_rows, loco_rows):
    os.makedirs(outdir,exist_ok=True)
    for name,rows in (("auc.csv",auc_rows),("threshold_sweep.csv",sweep_rows),("route_stats.csv",route_rows),("leave_cluster_out.csv",loco_rows)):
        if not rows: continue
        with open(os.path.join(outdir,name),'w',newline='',encoding='utf-8') as f:
            w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--labels',default='data/flood_points.csv');ap.add_argument('--mechanism',choices=['all','mưa','triều','chưa rõ'],default='all')
    ap.add_argument('--min-segments',type=int,default=3);ap.add_argument('--window-m',type=int,default=500)
    ap.add_argument('--seed',type=int,default=42);ap.add_argument('--permutations',type=int,default=2000);ap.add_argument('--bootstrap',type=int,default=2000)
    ap.add_argument('--out',default='/workspace-scratch/risk_validation')
    args=ap.parse_args(argv);rng=random.Random(args.seed)
    try:
        labels=read_labels(args.labels,args.mechanism)
        clusters={x['cluster'] for x in labels}
        print(f"Nhãn cấp tuyến yếu, không có vị trí/ngày ngập; kết quả chỉ mang tính định hướng; {len(labels)} tuyến dương thuộc {len(clusters)} cụm.")
        with get_connection() as conn: roads=load_network(conn,args.window_m)
        for label in labels:
            observed=roads.get(label['norm'],[])
            if not observed:
                print(f"WARNING: OSM name not matched: {label['name']} (expected {label['osm_name']})")
                continue
            actual_length=sum(s['length_m'] for s in observed)
            if int(label['n_ways'])!=len(observed) or abs(float(label['total_length_m'])-actual_length)>max(20,.02*actual_length):
                print(f"WARNING: OSM count/length differs for {label['name']}: CSV {label['n_ways']} ways/{label['total_length_m']} m; DB {len(observed)} ways/{actual_length:.1f} m")
            xs=[];ys=[]
            # Representative coordinates are intentionally not used for validation.
            # Dispersion is assessed from OSM segment centroids only.
        for suspicious in ('tinh lo 43','thao dien'):
            if suspicious in roads:
                print(f"WARNING: OSM name '{suspicious}' may aggregate disconnected street pieces; inspect geometry/components before interpreting route-level statistics.")
        positives,controls,labelmap=build_route_sets(roads,labels,args.min_segments,rng)
        if len(controls)<2: raise ValueError(f"Only {len(controls)} matched control streets; need >=2")
        pos_scores, thresholds=calc_metrics({**{f'p:{k}':v for k,v in positives.items()},**{f'n:{k}':v for k,v in controls.items()}},roads)
        pos={k[2:]:v for k,v in pos_scores.items() if k.startswith('p:')};neg={k[2:]:v for k,v in pos_scores.items() if k.startswith('n:')}
        for name,r in pos.items():
            label=labelmap.get(name)
            if label is None:
                raise ValueError(f"Internal label lookup failed for normalized street {name!r}")
            r.update({'cluster':label['cluster'],'group':label.get('group',''),'mechanism':label['mechanism']})
        for name,r in neg.items():r.update({'cluster':'control','group':'','mechanism':'control'})
        auc_rows=[];sweep_rows=[];route_rows=[]
        for metric in METRICS:
            ci=cluster_bootstrap(pos,neg,metric,args.bootstrap,rng);pval=permutation_p(pos,neg,metric,args.permutations,rng)
            auc_rows.append({"metric":metric,"auc":round(evaluate(pos,neg,metric),4),"ci95_low":round(ci[0],4),"ci95_high":round(ci[1],4),"permutation_p":round(pval,4),"n_positive":len(pos),"n_control":len(neg),"clusters":len(clusters),"window_m":args.window_m})
            for row in sweep(pos,neg,metric):sweep_rows.append({"metric":metric,**row,"window_m":args.window_m})
        for role,group in (("positive",pos),("control",neg)):
            for name,r in group.items():route_rows.append({"role":role,"street":name,"cluster":r.get('cluster',''),"n_segments":r['n_segments'],"length_m":r['length_m'],"highway":r['highway'],**{k:v for k,v in r.items() if any(k.startswith(m+'_') for m in METRICS)}})
        loco=[]
        for cluster in sorted(clusters):
            train={k:v for k,v in pos.items() if v.get('cluster')!=cluster};test={k:v for k,v in pos.items() if v.get('cluster')==cluster}
            for metric in METRICS:
                train_sweep=sweep(train,neg,metric) if train and neg else []
                valid_sweep=[r for r in train_sweep if not math.isnan(r['tss'])]
                if valid_sweep and test:
                    best=max(valid_sweep,key=lambda r:r['tss']);key=f'{metric}_below_q{best["q"]}'
                    test_valid=[r for r in test.values() if r.get(key) is not None]; neg_valid=[r for r in neg.values() if r.get(key) is not None]
                    if not test_valid or not neg_valid:continue
                    tpr=sum(r[key]>=.30 for r in test_valid)/len(test_valid);fpr=sum(r[key]>=.30 for r in neg_valid)/len(neg_valid)
                    loco.append({"held_cluster":cluster,"metric":metric,"q_selected":best['q'],"heldout_tpr":tpr,"control_fpr":fpr,"heldout_tss":tpr-fpr})
        write_outputs(args.out,auc_rows,sweep_rows,route_rows,loco)
        print("WARNING: controls are matched named streets without flood-list labels, not verified dry streets; use this as exploratory discrimination only.")
        print(f"Matched positives: {len(pos)}; matched controls: {len(neg)}; min segments/street: {args.min_segments}; rel window: {args.window_m} m")
        print("metric   AUC      95% cluster CI      permutation p")
        for r in auc_rows:print(f"{r['metric']:<8} {r['auc']:.3f}    [{r['ci95_low']:.3f}, {r['ci95_high']:.3f}]       {r['permutation_p']:.4f}")
        for mech in ('mưa','triều'):
            subset={k:v for k,v in pos.items() if v.get('mechanism')==mech}
            if subset:print(f"{mech}: {len(subset)} positive streets; AUC " + ", ".join(f"{m}={evaluate(subset,neg,m):.3f}" for m in METRICS))
        print(f"CSV outputs: {args.out}")
        if args.mechanism=='all':
            for mech in ('mưa','triều'):
                print(f"Mechanism subset available: run again with --mechanism {mech}")
    except Exception as exc:ap.error(f"{type(exc).__name__}: {exc!r}")

if __name__=='__main__':main()
