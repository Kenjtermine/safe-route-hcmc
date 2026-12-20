from datetime import datetime, timedelta

import pytest

from app.risk.compute import (
    ComputeConfig, RainReading, SegmentInfo, TideReading, compute_segment_risks,
    effective_rain, latest_asof, latest_tide, write_risks,
)
from app.risk.logic import load_risk_config

T = datetime(2023, 10, 15, 12, 0)


def seg(sid=1, rel=-2.0, hand=0.0, dem=2.0, rd=1000.0, rs="R1", ts="T1"):
    return SegmentInfo(sid, rel, hand, dem, rs, rd, ts, 1000.0)


def tide(alert=0, day=None, suspect=False):
    return {"T1": [TideReading(day or T.date(), 1.6, 0.2, alert, suspect)]}


def rain(mm=60.0):
    """Six 10-minute values summing to mm in the latest hour."""
    return {"R1": [RainReading(T - timedelta(minutes=10 * i), mm / 6) for i in range(6)]}


def risk_of(segments, rain_s, tide_s=None, cfg=None, rain_ranges=None):
    return compute_segment_risks(segments, rain_s, tide_s or {}, T, cfg, rain_ranges)


def test_deep_depression_heavy_rain_uses_configured_probability():
    rows, stats = risk_of([seg(rel=-2.0)], rain(60))
    assert rows == [(1, T, 0.9)] and stats.computed == 1


def test_rain_2h_is_scaled_to_1h_threshold():
    readings = [RainReading(T - timedelta(minutes=10 * i), 5.0) for i in range(6)]
    readings += [RainReading(T - timedelta(minutes=70), 20.0),
                 RainReading(T - timedelta(minutes=80), 20.0)]
    mm, stale = effective_rain(readings, T, ComputeConfig())
    assert mm == pytest.approx(50.0) and not stale


def test_only_rain_station_distance_decay_is_applied():
    rows, _ = risk_of([seg(rel=-2.0, rd=10000.0, ts=None)], rain(60))
    assert rows[0][2] == pytest.approx(0.45)


def test_null_rel_m_is_normal_and_counted():
    rows, stats = risk_of([seg(rel=None)], rain(60))
    assert rows[0][2] == pytest.approx(0.2)
    assert stats.rel_m_null_as_normal == 1


def test_tide_adjustment_is_off_when_both_switches_are_disabled():
    segment = seg(rel=0.0, hand=0.0, dem=2.0)
    rules = load_risk_config()
    rules["tide_adjustment"]["bump_enabled"] = False
    rules["tide_adjustment"]["floor_enabled"] = False
    off, _ = risk_of([segment], rain(0), tide(alert=3), ComputeConfig(risk_rules=rules))
    on, _ = risk_of([segment], rain(0), tide(alert=3))
    assert off[0][2] == 0.0
    assert on[0][2] == pytest.approx(0.5)


def test_tide_alert_3_dry_weather_only_changes_exposed_segments():
    rules = load_risk_config()
    rules["tide_adjustment"]["floor_enabled"] = False
    segments = [seg(1, rel=0.0, hand=0.0, dem=2.0),
                seg(2, rel=0.0, hand=0.1, dem=2.0),
                seg(3, rel=0.0, hand=0.0, dem=3.1),
                seg(4, rel=0.0, hand=None, dem=2.0),
                seg(5, rel=0.0, hand=0.0, dem=None)]
    rows, _ = risk_of(segments, rain(0), tide(alert=3), ComputeConfig(risk_rules=rules))
    assert [row[2] for row in rows] == [0.05, 0.0, 0.0, 0.0, 0.0]


def test_no_rain_records_in_recent_window_means_zero_not_previous_event():
    old = T - timedelta(hours=5)
    readings = [RainReading(old, 80.0)]
    value, stale = effective_rain(readings, T, ComputeConfig(), (old, T))
    assert value == 0.0 and not stale


def test_empty_recent_window_inside_station_coverage_means_zero():
    value = effective_rain([], T, ComputeConfig(), (T - timedelta(days=2), T + timedelta(days=1)))
    assert value == (0.0, False)


@pytest.mark.parametrize("at", [T - timedelta(seconds=1), T + timedelta(seconds=1)])
def test_rain_timestamp_outside_station_data_range_is_missing(at):
    readings = [RainReading(T, 10.0)]
    assert effective_rain(readings, at, ComputeConfig(), (T, T)) is None


def test_latest_tide_ignores_future_and_suspect_data():
    assert latest_tide([TideReading(T.date() + timedelta(days=1), 2.0, 0.2, 3, False)], T, ComputeConfig()) is None
    assert latest_tide([TideReading(T.date(), 1.6, 0.2, 3, True)], T, ComputeConfig()) is None


def test_latest_asof_ignores_future_rain_readings():
    readings = [RainReading(T + timedelta(hours=1), 99.0), RainReading(T - timedelta(hours=1), 5.0)]
    assert latest_asof(readings, T).mm == 5.0


def test_missing_rain_station_data_is_counted_and_not_written():
    rows, stats = risk_of([seg()], {})
    assert rows == []
    assert stats.skipped_no_data == 1


def test_missing_rain_station_is_counted():
    rows, stats = risk_of([seg(rs=None)], rain(60))
    assert rows == [] and stats.skipped_no_station == 1


class FakeCursor:
    def __init__(self, log): self.log = log
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def executemany(self, sql, rows): self.log.append((sql, list(rows)))


class FakeConn:
    def __init__(self): self.log, self.commits = [], 0
    def cursor(self): return FakeCursor(self.log)
    def commit(self): self.commits += 1


def test_write_risks_is_upsert_in_one_transaction():
    conn = FakeConn()
    write_risks(conn, [(1, T, 0.5)])
    sql, rows = conn.log[0]
    assert "ON CONFLICT (segment_id, thoi_diem) DO UPDATE" in sql
    assert rows == [(1, T, 0.5)] and conn.commits == 1


def test_write_risks_empty_does_nothing():
    conn = FakeConn()
    write_risks(conn, [])
    assert conn.log == [] and conn.commits == 0
