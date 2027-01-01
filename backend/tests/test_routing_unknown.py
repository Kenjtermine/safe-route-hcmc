"""Đoạn unknown (không có dòng rủi ro tại snapshot) và low_confidence. Không cần DB."""
import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.api.schemas import RiskSegment, RouteOption, RouteResponse
from app.explain.engine import RISKY_PROB
from app.main import app
from app.routing.service import (LOW_CONF_M, R_UNKNOWN, _summarize, has_unknown_segments, is_low_confidence,
                                 recommend_unless_unknown, unknown_length_km)


def seg(gid, length_m, risk, d_mua_m=1000.0):
    return {"gid": gid, "name": None, "length_m": length_m, "time_s": length_m / 10,
            "risk": risk, "d_mua_m": d_mua_m,
            "geom": {"type": "LineString", "coordinates": [[106.7 + gid / 1000, 10.8],
                                                           [106.7 + (gid + 1) / 1000, 10.8]]}}


KNOWN_ROUTE = [seg(1, 400, 0.9), seg(2, 600, 0.2), seg(3, 1000, 0.0)]
PARTIAL_ROUTE = [seg(1, 400, 0.9), seg(2, 750, None), seg(3, 600, 0.2), seg(4, 500, None)]


def test_r_unknown_is_conservative_but_below_danger():
    assert 0 < R_UNKNOWN < RISKY_PROB


# ---------- unknown_km ----------
def test_route_without_unknown_segments():
    assert unknown_length_km(KNOWN_ROUTE) == 0.0
    s = _summarize("safest", KNOWN_ROUTE)
    assert s["unknown_km"] == 0.0
    assert s["risky_km"] == 0.4
    assert s["max_risk"] == 0.9
    assert [x["unknown"] for x in s["risk_segments"]] == [False, False]


def test_route_with_some_unknown_segments():
    assert unknown_length_km(PARTIAL_ROUTE) == 1.25
    s = _summarize("safest", PARTIAL_ROUTE)
    assert s["unknown_km"] == 1.25
    # đoạn unknown không vào risky_km, max_risk, risk_segments
    assert s["risky_km"] == 0.4
    assert s["max_risk"] == 0.9
    assert [x["p"] for x in s["risk_segments"]] == [0.9, 0.2]
    assert all(x["unknown"] is False for x in s["risk_segments"])
    assert s["length_km"] == 2.25  # vẫn tính đủ chiều dài tuyến


def test_route_all_unknown_has_zero_max_risk():
    rows = [seg(1, 300, None), seg(2, 200, None)]
    s = _summarize("fastest", rows)
    assert s["unknown_km"] == 0.5
    assert s["max_risk"] == 0.0 and s["risky_km"] == 0.0
    assert s["risk_segments"] == []


def test_unknown_length_handles_missing_length():
    assert unknown_length_km([{"length_m": None, "risk": None}, {"length_m": 250, "risk": None}]) == 0.25


# ---------- low_confidence ----------
def test_low_confidence_when_distance_is_null():
    assert is_low_confidence(None) is True


@pytest.mark.parametrize("d", [LOW_CONF_M + 0.1, 5001, 12000])
def test_low_confidence_when_far_from_station(d):
    assert is_low_confidence(d) is True


@pytest.mark.parametrize("d", [0, 1200.5, LOW_CONF_M])
def test_not_low_confidence_within_threshold(d):
    assert is_low_confidence(d) is False


def test_risk_segments_low_confidence_uses_distance():
    rows = [seg(1, 100, 0.9, d_mua_m=None), seg(2, 100, 0.8, d_mua_m=6000), seg(3, 100, 0.7, d_mua_m=5000)]
    s = _summarize("safest", rows)
    assert [x["low_confidence"] for x in s["risk_segments"]] == [True, True, False]


# ---------- schema giữ trường mới ----------
def test_route_option_keeps_unknown_fields_from_service_dict():
    s = _summarize("safest", PARTIAL_ROUTE)
    s["risk_segments"][0]["unknown"] = True  # cờ True cũng phải giữ được
    opt = RouteOption(**s, explanation="", recommended=False)
    assert opt.unknown_km == 1.25
    assert [x.unknown for x in opt.risk_segments] == [True, False]
    out = RouteResponse(fastest=opt, safest=opt).model_dump(mode="json")
    assert out["safest"]["unknown_km"] == 1.25
    assert [x["unknown"] for x in out["safest"]["risk_segments"]] == [True, False]


def test_new_fields_default_when_absent():
    seg_ = RiskSegment(p=0.3, geometry={"type": "LineString", "coordinates": []})
    assert seg_.unknown is False
    s = _summarize("fastest", KNOWN_ROUTE)
    s.pop("unknown_km")
    assert RouteOption(**s).unknown_km == 0.0


# ---------- recommended ----------
@pytest.mark.parametrize("rec", [True, False])
def test_recommended_unchanged_without_unknown(rec):
    assert recommend_unless_unknown(rec, False) is rec


@pytest.mark.parametrize("rec", [True, False])
def test_not_recommended_with_unknown(rec):
    assert recommend_unless_unknown(rec, True) is False


@pytest.mark.parametrize("length_m, expected", [(0, False), (1, True), (4, True), (None, True)])
def test_has_unknown_uses_unrounded_length(length_m, expected):
    rows = [seg(1, 400, 0.2), {**seg(2, 1, None), "length_m": length_m}]
    assert has_unknown_segments(rows) is expected


@pytest.mark.parametrize("length_m", [1, 4])
def test_short_unknown_shows_zero_km_but_keeps_flag(length_m):
    s = _summarize("safest", [seg(1, 400, 0.2), seg(2, length_m, None)])
    assert s["unknown_km"] == 0.0
    assert s["has_unknown"] is True


def test_zero_risk_is_not_unknown():
    s = _summarize("safest", [seg(1, 400, 0.0), seg(2, 4, 0.0)])
    assert (s["has_unknown"], s["unknown_km"], s["max_risk"]) == (False, 0.0, 0.0)


FAST = [seg(1, 400, 0.9), seg(2, 600, 0.2)]          # max_risk 0.9
SAFE_KNOWN = [seg(5, 700, 0.3), seg(6, 600, 0.1)]    # max_risk 0.3 -> safest_better
SAFE_UNKNOWN = [seg(5, 700, 0.3), seg(6, 600, None)]


def _post_route(monkeypatch, fast_rows, safe_rows) -> dict:
    """Gọi POST /api/route thật (routes.py, explain, response_model), chỉ thay find_routes."""
    f, s = _summarize("fastest", fast_rows), _summarize("safest", safe_rows)
    monkeypatch.setattr(routes, "find_routes", lambda *a, **k: (f, s, None))
    resp = TestClient(app).post("/api/route", json={"origin": [106.75, 10.84], "destination": [106.76, 10.85]})
    assert resp.status_code == 200
    return resp.json()


def test_api_recommended_unchanged_when_no_unknown(monkeypatch):
    out = _post_route(monkeypatch, FAST, SAFE_KNOWN)
    assert (out["fastest"]["unknown_km"], out["safest"]["unknown_km"]) == (0.0, 0.0)
    assert (out["fastest"]["recommended"], out["safest"]["recommended"]) == (False, True)


def test_api_safest_not_recommended_when_unknown(monkeypatch):
    out = _post_route(monkeypatch, FAST, SAFE_UNKNOWN)
    assert out["safest"]["unknown_km"] == 0.6
    assert out["safest"]["recommended"] is False
    assert out["fastest"]["recommended"] is False  # Fastest giữ nguyên logic cũ (not safest_better)
    assert all(x["unknown"] is False for x in out["safest"]["risk_segments"])


def test_api_fastest_not_recommended_when_unknown(monkeypatch):
    # safest_better = False nên logic cũ đề xuất Fastest; Fastest có unknown nên bị bỏ đề xuất
    out = _post_route(monkeypatch, [seg(1, 400, 0.3), seg(2, 600, None)], SAFE_KNOWN)
    assert out["fastest"]["unknown_km"] == 0.6
    assert (out["fastest"]["recommended"], out["safest"]["recommended"]) == (False, False)


@pytest.mark.parametrize("length_m, recommended", [(0, True), (1, False), (4, False)])
def test_api_short_unknown_segment(monkeypatch, length_m, recommended):
    out = _post_route(monkeypatch, FAST, SAFE_KNOWN + [seg(7, length_m, None)])
    assert out["safest"]["unknown_km"] == 0.0
    assert out["safest"]["has_unknown"] is (length_m > 0)
    assert out["safest"]["recommended"] is recommended


def test_api_all_unknown_routes_are_not_recommended(monkeypatch):
    rows = [seg(1, 1, None), seg(2, 3, None)]
    out = _post_route(monkeypatch, rows, rows)
    for kind in ("fastest", "safest"):
        assert (out[kind]["has_unknown"], out[kind]["recommended"]) == (True, False)
