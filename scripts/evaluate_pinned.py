"""Pinned-snapshot diagnostics and beta/risk-floor routing experiment.

All risk snapshots are written only to the database specified by --dsn.
"""
from __future__ import annotations

import argparse
import copy
import csv
import math
import os
import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import networkx as nx
import psycopg

from app.risk.compute import ComputeConfig, run as compute_risk
from app.risk.logic import depression_class, load_risk_config
from app.routing.service import (
    T_FWD,
    T_REV,
    route_for_beta_with_connection,
    route_for_nodes_with_connection,
    snap_route_nodes_with_connection,
)


BETAS_DEFAULT = [0.0, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0]
RISKY_THRESHOLD = 0.7
K3 = datetime(2022, 10, 24, 22, 10)
HOLDOUTS = [datetime(2022, 8, 15, 22, 10), datetime(2022, 10, 1, 22, 10)]


@dataclass(frozen=True)
class OD:
    od_id: str
    o_lon: float
    o_lat: float
    d_lon: float
    d_lat: float


@dataclass(frozen=True)
class Segment:
    segment_id: int
    length_m: float
    time_s: float


def _rain_sum(conn, station: str, when: datetime) -> float:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT COALESCE(sum(mua_10phut_mm), 0)
               FROM rain_10min
               WHERE tram = %s AND ts > %s - interval '60 minutes' AND ts <= %s
                 AND mua_10phut_mm IS NOT NULL""",
            (station, when, when),
        )
        return float(cur.fetchone()[0])


def _alert_at(conn, when: datetime) -> tuple[int, date | None]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT muc_bao_dong, ngay
               FROM tide_daily
               WHERE tram = 'Phu An' AND ngay <= %s::date
                 AND ngay > %s::date - interval '14 days'
                 AND COALESCE(nghi_van, false) = false
               ORDER BY ngay DESC LIMIT 1""",
            (when, when),
        )
        row = cur.fetchone()
    return (int(row[0] or 0), row[1]) if row else (0, None)


def _select_k1(conn) -> datetime:
    with conn.cursor() as cur:
        cur.execute(
            """WITH hourly AS (
                 SELECT tram, ts, sum(mua_10phut_mm) OVER (
                   PARTITION BY tram ORDER BY ts
                   RANGE BETWEEN interval '50 minutes' PRECEDING AND CURRENT ROW) AS mm60
                 FROM rain_10min
                 WHERE ts >= '2022-01-01' AND ts < '2023-01-01'
                   AND tram IN ('Thu Duc', 'Cat Lai')
                   AND mua_10phut_mm IS NOT NULL
               ), nights AS (
                 SELECT ts::date AS d,
                        max(mm60) FILTER (WHERE tram = 'Thu Duc') AS td,
                        max(mm60) FILTER (WHERE tram = 'Cat Lai') AS cl,
                        count(DISTINCT tram) AS station_count
                 FROM hourly WHERE ts::time = '22:10:00' GROUP BY ts::date
               )
               SELECT d FROM nights
               WHERE station_count = 2 AND td < 1 AND cl < 1
               ORDER BY d DESC LIMIT 1"""
        )
        row = cur.fetchone()
    if not row:
        raise RuntimeError("No 2022 22:10 dry snapshot found at both Thu Duc and Cat Lai")
    return datetime.combine(row[0], time(22, 10))


def _select_k2(conn) -> datetime:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT ts
               FROM (
                 SELECT ts,
                        sum(mua_10phut_mm) OVER (
                          PARTITION BY tram ORDER BY ts
                          RANGE BETWEEN interval '50 minutes' PRECEDING AND CURRENT ROW) AS mm60
                 FROM rain_10min
                 WHERE tram = 'Thu Duc' AND ts >= '2022-04-29'
                   AND ts < '2022-04-30' AND mua_10phut_mm IS NOT NULL
               ) q
               ORDER BY mm60 DESC, ts LIMIT 1"""
        )
        row = cur.fetchone()
    if not row:
        raise RuntimeError("No Thu Duc rain observations found on 2022-04-29")
    return row[0]


def _snapshot_count(conn, when: datetime) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM road_segment_risk WHERE thoi_diem = %s", (when,))
        return int(cur.fetchone()[0])


def _segment_count(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM segment_station")
        return int(cur.fetchone()[0])


def _risk_map(conn, when: datetime) -> dict[int, float]:
    with conn.cursor() as cur:
        cur.execute("SELECT segment_id, risk FROM road_segment_risk WHERE thoi_diem = %s", (when,))
        return {int(sid): float(risk) for sid, risk in cur.fetchall()}


def _ensure_snapshot(conn, when: datetime, cfg: ComputeConfig, force: bool = False) -> int:
    count = _snapshot_count(conn, when)
    expected = _segment_count(conn)
    if force or count < expected:
        compute_risk(conn, when, cfg)
        count = _snapshot_count(conn, when)
    if count != expected:
        raise RuntimeError(f"Risk snapshot {when} has {count}/{expected} rows after compute")
    return count


def _diagnostic(conn, label: str, when: datetime, cfg: ComputeConfig,
                route_probe: OD, force: bool = False) -> dict:
    before = _snapshot_count(conn, when)
    count = _ensure_snapshot(conn, when, cfg, force)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT count(*) FILTER (WHERE risk > 0.7),
                      count(*) FILTER (WHERE risk > 0.3), avg(risk)
               FROM road_segment_risk WHERE thoi_diem = %s""",
            (when,),
        )
        high, medium, avg_risk = cur.fetchone()
    alert, alert_date = _alert_at(conn, when)
    _, router_as_of = route_for_beta_with_connection(
        conn, (route_probe.o_lon, route_probe.o_lat),
        (route_probe.d_lon, route_probe.d_lat), 0.0, when, 0.0)
    row = {
        "snapshot": label,
        "when": when.isoformat(sep=" "),
        "rain_60_thu_duc_mm": _rain_sum(conn, "Thu Duc", when),
        "rain_60_cat_lai_mm": _rain_sum(conn, "Cat Lai", when),
        "alert": alert,
        "alert_date": alert_date,
        "risk_rows_before": before,
        "risk_rows_after": count,
        "risk_gt_0_7": int(high),
        "risk_gt_0_3": int(medium),
        "risk_mean": float(avg_risk),
        "router_as_of": router_as_of.isoformat(sep=" "),
    }
    print(
        f"{label}: t={row['when']}; rain Thu Duc={row['rain_60_thu_duc_mm']:.1f} mm; "
        f"Cat Lai={row['rain_60_cat_lai_mm']:.1f} mm; alert={alert} ({alert_date}); "
        f"risk rows={before}->{count}; >0.7={high}; >0.3={medium}; "
        f"router as_of={row['router_as_of']}"
    )
    return row


def _compute_config(tide_enabled: bool) -> ComputeConfig:
    rules = copy.deepcopy(load_risk_config())
    if not tide_enabled:
        rules["tide_adjustment"]["bump_enabled"] = False
        rules["tide_adjustment"]["floor_enabled"] = False
    return ComputeConfig(risk_rules=rules)


def _node_coordinates(conn, node_ids: set[int]) -> dict[int, tuple[float, float]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, ST_X(the_geom), ST_Y(the_geom) FROM ways_vertices_pgr WHERE id = ANY(%s)",
            (list(node_ids),),
        )
        rows = cur.fetchall()
    coords = {int(i): (float(lon), float(lat)) for i, lon, lat in rows}
    missing = node_ids - coords.keys()
    if missing:
        raise RuntimeError(f"Could not resolve coordinates for graph nodes: {sorted(missing)[:5]}")
    return coords


def _conditioned_pairs(conn, path: str) -> list[OD]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    ids = {int(row[k]) for row in rows for k in ("source", "destination")}
    coords = _node_coordinates(conn, ids)
    return [OD(row["pair_id"], *coords[int(row["source"])], *coords[int(row["destination"])])
            for row in rows]


def _haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lon1, lat1 = map(math.radians, a)
    lon2, lat2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6_371_000 * 2 * math.asin(math.sqrt(h))


def _random_pairs(conn, count: int, seed: int, min_distance_m: float) -> list[OD]:
    g = nx.DiGraph()
    with conn.cursor() as cur:
        cur.execute(f"SELECT w.source, w.target, ({T_FWD}), ({T_REV}) FROM ways w")
        for source, target, fwd, rev in cur.fetchall():
            if fwd is not None and float(fwd) > 0:
                g.add_edge(int(source), int(target))
            if rev is not None and float(rev) > 0:
                g.add_edge(int(target), int(source))
    if not g:
        raise RuntimeError("Road graph is empty")
    core = max(nx.strongly_connected_components(g), key=len)
    coords = _node_coordinates(conn, set(core))
    nodes = sorted(core)
    rng = random.Random(seed)
    pairs, seen = [], set()
    attempts = 0
    limit = max(100_000, count * 10_000)
    while len(pairs) < count and attempts < limit:
        attempts += 1
        source, destination = rng.sample(nodes, 2)
        if (source, destination) in seen:
            continue
        if _haversine_m(coords[source], coords[destination]) < min_distance_m:
            continue
        seen.add((source, destination))
        pairs.append(OD(
            f"random_{len(pairs) + 1:03d}", *coords[source], *coords[destination]))
    if len(pairs) != count:
        raise RuntimeError(f"Only sampled {len(pairs)}/{count} random routable pairs")
    return pairs


def _to_segments(rows) -> list[Segment]:
    return [Segment(int(sid), float(length), float(seconds)) for sid, length, seconds in rows]


def _metrics(route: list[Segment], risks: dict[int, float]) -> dict:
    return {
        "time_min": sum(s.time_s for s in route) / 60.0,
        "length_km": sum(s.length_m for s in route) / 1000.0,
        "risky_km": sum(s.length_m for s in route
                        if risks.get(s.segment_id, 0.0) > RISKY_THRESHOLD) / 1000.0,
    }


def _evaluate_pair_records(conn, label: str, when: datetime, risks: dict[int, float],
                           pair_sets: dict[str, list[OD]], betas: list[float],
                           floors: list[float]) -> tuple[list[dict], list[dict]]:
    aggregate, detailed = [], []
    for set_name, ods in pair_sets.items():
        print(f"Sweep {label}, {set_name}: {len(ods)} pairs", flush=True)
        accum = {(floor, beta): {"fast_time": 0.0, "safe_time": 0.0,
                                 "fast_risky": 0.0, "safe_risky": 0.0,
                                 "different": 0, "over": 0}
                 for floor in floors for beta in betas}
        for od in ods:
            origin, destination = (od.o_lon, od.o_lat), (od.d_lon, od.d_lat)
            src, dst, as_of = snap_route_nodes_with_connection(conn, origin, destination, when)
            fast_raw, _ = route_for_nodes_with_connection(conn, src, dst, 0.0, as_of, 0.0)
            fast = _to_segments(fast_raw)
            fm = _metrics(fast, risks)
            for floor in floors:
                for beta in betas:
                    if beta == 0.0:
                        safe = fast
                    else:
                        safe_raw, _ = route_for_nodes_with_connection(
                            conn, src, dst, beta, as_of, floor)
                        safe = _to_segments(safe_raw)
                    sm = _metrics(safe, risks)
                    is_different = [s.segment_id for s in fast] != [s.segment_id for s in safe]
                    tau_pair = (sm["time_min"] / fm["time_min"] - 1.0) * 100.0 if fm["time_min"] else 0.0
                    acc = accum[(floor, beta)]
                    acc["fast_time"] += fm["time_min"]
                    acc["safe_time"] += sm["time_min"]
                    acc["fast_risky"] += fm["risky_km"]
                    acc["safe_risky"] += sm["risky_km"]
                    acc["different"] += int(is_different)
                    acc["over"] += int(tau_pair > 15.0)
                    detailed.append({
                        "snapshot": label, "as_of": as_of.isoformat(sep=" "),
                        "pair_set": set_name, "od_id": od.od_id,
                        "beta": beta, "risk_floor_for_cost": floor,
                        "same_route": not is_different,
                        "fastest_time_min": fm["time_min"], "safest_time_min": sm["time_min"],
                        "fastest_risky_km": fm["risky_km"], "safest_risky_km": sm["risky_km"],
                        "tau_pair_pct": tau_pair,
                    })
        for floor in floors:
            for beta in betas:
                acc = accum[(floor, beta)]
                aggregate.append({
                    "snapshot": label, "as_of": as_of.isoformat(sep=" "),
                    "pair_set": set_name, "n_pairs": len(ods),
                    "beta": beta, "risk_floor_for_cost": floor,
                    "route_difference_pct": 100.0 * acc["different"] / len(ods),
                    "rho_pct": (None if acc["fast_risky"] == 0 else
                                (1.0 - acc["safe_risky"] / acc["fast_risky"]) * 100.0),
                    "tau_pct": (acc["safe_time"] / acc["fast_time"] - 1.0) * 100.0
                               if acc["fast_time"] else None,
                    "pair_tau_over_15_pct": 100.0 * acc["over"] / len(ods),
                    "fastest_risky_km_total": acc["fast_risky"],
                    "safest_risky_km_total": acc["safe_risky"],
                    "fastest_time_min_total": acc["fast_time"],
                    "safest_time_min_total": acc["safe_time"],
                })
    return aggregate, detailed


def _k1_avoided(conn, when: datetime, ods: list[OD], risks: dict[int, float], out_path: str):
    cfg = load_risk_config()
    result = []
    for od in ods[:20]:
        fast_raw, _ = route_for_beta_with_connection(
            conn, (od.o_lon, od.o_lat), (od.d_lon, od.d_lat), 0.0, when, 0.0)
        safe_raw, _ = route_for_beta_with_connection(
            conn, (od.o_lon, od.o_lat), (od.d_lon, od.d_lat), 20.0, when, 0.0)
        fast = {sid: (length, seconds) for sid, length, seconds in fast_raw}
        safe_ids = {sid for sid, _, _ in safe_raw}
        avoided = set(fast) - safe_ids
        if not avoided:
            continue
        with conn.cursor() as cur:
            cur.execute(
                """SELECT w.gid, w.name, ss.rel_m
                   FROM ways w JOIN segment_station ss ON ss.segment_id = w.gid
                   WHERE w.gid = ANY(%s)""", (list(avoided),))
            info = {int(gid): (name, rel) for gid, name, rel in cur.fetchall()}
        for sid in sorted(avoided):
            name, rel = info.get(sid, (None, None))
            terrain = depression_class(rel, cfg)
            if terrain not in ("moderate", "deep"):
                continue
            length, seconds = fast[sid]
            risk = risks.get(sid, 0.0)
            multiplier = 1.0 + 20.0 * max(0.0, risk)
            result.append({
                "od_id": od.od_id, "segment_id": sid, "name": name,
                "rel_m": rel, "terrain_class": terrain, "risk": risk,
                "beta": 20.0, "risk_floor_for_cost": 0.0,
                "cost_multiplier": multiplier,
                "fastest_time_s_on_segment": seconds,
                "weighted_edge_cost_time_s": seconds * multiplier,
                "length_m": length,
            })
    _write_csv(out_path, result, ["od_id", "segment_id", "name", "rel_m", "terrain_class", "risk",
                                  "beta", "risk_floor_for_cost", "cost_multiplier",
                                  "fastest_time_s_on_segment", "weighted_edge_cost_time_s", "length_m"])
    return result


def _write_csv(path: str, rows: list[dict], fields: list[str] | None = None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not fields:
        fields = list(rows[0]) if rows else []
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--conditioned-pairs", required=True,
                        help="beta_pairs.csv with pair_id,source,destination")
    parser.add_argument("--out", default="pinned_eval_out")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--random-pairs", type=int, default=100)
    parser.add_argument("--min-distance-km", type=float, default=1.5)
    parser.add_argument("--betas", nargs="+", type=float, default=BETAS_DEFAULT)
    parser.add_argument("--risk-floor-for-cost", nargs="+", type=float, default=[0.0],
                        help="r0 values; pass 0 0.2 to run the requested two-floor sweep")
    parser.add_argument("--diagnostics-only", action="store_true",
                        help="compute and report pinned snapshots, then stop before routing sweeps")
    args = parser.parse_args(argv)
    if any(not 0.0 <= v <= 1.0 for v in args.risk_floor_for_cost):
        parser.error("risk-floor values must be in [0, 1]")
    if any(v < 0 for v in args.betas):
        parser.error("beta values must be nonnegative")

    os.makedirs(args.out, exist_ok=True)
    with psycopg.connect(args.dsn) as conn:
        k1 = _select_k1(conn)
        k2 = _select_k2(conn)
        print(f"Pinned snapshots: K1={k1.date()} 22:10; K2={k2}; K3={K3}")
        print("Independent checks: " + ", ".join(t.isoformat(sep=" ") for t in HOLDOUTS))

        conditioned = _conditioned_pairs(conn, args.conditioned_pairs)
        random_pairs = _random_pairs(conn, args.random_pairs, args.seed, args.min_distance_km * 1000.0)
        pair_sets = {"risk_conditioned_22_10_2022": conditioned,
                     f"random_seed_{args.seed}_min_{args.min_distance_km:g}km": random_pairs}
        print(f"Pair sets: conditioned={len(conditioned)}; random={len(random_pairs)}; "
              f"random min straight-line distance={args.min_distance_km:g} km")

        base = _compute_config(True)
        off = _compute_config(False)
        diagnostics = []
        for label, when in (("K1_dry", k1), ("K2_rain_peak", k2), ("K3_tide_on", K3),
                            ("holdout_2022-08-15", HOLDOUTS[0]), ("holdout_2022-10-01", HOLDOUTS[1])):
            diagnostics.append(_diagnostic(conn, label, when, base, conditioned[0], force=True))
        diagnostics.append(_diagnostic(conn, "K3_tide_off", K3, off, conditioned[0], force=True))
        diagnostics.append(_diagnostic(conn, "K3_tide_on_restored", K3, base, conditioned[0], force=True))
        _write_csv(os.path.join(args.out, "snapshot_diagnostics.csv"), diagnostics)

        k1_risks = _risk_map(conn, k1)
        avoided = _k1_avoided(conn, k1, conditioned[:20], k1_risks,
                              os.path.join(args.out, "k1_avoided_moderate_deep.csv"))
        print(f"K1 diagnostic: {len(avoided)} avoided moderate/deep segments in first 20 conditioned pairs; "
              f"details saved to k1_avoided_moderate_deep.csv")
        if args.diagnostics_only:
            print("Diagnostics complete; sweep skipped by --diagnostics-only")
            return

        # Fixed-parameter holdout checks are reported separately and never used to choose beta/r0.
        holdout_rows = []
        for when, label in zip(HOLDOUTS, ("holdout_2022-08-15", "holdout_2022-10-01")):
            risks = _risk_map(conn, when)
            for set_name, ods in pair_sets.items():
                for od in ods:
                    fast_raw, actual = route_for_beta_with_connection(
                        conn, (od.o_lon, od.o_lat), (od.d_lon, od.d_lat), 0.0, when, 0.0)
                    safe_raw, actual = route_for_beta_with_connection(
                        conn, (od.o_lon, od.o_lat), (od.d_lon, od.d_lat), 20.0, when, 0.0)
                    fm, sm = _metrics(_to_segments(fast_raw), risks), _metrics(_to_segments(safe_raw), risks)
                    holdout_rows.append({
                        "snapshot": label, "as_of": actual.isoformat(sep=" "), "pair_set": set_name,
                        "od_id": od.od_id, "beta": 20.0, "risk_floor_for_cost": 0.0,
                        "same_route": [x[0] for x in fast_raw] == [x[0] for x in safe_raw],
                        "fastest_time_min": fm["time_min"], "safest_time_min": sm["time_min"],
                        "fastest_risky_km": fm["risky_km"], "safest_risky_km": sm["risky_km"],
                    })
        _write_csv(os.path.join(args.out, "independent_holdout_beta20_r0_0.csv"), holdout_rows)

        aggregate_rows, detailed_rows = [], []
        modes = [("K1_dry", k1, base), ("K2_rain_peak", k2, base),
                 ("K3_tide_off", K3, off), ("K3_tide_on", K3, base)]
        for label, when, cfg in modes:
            _ensure_snapshot(conn, when, cfg, force=(label.startswith("K3_")))
            risk_map = _risk_map(conn, when)
            aggregate, detail = _evaluate_pair_records(
                conn, label, when, risk_map, pair_sets, args.betas, args.risk_floor_for_cost)
            aggregate_rows.extend(aggregate)
            detailed_rows.extend(detail)
        _write_csv(os.path.join(args.out, "beta_r0_sweep_summary.csv"), aggregate_rows)
        _write_csv(os.path.join(args.out, "beta_r0_sweep_pairs.csv"), detailed_rows)

        print(f"Completed {len(aggregate_rows)} aggregate configurations and "
              f"{len(detailed_rows)} pair-level rows. Outputs: {args.out}")


if __name__ == "__main__":
    main()
