"""scripts/load_elevation.py: thay cao độ tạm 1.5 m trong segment_station.elevation_m
bằng cao độ thật lấy từ DEM (Copernicus GLO-30, 30 m, mốc độ cao EGM2008).

Cách tính cho mỗi đoạn (segment_id = ways.gid):
  * lấy 5 điểm dọc đoạn đường: ST_LineInterpolatePoint(the_geom, f), f = 0, 0.25, 0.5, 0.75, 1;
  * đọc cao độ DEM tại 5 điểm, bỏ giá trị nodata;
  * lấy GIÁ TRỊ NHỎ NHẤT (nước đọng ở chỗ thấp nhất của đoạn).
Đoạn không có giá trị hợp lệ nào thì giữ nguyên cao độ cũ.

Ghi vào DB bằng bảng tạm + COPY rồi một lệnh UPDATE. Kết quả chỉ phụ thuộc hình học
đoạn đường và DEM, nên chạy lại nhiều lần vẫn cho cùng kết quả.

Chạy (cần cài scripts/requirements.txt trong container trước):
  docker compose exec backend python -m scripts.load_elevation \
      --dem /data/dem/Copernicus_DSM_COG_10_N10_00_E106_00_DEM.tif [--dry-run]

Lưu ý: chạy lại scripts/load_osm.sh sẽ tạo lại segment_station với cao độ 1.5,
phải chạy lại script này.
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict

import numpy as np
import rasterio
from rasterio.transform import rowcol
from rasterio.warp import transform as warp_transform
from rasterio.windows import Window

from app.core.db import get_connection

DEFAULT_DEM = "/data/dem/Copernicus_DSM_COG_10_N10_00_E106_00_DEM.tif"
FRACTIONS = (0.0, 0.25, 0.5, 0.75, 1.0)
LOW_ELEVATION_M = 1.54   # ngưỡng để đếm số đoạn "thấp" trong thống kê
# Một số DEM đánh dấu ô trống bằng giá trị âm rất lớn (vd. -32767) mà không khai báo nodata
MIN_VALID_M = -100.0

POINTS_SQL = """
SELECT s.segment_id, ST_X(p.geom), ST_Y(p.geom)
FROM segment_station s
JOIN ways w ON w.gid = s.segment_id
CROSS JOIN unnest(%s::double precision[]) AS f(frac)
CROSS JOIN LATERAL (SELECT ST_LineInterpolatePoint(w.the_geom, f.frac) AS geom) p
"""


def fetch_points(conn) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
    """Trả về (segment_id, lon, lat) của mọi điểm mẫu và tổng số đoạn trong segment_station."""
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM segment_station")
        total = cur.fetchone()[0]
        cur.execute(POINTS_SQL, (list(FRACTIONS),))
        rows = cur.fetchall()
    if not rows:
        return np.empty(0, np.int64), np.empty(0), np.empty(0), total
    arr = np.array(rows, dtype=object)
    return (arr[:, 0].astype(np.int64), arr[:, 1].astype(float), arr[:, 2].astype(float), total)


def sample_dem(dem_path: str, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Cao độ DEM tại các điểm (lon/lat EPSG:4326); NaN nếu nodata hoặc nằm ngoài DEM."""
    out = np.full(len(xs), np.nan)
    if len(xs) == 0:
        return out
    with rasterio.open(dem_path) as ds:
        if ds.crs is not None and ds.crs.to_epsg() != 4326:
            xs, ys = (np.asarray(v) for v in warp_transform("EPSG:4326", ds.crs, xs, ys))
        rows, cols = (np.asarray(v, dtype=np.int64) for v in rowcol(ds.transform, xs, ys))
        inside = (rows >= 0) & (rows < ds.height) & (cols >= 0) & (cols < ds.width)
        if not inside.any():
            return out
        # Đọc một cửa sổ bao quanh các điểm thay vì cả tấm DEM
        r0, r1 = rows[inside].min(), rows[inside].max()
        c0, c1 = cols[inside].min(), cols[inside].max()
        window = Window(c0, r0, c1 - c0 + 1, r1 - r0 + 1)
        band = ds.read(1, window=window, masked=True)
        values = np.ma.filled(band.astype(float), np.nan)
        if ds.nodata is not None:
            values[values == ds.nodata] = np.nan
    out[inside] = values[rows[inside] - r0, cols[inside] - c0]
    out[~np.isfinite(out) | (out < MIN_VALID_M)] = np.nan
    return out


def min_per_segment(seg_ids: np.ndarray, values: np.ndarray) -> dict[int, float]:
    """Giá trị hợp lệ nhỏ nhất của mỗi đoạn; đoạn không có giá trị hợp lệ thì không có mặt."""
    best: dict[int, float] = defaultdict(lambda: np.inf)
    for sid, v in zip(seg_ids.tolist(), values.tolist()):
        if v == v and v < best[sid]:   # v == v loại NaN
            best[sid] = v
    return {sid: round(v, 3) for sid, v in best.items() if np.isfinite(v)}


def write_elevations(conn, elevations: dict[int, float]) -> int:
    """Ghi bằng bảng tạm + COPY rồi một lệnh UPDATE; trả về số dòng được cập nhật."""
    with conn.cursor() as cur:
        cur.execute(
            "CREATE TEMP TABLE tmp_elevation "
            "(segment_id bigint PRIMARY KEY, elevation_m double precision NOT NULL) "
            "ON COMMIT DROP"
        )
        with cur.copy("COPY tmp_elevation (segment_id, elevation_m) FROM STDIN") as copy:
            for sid, elev in elevations.items():
                copy.write_row((sid, elev))
        cur.execute(
            "UPDATE segment_station s SET elevation_m = t.elevation_m "
            "FROM tmp_elevation t WHERE s.segment_id = t.segment_id"
        )
        updated = cur.rowcount
    conn.commit()
    return updated


def print_stats(total: int, elevations: dict[int, float], n_points: int, n_bad_points: int) -> None:
    n_ok = len(elevations)
    print(f"Tổng số đoạn trong segment_station : {total}")
    print(f"Số điểm mẫu                         : {n_points} ({n_bad_points} điểm nodata/ngoài DEM)")
    print(f"Số đoạn có cao độ (sẽ cập nhật)     : {n_ok}")
    print(f"Số đoạn nodata (giữ nguyên)         : {total - n_ok}")
    if n_ok == 0:
        return
    v = np.fromiter(elevations.values(), dtype=float)
    p10, p50, p90 = np.percentile(v, [10, 50, 90])
    print("Cao độ (m, EGM2008), min / p10 / trung vị / p90 / max:")
    print(f"  {v.min():.2f} / {p10:.2f} / {p50:.2f} / {p90:.2f} / {v.max():.2f}")
    n_low = int((v < LOW_ELEVATION_M).sum())
    print(f"Số đoạn có cao độ < {LOW_ELEVATION_M} m        : {n_low} ({100 * n_low / n_ok:.1f}%)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nạp cao độ DEM vào segment_station.elevation_m")
    parser.add_argument("--dem", default=DEFAULT_DEM, help=f"đường dẫn file DEM (mặc định {DEFAULT_DEM})")
    parser.add_argument("--dry-run", action="store_true", help="chỉ in thống kê, không ghi DB")
    args = parser.parse_args(argv)

    with get_connection() as conn:
        seg_ids, xs, ys, total = fetch_points(conn)
        values = sample_dem(args.dem, xs, ys)
        elevations = min_per_segment(seg_ids, values)
        print_stats(total, elevations, len(values), int(np.isnan(values).sum()))

        if args.dry_run:
            print("--dry-run: không ghi DB.")
            return 0
        updated = write_elevations(conn, elevations)
        print(f"Đã cập nhật elevation_m cho {updated} đoạn.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
