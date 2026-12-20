"""Inspect tide exposure and compare risk at 2022-10-24 22:10 without writing snapshots."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime

try:  # backend container puts /code on PYTHONPATH
    from app.core.db import get_connection
    from app.risk.compute import ComputeConfig, compute_segment_risks, load_inputs
    from app.risk.logic import load_risk_config
except ModuleNotFoundError:  # repository-root invocation
    from backend.app.core.db import get_connection
    from backend.app.risk.compute import ComputeConfig, compute_segment_risks, load_inputs
    from backend.app.risk.logic import load_risk_config


CHECK_AT = datetime(2022, 10, 24, 22, 10)
HAND_LIMITS = (0.0, 0.25, 0.5)
DEM_LIMITS = (2.0, 3.0, 4.0, 5.0)


def print_exposure_grid(conn) -> dict[tuple[float, float], float]:
    percentages = {}
    with conn.cursor() as cur:
        cur.execute("""
            SELECT count(*),
                   count(*) FILTER (WHERE hand_m IS NOT NULL AND dem_m IS NOT NULL)
            FROM segment_station
        """)
        total, with_both = cur.fetchone()
        print(f"Segments: {total}; có cả hand_m và dem_m: {with_both}")
        print("Tỷ lệ chịu ảnh hưởng triều theo ngưỡng (hand × dem):")
        print("max_hand_m | " + " | ".join(f"dem≤{limit:g}m" for limit in DEM_LIMITS))
        for hand_limit in HAND_LIMITS:
            vals = []
            for dem_limit in DEM_LIMITS:
                cur.execute("""
                    SELECT count(*) FILTER (
                        WHERE hand_m IS NOT NULL AND dem_m IS NOT NULL
                          AND hand_m <= %s AND dem_m <= %s
                    )
                    FROM segment_station
                """, (hand_limit, dem_limit))
                count = cur.fetchone()[0]
                pct = 100 * count / total if total else 0
                percentages[(hand_limit, dem_limit)] = pct
                vals.append(f"{pct:5.2f}% ({count})")
            print(f"{hand_limit:10.2f} | " + " | ".join(vals))
    return percentages


def print_tide_history(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT muc_bao_dong, count(DISTINCT ngay) AS days, count(*) AS station_days
            FROM tide_daily
            WHERE muc_bao_dong BETWEEN 0 AND 3
            GROUP BY muc_bao_dong
            ORDER BY muc_bao_dong
        """)
        rows = cur.fetchall()
    print("Số ngày / station-day theo muc_bao_dong:")
    found = {level: (days, station_days) for level, days, station_days in rows}
    for level in range(4):
        days, station_days = found.get(level, (0, 0))
        print(f"  BĐ{level}: {days} ngày; {station_days} station-day")


def risk_rates(conn, name: str, bump: bool, floor: bool) -> tuple[int, float, float]:
    rules = deepcopy(load_risk_config())
    rules["tide_adjustment"]["bump_enabled"] = bump
    rules["tide_adjustment"]["floor_enabled"] = floor
    cfg = ComputeConfig(risk_rules=rules)
    segments, rain_series, tide_series, rain_ranges = load_inputs(conn, CHECK_AT, cfg)
    rows, stats = compute_segment_risks(
        segments, rain_series, tide_series, CHECK_AT, cfg, rain_ranges)
    n = len(rows)
    high = sum(risk > 0.7 for _, _, risk in rows)
    elevated = sum(risk > 0.3 for _, _, risk in rows)
    high_pct = 100 * high / n if n else 0.0
    elevated_pct = 100 * elevated / n if n else 0.0
    print(f"{name}: computed={stats.computed}, skipped_station={stats.skipped_no_station}, "
          f"skipped_rain={stats.skipped_no_data}, >0.7={high_pct:.2f}% ({high}), "
          f">0.3={elevated_pct:.2f}% ({elevated})")
    return n, high_pct, elevated_pct


def main() -> None:
    print(f"Tide check, as-of {CHECK_AT:%Y-%m-%d %H:%M}; không ghi DB.")
    with get_connection() as conn:
        grid = print_exposure_grid(conn)
        print_tide_history(conn)
        print("Risk tại mốc kiểm tra:")
        risk_rates(conn, "tắt triều", bump=False, floor=False)
        risk_rates(conn, "chỉ bump", bump=True, floor=False)
        risk_rates(conn, "bump + sàn", bump=True, floor=True)
    exposure = load_risk_config()["tide_adjustment"]["exposure"]
    configured_pct = grid.get((exposure["max_hand_m"], exposure["max_dem_m"]), 0.0)
    if configured_pct >= 10.0:
        print(f"CẢNH BÁO: cấu hình hiện tại phơi nhiễm {configured_pct:.2f}%, "
              "không đạt mục tiêu dưới khoảng 10%.")
    else:
        print(f"Cấu hình hiện tại phơi nhiễm {configured_pct:.2f}%, dưới mục tiêu khoảng 10%.")


if __name__ == "__main__":
    main()
