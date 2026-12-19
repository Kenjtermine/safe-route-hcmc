"""Compute and persist raster-based relative elevation (rel_m) for road segments.

Uses the same method as scripts/validate_risk.py on the route-validation branch:
five interpolated points per way, local circular raster median within W metres,
DEM(sample) - local median, ignore sample points with DEM <= 0, then minimum
valid value per segment. A dry run computes and reports values without DB writes.
"""
from __future__ import annotations

import argparse
import math

import numpy as np
import rasterio
from rasterio.transform import rowcol
from rasterio.windows import from_bounds
from scipy.ndimage import median_filter

from app.core.db import get_connection

DEFAULT_DEM = "/data/dem/Copernicus_DSM_COG_10_N10_00_E106_00_DEM.tif"
FRACTIONS = (0.0, 0.25, 0.5, 0.75, 1.0)


def compute_raster_rel(conn, window_m: int, dem_path: str = DEFAULT_DEM) -> dict[int, float]:
    """Return min of five DEM-minus-local-median samples for each segment."""
    if window_m <= 0:
        raise ValueError("window_m must be positive")
    with conn.cursor() as cur:
        cur.execute("""SELECT w.gid, ST_X(p.geom), ST_Y(p.geom)
                    FROM ways w CROSS JOIN unnest(%s::float8[]) f(frac)
                    CROSS JOIN LATERAL (SELECT ST_LineInterpolatePoint(w.the_geom,f.frac) geom) p
                    ORDER BY w.gid, f.frac""", (list(FRACTIONS),))
        samples = cur.fetchall()
    if not samples:
        return {}

    xs = np.asarray([r[1] for r in samples], dtype=float)
    ys = np.asarray([r[2] for r in samples], dtype=float)
    gids = np.asarray([r[0] for r in samples], dtype=np.int64)
    with rasterio.open(dem_path) as ds:
        if ds.crs is None or ds.crs.to_epsg() != 4326:
            raise ValueError("Raster rel currently requires DEM in EPSG:4326")
        center_lat = float(np.median(ys))
        pixel_x_m = abs(ds.transform.a) * 111320 * math.cos(math.radians(center_lat))
        pixel_y_m = abs(ds.transform.e) * 111320
        pad_x = window_m / (111320 * math.cos(math.radians(center_lat)))
        pad_y = window_m / 111320
        bounds = (
            max(ds.bounds.left, float(xs.min()) - pad_x),
            max(ds.bounds.bottom, float(ys.min()) - pad_y),
            min(ds.bounds.right, float(xs.max()) + pad_x),
            min(ds.bounds.top, float(ys.max()) + pad_y),
        )
        window = from_bounds(*bounds, transform=ds.transform).round_offsets().round_lengths()
        raster = ds.read(1, window=window, masked=True).astype("float32").filled(np.nan)
        if ds.nodata is not None:
            raster[raster == ds.nodata] = np.nan

        ry = max(1, int(math.ceil(window_m / pixel_y_m)))
        rx = max(1, int(math.ceil(window_m / pixel_x_m)))
        yy, xx = np.ogrid[-ry:ry + 1, -rx:rx + 1]
        disk = (yy * pixel_y_m) ** 2 + (xx * pixel_x_m) ** 2 <= window_m ** 2
        local_median = median_filter(
            np.nan_to_num(raster, nan=float(np.nanmedian(raster))),
            footprint=disk,
            mode="nearest",
        )

        rows, cols = rasterio.transform.rowcol(ds.transform, xs, ys)
        rows = np.asarray(rows) - int(window.row_off)
        cols = np.asarray(cols) - int(window.col_off)
        inside = ((rows >= 0) & (rows < raster.shape[0]) &
                  (cols >= 0) & (cols < raster.shape[1]))
        sample_dem = np.full(len(samples), np.nan)
        sample_local = np.full(len(samples), np.nan)
        sample_dem[inside] = raster[rows[inside], cols[inside]]
        sample_local[inside] = local_median[rows[inside], cols[inside]]
        valid = (np.isfinite(sample_dem) & np.isfinite(sample_local) &
                 (sample_dem > 0) & (sample_dem > -100))
        sample_rel = sample_dem - sample_local

    per_segment: dict[int, list[float]] = {}
    for segment_id, value, is_valid in zip(gids, sample_rel, valid):
        if is_valid:
            per_segment.setdefault(int(segment_id), []).append(float(value))
    return {segment_id: min(values) for segment_id, values in per_segment.items()}


def percentile(values, q: float) -> float:
    ordered = sorted(values)
    at = (len(ordered) - 1) * q / 100
    lo = int(at)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (at - lo)


def save_rel_m(conn, segment_ids: list[int], values: dict[int, float]) -> int:
    """Ensure rel_m exists and overwrite every segment, setting unsampled rows NULL."""
    with conn.cursor() as cur:
        cur.execute("ALTER TABLE segment_station ADD COLUMN IF NOT EXISTS rel_m double precision")
        cur.execute("CREATE TEMP TABLE tmp_rel_m (segment_id bigint PRIMARY KEY, rel_m double precision) ON COMMIT DROP")
        with cur.copy("COPY tmp_rel_m (segment_id, rel_m) FROM STDIN") as copy:
            for segment_id in segment_ids:
                copy.write_row((segment_id, values.get(segment_id)))
        cur.execute("""UPDATE segment_station s SET rel_m=t.rel_m
                    FROM tmp_rel_m t WHERE s.segment_id=t.segment_id""")
        updated = cur.rowcount
    conn.commit()
    return updated


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dem", default=DEFAULT_DEM)
    parser.add_argument("--window-m", type=int, default=1000)
    parser.add_argument("--dry-run", action="store_true", help="compute statistics without changing DB")
    args = parser.parse_args(argv)
    if args.window_m <= 0:
        parser.error("--window-m must be positive")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT segment_id FROM segment_station ORDER BY segment_id")
            segment_ids = [int(row[0]) for row in cur.fetchall()]
        values = compute_raster_rel(conn, args.window_m, args.dem)
        non_null = [values[sid] for sid in segment_ids if sid in values]
        null_count = len(segment_ids) - len(non_null)
        print(f"Nguồn: raster DEM; W={args.window_m} m; 5 mẫu/đoạn; rel_m = min(DEM mẫu - median cục bộ).")
        print(f"Tổng đoạn: {len(segment_ids)}; có rel_m: {len(non_null)}; NULL: {null_count}.")
        if non_null:
            for q in (5, 10, 20, 30, 40):
                print(f"P{q}: {percentile(non_null, q):.3f} m")
        if args.dry_run:
            print("--dry-run: không thêm cột và không ghi DB.")
            return 0
        updated = save_rel_m(conn, segment_ids, values)
        print(f"Đã ghi rel_m cho {updated} đoạn.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
