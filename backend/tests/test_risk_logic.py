import json

import pytest

from app.risk.logic import depression_class, flood_probability, load_risk_config


@pytest.mark.parametrize(("rel_m", "expected"), [
    (-1.770001, "deep"), (-1.77, "deep"), (-1.769999, "moderate"),
    (-1.18, "moderate"), (-1.179999, "normal"), (0.0, "normal"), (None, "normal"),
])
def test_relative_elevation_class_boundaries_and_null(rel_m, expected):
    assert depression_class(rel_m) == expected


@pytest.mark.parametrize(("rel_m", "rain_mm", "expected"), [
    (0.0, 10.0, 0.0), (0.0, 30.0, 0.05), (0.0, 50.0, 0.20),
    (-1.5, 10.0, 0.05), (-1.5, 30.0, 0.30), (-1.5, 50.0, 0.60),
    (-2.0, 10.0, 0.10), (-2.0, 30.0, 0.50), (-2.0, 50.0, 0.90),
    (None, 10.0, 0.0),
])
def test_each_cell_of_configured_risk_matrix(rel_m, rain_mm, expected):
    assert flood_probability(rel_m, rain_mm) == expected


def test_no_configured_probability_cell_is_exactly_point_seven():
    rules = load_risk_config()
    assert all(value != 0.7 for row in rules["risk_matrix"].values() for value in row)
    assert all(value != 0.7 for row in rules["hand_alert_floor"]["by_alert_and_rain_class"] for value in row)


def test_invalid_config_rejects_probability_cell_point_seven(tmp_path):
    rules = load_risk_config()
    rules["risk_matrix"]["deep"][1] = 0.7
    path = tmp_path / "risk_config.json"
    path.write_text(json.dumps(rules), encoding="utf-8")
    with pytest.raises(ValueError, match="0.7"):
        load_risk_config(path)
