"""scripts/load_elevation.py: nạp giá trị raster (DEM hoặc HAND) vào một cột của segment_station.

  * elevation_m (mặc định): cột mô hình rủi ro đang dùng; thay cao độ tạm 1.5 m;
  * dem_m : cao độ Copernicus GLO-30 (30 m, mốc độ cao EGM2008);
  * hand_m: HAND, độ cao so với kênh rạch gần nhất (Copernicus GLO-30 HAND, cùng lưới với DEM).

Cách tính cho mỗi đoạn (segment_id = ways.gid):
  * lấy 5 điểm dọc đoạn đường: ST_LineInterpolatePoint(the_geom, f), f = 0, 0.25, 0.5, 0.75, 1;
  * đọc raster tại 5 điểm, bỏ giá trị nodata và điểm rơi trên mặt nước: file DEM dùng làm mask
    (--water-mask-dem, mặc định chính file --dem) có giá trị <= --water-max tại điểm đó.
    Copernicus làm phẳng sông/kênh về 0 m và không có mặt cầu;
  * lấy GIÁ TRỊ NHỎ NHẤT (nước đọng ở chỗ thấp nhất của đoạn).
Đoạn không còn điểm hợp lệ nào (vd. cầu nằm hẳn trên sông) thì ghi NULL.

Ghi vào DB bằng bảng tạm + COPY rồi một lệnh UPDATE. Kết quả chỉ phụ thuộc hình học
đoạn đường và DEM, nên chạy lại nhiều lần vẫn cho cùng kết quả.

Chạy (cần cài scripts/requirements.txt trong container trước):
  docker compose exec backend python -m scripts.load_elevation \
      --dem /data/dem/Copernicus_DSM_COG_10_N10_00_E106_00_DEM.tif [--dry-run]
  # HAND vào hand_m, dùng DEM làm mask mặt nước (HAND = 0 ở kênh rạch là giá trị hợp lệ):
  docker compose exec backend python -m scripts.load_elevation --column hand_m \
      --dem /data/dem/Copernicus_DSM_COG_10_N10_00_E106_00_HAND.tif \
      --water-mask-dem /data/dem/Copernicus_DSM_COG_10_N10_00_E106_00_DEM.tif

Lưu ý: chạy lại scripts/load_osm.sh sẽ tạo lại segment_station với cao độ 1.5,
phải chạy lại script này.
"""
from __future__ import annotations

import argparse
import sys

import numpy as np
import rasterio
from rasterio.transform import rowcol
from rasterio.warp import transform as warp_transform
from psycopg import sql
from rasterio.windows import Window

from app.core.db import get_connection

DEFAULT_DEM = "/data/dem/Copernicus_DSM_COG_10_N10_00_E106_00_DEM.tif"
FRACTIONS = (0.0, 0.25, 0.5, 0.75, 1.0)
COLUMNS = ("elevation_m", "dem_m", "hand_m")   # chỉ cho phép ghi vào các cột này
LOW_ELEVATION_M = 1.54   # ngưỡng để đếm số đoạn "thấp" trong thống kê
DEFAULT_WATER_MAX_M = 0.0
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


def drop_water(values: np.ndarray, mask_values: np.ndarray, water_max: float) -> tuple[np.ndarray, int]:
    """Đặt NaN cho điểm có mask_values <= water_max (mặt nước); trả về (giá trị mới, số điểm bị loại)."""
    water = mask_values <= water_max     # NaN so sánh luôn False
    out = values.copy()
    out[water] = np.nan
    return out, int(water.sum())


def min_per_segment(seg_ids: np.ndarray, values: np.ndarray) -> dict[int, float | None]:
    """Giá trị hợp lệ nhỏ nhất của mỗi đoạn; None nếu đoạn không còn giá trị hợp lệ nào."""
    best: dict[int, float | None] = dict.fromkeys(seg_ids.tolist())
    for sid, v in zip(seg_ids.tolist(), values.tolist()):
        if v == v and (best[sid] is None or v < best[sid]):   # v == v loại NaN
            best[sid] = v
    return {sid: None if v is None else round(v, 3) for sid, v in best.items()}


def write_elevations(conn, elevations: dict[int, float | None], column: str = "elevation_m") -> int:
    """Ghi vào segment_station.<column> bằng bảng tạm + COPY rồi một lệnh UPDATE.

    Trả về số dòng được cập nhật.
    """
    if column not in COLUMNS:
        raise ValueError(f"cột không hợp lệ: {column}")
    with conn.cursor() as cur:
        cur.execute(
            "CREATE TEMP TABLE tmp_elevation "
            "(segment_id bigint PRIMARY KEY, elevation_m double precision) "
            "ON COMMIT DROP"
        )
        with cur.copy("COPY tmp_elevation (segment_id, elevation_m) FROM STDIN") as copy:
            for sid, elev in elevations.items():
                copy.write_row((sid, elev))
        cur.execute(
            sql.SQL(
                "UPDATE segment_station s SET {} = t.elevation_m "
                "FROM tmp_elevation t WHERE s.segment_id = t.segment_id"
            ).format(sql.Identifier(column))
        )
        updated = cur.rowcount
    conn.commit()
    return updated


def names_of(conn, segment_ids: list[int]) -> list[tuple[str, int]]:
    """(tên đường, số đoạn) của các đoạn cho trước, nhiều đoạn nhất trước."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT coalesce(name, '(không tên)'), count(*) FROM ways "
            "WHERE gid = ANY(%s) GROUP BY 1 ORDER BY 2 DESC, 1",
            (segment_ids,),
        )
        return cur.fetchall()


def print_stats(total: int, elevations: dict[int, float | None], n_points: int,
                n_nodata: int, n_water: int, null_names: list[tuple[str, int]]) -> None:
    v = np.array([e for e in elevations.values() if e is not None], dtype=float)
    n_null = len(elevations) - len(v)
    print(f"Tổng số đoạn trong segment_station : {total}")
    print(f"Số điểm mẫu                         : {n_points}")
    print(f"  bị loại vì nodata/ngoài DEM       : {n_nodata}")
    print(f"  bị loại vì là mặt nước            : {n_water}")
    print(f"Số đoạn có giá trị                  : {len(v)}")
    print(f"Số đoạn thành NULL                  : {n_null}")
    for name, n in null_names:
        print(f"    {name:<40} {n:>4}")
    if len(v) == 0:
        return
    p10, p50, p90 = np.percentile(v, [10, 50, 90])
    print("Giá trị (m), min / p10 / trung vị / p90 / max:")
    print(f"  {v.min():.2f} / {p10:.2f} / {p50:.2f} / {p90:.2f} / {v.max():.2f}")
    n_low = int((v < LOW_ELEVATION_M).sum())
    print(f"Số đoạn thấp hơn {LOW_ELEVATION_M} m            : {n_low} ({100 * n_low / len(v):.1f}%)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nạp giá trị raster (DEM/HAND) vào segment_station")
    parser.add_argument("--dem", default=DEFAULT_DEM,
                        help=f"file raster cần đọc, DEM hoặc HAND (mặc định {DEFAULT_DEM})")
    parser.add_argument("--column", choices=COLUMNS, default="elevation_m",
                        help="cột của segment_station để ghi (mặc định elevation_m)")
    parser.add_argument("--water-mask-dem", metavar="PATH",
                        help="file DEM dùng làm mask mặt nước (mặc định chính file --dem)")
    parser.add_argument("--water-max", type=float, default=DEFAULT_WATER_MAX_M,
                        help="điểm có DEM mask <= giá trị này (m) coi là mặt nước và bị bỏ (mặc định 0.0)")
    parser.add_argument("--dry-run", action="store_true", help="chỉ in thống kê, không ghi DB")
    args = parser.parse_args(argv)

    with get_connection() as conn:
        seg_ids, xs, ys, total = fetch_points(conn)
        raw = sample_dem(args.dem, xs, ys)
        n_nodata = int(np.isnan(raw).sum())
        mask = sample_dem(args.water_mask_dem, xs, ys) if args.water_mask_dem else raw
        values, n_water = drop_water(raw, mask, args.water_max)
        elevations = min_per_segment(seg_ids, values)
        null_ids = [sid for sid, e in elevations.items() if e is None]
        print_stats(total, elevations, len(values), n_nodata, n_water,
                    names_of(conn, null_ids) if null_ids else [])

        if args.dry_run:
            print("--dry-run: không ghi DB.")
            return 0
        updated = write_elevations(conn, elevations, args.column)
        print(f"Đã cập nhật {args.column} cho {updated} đoạn.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
