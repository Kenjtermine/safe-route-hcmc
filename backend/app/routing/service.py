"""Routing service: pgRouting (pgr_aStar), cost = time × (1 + β × p)."""
from collections.abc import Iterable, Mapping
from datetime import datetime

from psycopg import sql
from psycopg.rows import dict_row
from app.explain.engine import RISKY_PROB

from app.core.db import get_connection

BETA_SAFEST = 20.0
SNAP_MAX_M = 500
LOW_CONF_M = 5000  # xa trạm mưa hơn ngưỡng này (hoặc chưa có khoảng cách) thì low_confidence
ROUTE_RISK_MIN = 0.05

# Đoạn "unknown": không có dòng road_segment_risk tại snapshot đang dùng (r.risk IS NULL).
# Khi tính chi phí, p của đoạn unknown lấy bằng R_UNKNOWN thay vì 0: giá trị bảo thủ (không
# coi đoạn thiếu dữ liệu là an toàn), nhưng thấp hơn ngưỡng nguy hiểm RISKY_PROB = 0.7 để
# Safest không né đoạn unknown như né một đoạn ngập thật. Có thể chỉnh khi hiệu chỉnh.
# Tuyến Fastest (β = 0) không bị ảnh hưởng. Đoạn unknown KHÔNG cộng vào risky_km, KHÔNG tính
# vào max_risk; phần đường này được báo riêng qua unknown_km.
R_UNKNOWN = 0.5

URBAN_SPEED_CAP_KMH = 40.0  # giả định tốc độ thực tế nội đô thấp hơn so với maxspeed trong OSM
T_FWD = f"w.cost_s * GREATEST(1.0, COALESCE(w.maxspeed_forward, {URBAN_SPEED_CAP_KMH}) / {URBAN_SPEED_CAP_KMH})"
T_REV = f"w.reverse_cost_s * GREATEST(1.0, COALESCE(w.maxspeed_backward, {URBAN_SPEED_CAP_KMH}) / {URBAN_SPEED_CAP_KMH})"

LngLat = tuple[float, float]


class OutOfAreaError(Exception):
    pass


class NoRouteError(Exception):
    pass


SNAP_SQL = """
WITH p AS (SELECT ST_SetSRID(ST_MakePoint(%s, %s), 4326) AS g)
SELECT v.id, ST_Distance(v.the_geom::geography, p.g::geography) AS d
FROM ways_vertices_pgr v, p
ORDER BY v.the_geom <-> p.g
LIMIT 1
"""

PATH_SQL = f"""
SELECT p.path_seq, w.gid, w.name, w.length_m,
       CASE WHEN p.node = w.source THEN {T_FWD} ELSE {T_REV} END AS time_s,
       r.risk AS risk,
       s.d_mua_m,
       ST_AsGeoJSON(CASE WHEN p.node = w.source THEN w.the_geom
                         ELSE ST_Reverse(w.the_geom) END)::json AS geom
FROM pgr_aStar(%s::text, %s::bigint, %s::bigint, directed => true) p
JOIN ways w ON w.gid = p.edge
LEFT JOIN road_segment_risk r ON r.segment_id = w.gid AND r.thoi_diem = %s
LEFT JOIN segment_station s ON s.segment_id = w.gid
ORDER BY p.path_seq
"""

RISK_SQL = """
SELECT r.risk, s.d_mua_m,
       ST_AsGeoJSON(ST_SimplifyPreserveTopology(w.the_geom, 0.00003))::json AS geom
FROM ways w
JOIN road_segment_risk r ON r.segment_id = w.gid AND r.thoi_diem = %s
LEFT JOIN segment_station s ON s.segment_id = w.gid
WHERE w.the_geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326) AND r.risk >= %s
"""


def is_low_confidence(d_mua_m: float | None) -> bool:
    """Đoạn xa trạm mưa hơn LOW_CONF_M, hoặc chưa có khoảng cách tới trạm (NULL)."""
    return d_mua_m is None or d_mua_m > LOW_CONF_M


def unknown_length_km(rows: Iterable[Mapping]) -> float:
    """Số km của tuyến đi qua đoạn unknown (risk là None), làm tròn 2 chữ số như risky_km."""
    return round(sum(r["length_m"] or 0 for r in rows if r["risk"] is None) / 1000, 2)


def recommend_unless_unknown(recommended: bool, unknown_km: float) -> bool:
    """Tuyến đi qua đoạn chưa có dữ liệu rủi ro (unknown_km > 0) không được đề xuất; còn lại giữ nguyên."""
    return recommended and not unknown_km > 0


def latest_time(cur) -> datetime | None:
    cur.execute("SELECT max(thoi_diem) AS t FROM road_segment_risk")
    return cur.fetchone()["t"]


def _snap(cur, point: LngLat, label: str) -> int:
    cur.execute(SNAP_SQL, point)
    row = cur.fetchone()
    if row is None or row["d"] > SNAP_MAX_M:
        raise OutOfAreaError(f"{label} nằm ngoài vùng hỗ trợ.")
    return row["id"]


def _edges_sql(conn, beta: float, t: datetime | None) -> str:
    q = sql.SQL("""
        SELECT w.gid AS id, w.source, w.target,
               ({tf}) * (1 + {b} * COALESCE(r.risk, {ru})) AS cost,
               ({tr}) * (1 + {b} * COALESCE(r.risk, {ru})) AS reverse_cost,
               w.x1, w.y1, w.x2, w.y2
        FROM ways w
        LEFT JOIN road_segment_risk r ON r.segment_id = w.gid AND r.thoi_diem = {t}
    """).format(b=sql.Literal(float(beta)), t=sql.Literal(t), ru=sql.Literal(float(R_UNKNOWN)),
                tf=sql.SQL(T_FWD), tr=sql.SQL(T_REV))
    return q.as_string(conn)


def _path_rows(conn, cur, src: int, dst: int, beta: float, t: datetime | None) -> list[dict]:
    cur.execute(PATH_SQL, (_edges_sql(conn, beta, t), src, dst, t))
    return cur.fetchall()


def _summarize(kind: str, rows: list[dict]) -> dict:
    if not rows:
        raise NoRouteError("Không tìm được đường nối hai điểm này.")
    coords: list = []
    for r in rows:
        c = r["geom"]["coordinates"]
        coords.extend(c[1:] if coords else c)
    by_name: dict[str, float] = {}
    for r in rows:
        if r["name"]:
            by_name[r["name"]] = by_name.get(r["name"], 0) + (r["length_m"] or 0)
    secs = sum(r["time_s"] or 0 for r in rows)
    known = [r for r in rows if r["risk"] is not None]  # đoạn unknown không vào risky_km / max_risk
    # bổ sung risky_km bị thiếu như đã chốt trong hợp đồng
    risky_km = sum(r["length_m"] or 0 for r in known if r["risk"] > RISKY_PROB) / 1000
    return {
        "kind": kind,
        "duration_min": max(1, round(secs / 60)),
        "distance_km": round(sum(r["length_m"] or 0 for r in rows) / 1000, 1),
        "time_min": secs / 60,
        "length_km": sum(r["length_m"] or 0 for r in rows) / 1000,
        "via": sorted(by_name, key=by_name.get, reverse=True)[:2],
        "max_risk": float(max((r["risk"] for r in known), default=0)),
        "risky_km": round(risky_km, 2), # thêm risky_km vào kết quả trả về
        "unknown_km": unknown_length_km(rows),
        # Đoạn unknown không được thêm vào đây (p = null sẽ làm vỡ RiskSegment.p: float và biểu
        # thức màu của frontend), nên cờ unknown của các phần tử hiện luôn là False.
        "risk_segments": [
            {"p": float(r["risk"]), "low_confidence": is_low_confidence(r["d_mua_m"]),
             "unknown": False, "geometry": r["geom"]}
            for r in known if r["risk"] >= ROUTE_RISK_MIN and r["geom"]
        ],
        "clearance_m": None,
        "geometry": {"type": "LineString", "coordinates": coords},
        "edge_ids": [r["gid"] for r in rows],
    }


def find_routes(origin: LngLat, destination: LngLat, beta: float = BETA_SAFEST,
                at: datetime | None = None):
    """Trả (fastest, safest, as_of). at=None: dùng thời điểm rủi ro mới nhất."""
    with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        t = at or latest_time(cur)
        src = _snap(cur, origin, "Điểm xuất phát")
        dst = _snap(cur, destination, "Điểm đến")
        if src == dst:
            raise NoRouteError("Điểm đi và điểm đến trùng nhau.")
        out = {}
        for kind, b in (("fastest", 0.0), ("safest", beta)):
            out[kind] = _summarize(kind, _path_rows(conn, cur, src, dst, b, t))
    return out["fastest"], out["safest"], t


def route_segments(origin: LngLat, destination: LngLat, beta: float = BETA_SAFEST,
                   at: datetime | None = None):
    """Trả (fastest, safest): mỗi tuyến là list (segment_id, length_m, time_s). Dùng cho scripts/evaluate."""
    with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        t = at or latest_time(cur)
        src = _snap(cur, origin, "Điểm xuất phát")
        dst = _snap(cur, destination, "Điểm đến")
        if src == dst:
            raise NoRouteError("Điểm đi và điểm đến trùng nhau.")
        out = []
        for b in (0.0, beta):
            rows = _path_rows(conn, cur, src, dst, b, t)
            if not rows:
                raise NoRouteError("Không tìm được đường nối hai điểm này.")
            out.append([(r["gid"], float(r["length_m"] or 0), float(r["time_s"] or 0)) for r in rows])
    return out[0], out[1]


def risk_geojson(bbox: tuple[float, float, float, float], min_risk: float = 0.05) -> dict:
    """Lớp rủi ro cho bản đồ: chỉ các đoạn trong khung nhìn và có p >= min_risk."""
    with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        t = latest_time(cur)
        cur.execute(RISK_SQL, (t, *bbox, min_risk))
        feats = [
            {"type": "Feature", "geometry": r["geom"],
             "properties": {"p": float(r["risk"]), "low_confidence": is_low_confidence(r["d_mua_m"])}}
            for r in cur.fetchall() if r["geom"]
        ]
    return {"type": "FeatureCollection", "features": feats, "as_of": t.isoformat() if t else None}