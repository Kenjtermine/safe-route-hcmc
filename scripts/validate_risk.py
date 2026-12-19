"""Static, street-level comparison of DEM, HAND and local relative depression.

Street labels are weak and undated: this does not validate event-time flood risk.
All spatial calculations are read-only; rel_m is computed in a query, never stored.
"""
from __future__ import annotations

import argparse
import csv
import json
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
RASTER_DEM = "/data/dem/Copernicus_DSM_COG_10_N10_00_E106_00_DEM.tif"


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
           "highway": _mode([s["highway"] for s in segments]),
           "n_components": count_components(segments)}
    for metric in METRICS:
        values = [s[metric] for s in segments if s[metric] is not None]
        out[f"{metric}_q25"] = quantile(values, .25) if values else None
        ordered = order_connected_segments([s for s in segments if s[metric] is not None])
        for width in (3, 5):
            means = [sum(float(chain[i+j][metric]) for j in range(width))/width
                     for chain in ordered for i in range(max(0, len(chain)-width+1))]
            out[f"{metric}_rolling{width}_min"] = min(means) if means else None
        # Approximate 1 km chunks follow connected OSM-node chains; a segment crossing a bin boundary stays whole.
        chunks=[]
        for chain in ordered:
            acc=[];dist=0.0
            for seg in chain:
                acc.append(float(seg[metric]));dist+=float(seg["length_m"])
                if dist>=1000:
                    chunks.append(quantile(acc,.25));acc=[];dist=0.0
            if acc:chunks.append(quantile(acc,.25))
        out[f"{metric}_chunk1km_min"] = min(chunks) if chunks and out["length_m"]>2000 else None
        for q, threshold in network_thresholds[metric].items():
            out[f"{metric}_below_q{q}"] = sum(v <= threshold for v in values) / len(values) if values and not math.isnan(threshold) else None
    return out


def count_components(segments):
    if not segments or any("source" not in s or "target" not in s for s in segments):return 1 if segments else 0
    adjacency=defaultdict(list)
    for i,s in enumerate(segments):adjacency[s["source"]].append(i);adjacency[s["target"]].append(i)
    unseen=set(range(len(segments)));count=0
    while unseen:
        count+=1;stack=[unseen.pop()]
        while stack:
            i=stack.pop()
            for node in (segments[i]["source"],segments[i]["target"]):
                for nxt in adjacency[node]:
                    if nxt in unseen:unseen.remove(nxt);stack.append(nxt)
    return count


def order_connected_segments(segments):
    """Greedily trace each connected component by OSM source/target nodes, never joining disconnected parts."""
    if not segments:return []
    if any("source" not in s or "target" not in s for s in segments):
        return [sorted(segments,key=lambda s:s.get("gid",0))]
    adjacency=defaultdict(list)
    for i,s in enumerate(segments):
        adjacency[s["source"]].append(i);adjacency[s["target"]].append(i)
    unused=set(range(len(segments)));chains=[]
    while unused:
        # Prefer a degree-one endpoint; cycles start at the smallest node id.
        endpoints=[n for n in adjacency if any(i in unused for i in adjacency[n])]
        node=min((n for n in endpoints if sum(i in unused for i in adjacency[n])==1),default=min(endpoints))
        chain=[]
        while True:
            options=[i for i in adjacency[node] if i in unused]
            if not options:break
            i=min(options,key=lambda j:segments[j].get("gid",j));unused.remove(i)
            seg=segments[i];chain.append(seg)
            node=seg["target"] if seg["source"]==node else seg["source"]
        if chain:chains.append(chain)
    return chains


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


def compute_raster_rel(conn, window_m, dem_path=RASTER_DEM):
    """Raster rel: DEM minus circular-neighbourhood median at 5 points per segment."""
    import numpy as np
    import rasterio
    from rasterio.windows import from_bounds
    from scipy.ndimage import median_filter

    with conn.cursor() as cur:
        cur.execute("""SELECT w.gid, ST_X(p.geom), ST_Y(p.geom)
                    FROM ways w CROSS JOIN unnest(ARRAY[0.,.25,.5,.75,1.]::float8[]) f(frac)
                    CROSS JOIN LATERAL (SELECT ST_LineInterpolatePoint(w.the_geom,f.frac) geom) p
                    ORDER BY w.gid, f.frac""")
        samples=cur.fetchall()
    if not samples: return {}
    xs=np.asarray([r[1] for r in samples]); ys=np.asarray([r[2] for r in samples])
    gids=np.asarray([r[0] for r in samples],dtype=np.int64)
    with rasterio.open(dem_path) as ds:
        if ds.crs is None or ds.crs.to_epsg()!=4326:
            raise ValueError("Raster rel currently requires DEM in EPSG:4326")
        lat=float(np.median(ys)); px=abs(ds.transform.a)*111320*math.cos(math.radians(lat)); py=abs(ds.transform.e)*111320
        pad_x=window_m/(111320*math.cos(math.radians(lat)));pad_y=window_m/111320
        bounds=(max(ds.bounds.left,float(xs.min())-pad_x),max(ds.bounds.bottom,float(ys.min())-pad_y),
                min(ds.bounds.right,float(xs.max())+pad_x),min(ds.bounds.top,float(ys.max())+pad_y))
        win=from_bounds(*bounds, transform=ds.transform).round_offsets().round_lengths()
        arr=ds.read(1,window=win,masked=True).astype("float32").filled(np.nan)
        if ds.nodata is not None: arr[arr==ds.nodata]=np.nan
        ry=max(1,int(math.ceil(window_m/py))); rx=max(1,int(math.ceil(window_m/px)))
        yy,xx=np.ogrid[-ry:ry+1,-rx:rx+1]
        footprint=((yy*py)**2+(xx*px)**2)<=window_m**2
        # The raster covers the study area; edge padding avoids inventing low values.
        filtered=median_filter(np.nan_to_num(arr,nan=float(np.nanmedian(arr))),footprint=footprint,mode="nearest")
        rows,cols=rasterio.transform.rowcol(ds.transform,xs,ys)
        rows=np.asarray(rows)-int(win.row_off);cols=np.asarray(cols)-int(win.col_off)
        inside=(rows>=0)&(rows<arr.shape[0])&(cols>=0)&(cols<arr.shape[1])
        vals=np.full(len(samples),np.nan,dtype=float); med=np.full(len(samples),np.nan,dtype=float)
        vals[inside]=arr[rows[inside],cols[inside]];med[inside]=filtered[rows[inside],cols[inside]]
        valid=np.isfinite(vals)&np.isfinite(med)&(vals>-100)
        # Same water exclusion as load_elevation.py: sample point DEM <= 0 is not a road elevation.
        valid &= vals>0
        rel=vals-med
    per=defaultdict(list)
    for gid,value,ok in zip(gids,rel,valid):
        if ok: per[int(gid)].append(float(value))
    return {gid:min(v) for gid,v in per.items() if v}


def load_network(conn, window_m, rel_source="segments", dem_path=RASTER_DEM):
    rel = compute_rel_m(conn, window_m) if rel_source=="segments" else compute_raster_rel(conn,window_m,dem_path)
    network_values={m:[] for m in METRICS}
    with conn.cursor() as cur:
        cur.execute("""SELECT w.gid, w.name, COALESCE(w.length_m,ST_Length(w.the_geom::geography)),
                             COALESCE(c.tag_value,'unknown'), s.dem_m, s.hand_m, ST_AsGeoJSON(w.the_geom), w.source, w.target
                      FROM ways w JOIN segment_station s ON s.segment_id=w.gid
                      LEFT JOIN configuration c ON c.tag_id=w.tag_id AND c.tag_key='highway'""")
        rows = cur.fetchall()
    roads = defaultdict(list)
    for gid, name, length, highway, dem, hand, geometry, source, target in rows:
        for metric,value in (("dem_m",dem),("hand_m",hand),("rel_m",rel.get(gid))):
            if value is not None:network_values[metric].append(float(value))
        norm = normalize_name(name)
        if not norm:
            continue
        roads[norm].append({"gid":gid,"name":name,"norm":norm,"length_m":float(length or 0),
                            "highway":str(highway),"dem_m":dem,"hand_m":hand,"rel_m":rel.get(gid),"geometry":geometry,"source":source,"target":target})
    return roads,network_values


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


def calc_metrics(segments_by_route, network_values):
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


def write_inspection_geojson(outdir, positives, controls, labelmap):
    features=[]
    for role, routes in (("positive",positives),("control",controls)):
        for name,segs in routes.items():
            for seg in segs:
                if not seg.get("geometry"): continue
                features.append({"type":"Feature","geometry":json.loads(seg["geometry"]),"properties":{
                    "role":role,"street":(labelmap.get(name,{}) or {}).get("name",name),
                    "segment_id":seg["gid"],"rel_m":seg.get("rel_m"),"dem_m":seg.get("dem_m"),"hand_m":seg.get("hand_m")}})
    os.makedirs(outdir,exist_ok=True)
    with open(os.path.join(outdir,"inspection_routes.geojson"),"w",encoding="utf-8") as f:
        json.dump({"type":"FeatureCollection","features":features},f,ensure_ascii=False)


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--labels',default='data/flood_points.csv');ap.add_argument('--mechanism',choices=['all','mưa','triều','chưa rõ'],default='all')
    ap.add_argument('--min-segments',type=int,default=3);ap.add_argument('--window-m',type=int,default=500)
    ap.add_argument('--rel-source',choices=['segments','raster'],default='segments')
    ap.add_argument('--dem',default=RASTER_DEM)
    ap.add_argument('--seed',type=int,default=42);ap.add_argument('--permutations',type=int,default=2000);ap.add_argument('--bootstrap',type=int,default=2000)
    ap.add_argument('--out',default='/workspace-scratch/risk_validation')
    args=ap.parse_args(argv);rng=random.Random(args.seed)
    try:
        labels=read_labels(args.labels,args.mechanism)
        clusters={x['cluster'] for x in labels}
        print(f"Nhãn cấp tuyến yếu, không có vị trí/ngày ngập; kết quả chỉ mang tính định hướng; {len(labels)} tuyến dương thuộc {len(clusters)} cụm.")
        with get_connection() as conn: roads,network_values=load_network(conn,args.window_m,args.rel_source,args.dem)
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
        for label in labels:
            segs=roads.get(label['norm'],[])
            ncomp=count_components(segs)
            if ncomp>1:
                print(f"WARNING: OSM name '{label['name']}' aggregates {ncomp} disconnected components; inspect route-level statistics.")
        positives,controls,labelmap=build_route_sets(roads,labels,args.min_segments,rng)
        if len(controls)<2: raise ValueError(f"Only {len(controls)} matched control streets; need >=2")
        pos_scores, thresholds=calc_metrics({**{f'p:{k}':v for k,v in positives.items()},**{f'n:{k}':v for k,v in controls.items()}},network_values)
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
            for name,r in group.items():route_rows.append({"role":role,"street":name,"cluster":r.get('cluster',''),"n_segments":r['n_segments'],"n_components":r['n_components'],"length_m":r['length_m'],"highway":r['highway'],**{k:v for k,v in r.items() if any(k.startswith(m+'_') for m in METRICS)}})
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
        write_inspection_geojson(args.out,positives,controls,labelmap)
        print("WARNING: controls are matched named streets without flood-list labels, not verified dry streets; use this as exploratory discrimination only.")
        print(f"Matched positives: {len(pos)}; matched controls: {len(neg)}; min segments/street: {args.min_segments}; rel source/window: {args.rel_source}/{args.window_m} m")
        print("AUC statistic: negative route-level 25th percentile of per-segment values (lower indicator = riskier).")
        print("Controls: " + ", ".join(f"{k} ({v['n_segments']} segments)" for k,v in neg.items()))
        print("Local rolling/chunk summaries trace connected OSM source/target chains; branches are followed by lowest gid first, and segment lengths are kept whole at the ~1 km boundaries.")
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
