"""Compute segment flood risk from rel_m and recent station rainfall."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .logic import decay_factor, flood_probability, load_risk_config

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RainReading:
    ts: datetime
    mm: float


@dataclass(frozen=True)
class TideReading:
    ngay: date
    peak_m: float
    trough_m: float | None
    alert: int
    suspect: bool


@dataclass(frozen=True)
class SegmentInfo:
    segment_id: int
    rel_m: float | None
    hand_m: float | None
    dem_m: float | None
    rain_station: str | None
    rain_dist_m: float | None
    tide_station: str | None = None
    tide_dist_m: float | None = None


@dataclass
class ComputeConfig:
    rain_1h_ref_mm: float = 50.0
    rain_2h_ref_mm: float = 70.0
    stale_after_h: float = 3.0
    tide_stale_after_days: int = 1
    skip_suspect_tide: bool = True
    tide_lookback_days: int = 14
    risk_rules: dict = field(default_factory=load_risk_config)


@dataclass
class ComputeStats:
    computed: int = 0
    rel_m_null_as_normal: int = 0
    skipped_no_station: int = 0
    skipped_no_data: int = 0
    stale_segments: int = 0


def latest_asof(series, thoi_diem: datetime):
    """Latest rain observation at or before the requested time."""
    return max((r for r in series if r.ts <= thoi_diem), key=lambda r: r.ts, default=None)


def _window_sum(series, anchor: datetime, hours: float):
    """Sum records in (anchor-hours, anchor], preserving existing 1h/2h scaling."""
    vals = [r.mm for r in series if anchor - timedelta(hours=hours) < r.ts <= anchor]
    return sum(vals), len(vals)


def effective_rain(series, thoi_diem: datetime, cfg: ComputeConfig,
                   data_range: tuple[datetime, datetime] | None = None):
    """Return (mm on the existing 1-hour scale, stale), zero for an empty in-range window.

    With no explicit coverage range, use the min/max timestamps in `series`. DB callers pass
    a per-station coverage range. A requested time outside that inclusive range is missing;
    no reading in the preceding two hours while inside the range means 0 mm, never rain carried
    forward from an earlier event.
    """
    if data_range is None:
        if not series:
            return None
        data_range = (min(r.ts for r in series), max(r.ts for r in series))
    start, end = data_range
    if thoi_diem < start or thoi_diem > end:
        return None
    s1, n1 = _window_sum(series, thoi_diem, 1)
    s2, n2 = _window_sum(series, thoi_diem, 2)
    if n2 == 0:
        return 0.0, False
    mm = max(s1, s2 * cfg.rain_1h_ref_mm / cfg.rain_2h_ref_mm)
    latest = latest_asof(series, thoi_diem)
    stale = latest is not None and (thoi_diem - latest.ts).total_seconds() / 3600 > cfg.stale_after_h
    return mm, stale


def latest_tide(series, thoi_diem: datetime, cfg: ComputeConfig):
    today = thoi_diem.date()
    candidates = [r for r in series
                  if r.ngay <= today and not (cfg.skip_suspect_tide and r.suspect)]
    if not candidates:
        return None
    best = max(candidates, key=lambda r: r.ngay)
    return best, (today - best.ngay).days > cfg.tide_stale_after_days


def compute_segment_risks(segments, rain_series, tide_series, thoi_diem,
                          cfg: ComputeConfig | None = None,
                          rain_ranges: dict[str, tuple[datetime, datetime]] | None = None):
    """Pure risk computation. NULL rel_m is normal; missing rain coverage skips that segment."""
    cfg = cfg or ComputeConfig()
    rain_ranges = rain_ranges or {}
    stats = ComputeStats()
    rain_by_station = {
        station: effective_rain(series, thoi_diem, cfg, rain_ranges.get(station))
        for station, series in rain_series.items()
    }
    tide_cfg = cfg.risk_rules["tide_adjustment"]
    use_tide = bool(tide_cfg["bump_enabled"] or tide_cfg["floor_enabled"])
    tide_by_station = ({station: latest_tide(series, thoi_diem, cfg)
                        for station, series in tide_series.items()} if use_tide else {})

    rows = []
    for seg in segments:
        if seg.rel_m is None:
            stats.rel_m_null_as_normal += 1
        if seg.rain_station is None or seg.rain_dist_m is None:
            stats.skipped_no_station += 1
            continue
        rain = rain_by_station.get(seg.rain_station)
        if rain is None:
            stats.skipped_no_data += 1
            continue
        rain_mm, rain_stale = rain
        if rain_stale:
            stats.stale_segments += 1

        alert = 0
        exposure = tide_cfg["exposure"]
        tide_exposed = (
            seg.hand_m is not None and seg.dem_m is not None
            and seg.hand_m <= exposure["max_hand_m"]
            and seg.dem_m <= exposure["max_dem_m"]
        )
        if use_tide and tide_exposed and seg.tide_station is not None:
            tide = tide_by_station.get(seg.tide_station)
            if tide is not None:
                reading, tide_stale = tide
                alert = reading.alert
                if tide_stale:
                    stats.stale_segments += 1

        probability = flood_probability(
            seg.rel_m, rain_mm, alert=alert, config=cfg.risk_rules,
            tide_exposed=use_tide and tide_exposed)
        probability *= decay_factor(seg.rain_dist_m)
        rows.append((seg.segment_id, thoi_diem, round(min(max(probability, 0.0), 1.0), 4)))
        stats.computed += 1

    if stats.stale_segments:
        logger.warning("compute: %d segments used stale rain/tide observations", stats.stale_segments)
    return rows, stats


SQL_SEGMENTS = """
SELECT segment_id, rel_m, hand_m, dem_m, tram_mua, d_mua_m, tram_trieu, d_trieu_m
FROM segment_station
"""
SQL_RAIN_RANGE = """SELECT tram, min(ts), max(ts) FROM rain_10min
                     WHERE mua_10phut_mm IS NOT NULL GROUP BY tram"""
SQL_RAIN_RECENT = """SELECT tram, ts, mua_10phut_mm FROM rain_10min
                     WHERE ts > %s AND ts <= %s AND mua_10phut_mm IS NOT NULL"""
SQL_TIDE = """SELECT tram, ngay, dinh_trieu_m, chan_trieu_m, muc_bao_dong, nghi_van
              FROM tide_daily
              WHERE ngay <= %s AND ngay > %s AND dinh_trieu_m IS NOT NULL"""
SQL_UPSERT = """INSERT INTO road_segment_risk (segment_id, thoi_diem, risk)
                VALUES (%s, %s, %s)
                ON CONFLICT (segment_id, thoi_diem) DO UPDATE SET risk = EXCLUDED.risk"""


def _fetch(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def load_inputs(conn, thoi_diem: datetime, cfg: ComputeConfig):
    segments = [SegmentInfo(*row) for row in _fetch(conn, SQL_SEGMENTS)]
    ranges = {station: (start, end) for station, start, end in _fetch(conn, SQL_RAIN_RANGE)}
    rain: dict[str, dict[datetime, RainReading]] = {station: {} for station in ranges}
    for station, ts, mm in _fetch(conn, SQL_RAIN_RECENT,
                                  (thoi_diem - timedelta(hours=2), thoi_diem)):
        rain.setdefault(station, {})[ts] = RainReading(ts, float(mm))
    rain_series = {station: list(readings.values()) for station, readings in rain.items()}

    tide_series: dict[str, list[TideReading]] = {}
    tide_cfg = cfg.risk_rules["tide_adjustment"]
    if tide_cfg["bump_enabled"] or tide_cfg["floor_enabled"]:
        since = thoi_diem.date() - timedelta(days=cfg.tide_lookback_days)
        for station, day, peak, trough, level, suspect in _fetch(
                conn, SQL_TIDE, (thoi_diem.date(), since)):
            tide_series.setdefault(station, []).append(TideReading(
                day, float(peak), None if trough is None else float(trough),
                int(level or 0), bool(suspect)))
    return segments, rain_series, tide_series, ranges


def write_risks(conn, rows) -> None:
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(SQL_UPSERT, rows)
    conn.commit()


def floor_to_10min(dt: datetime) -> datetime:
    return dt.replace(minute=dt.minute - dt.minute % 10, second=0, microsecond=0)


def run(conn, thoi_diem: datetime, cfg: ComputeConfig | None = None) -> ComputeStats:
    cfg = cfg or ComputeConfig()
    thoi_diem = floor_to_10min(thoi_diem)
    segments, rain_series, tide_series, rain_ranges = load_inputs(conn, thoi_diem, cfg)
    rows, stats = compute_segment_risks(
        segments, rain_series, tide_series, thoi_diem, cfg, rain_ranges)
    write_risks(conn, rows)
    logger.info("compute %s: %s", thoi_diem.isoformat(), stats)
    return stats
