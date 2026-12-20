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
    assert all(value <= 0.7 and value != 0.7 for value in rules["tide_adjustment"]["floor_by_alert"])


@pytest.mark.parametrize("bad_floor", [0.7, 0.71, 1.0])
def test_invalid_config_rejects_tide_floor_outside_allowed_values(tmp_path, bad_floor):
    rules = load_risk_config()
    rules["tide_adjustment"]["floor_by_alert"][2] = bad_floor
    path = tmp_path / "risk_config.json"
    path.write_text(json.dumps(rules), encoding="utf-8")
    with pytest.raises(ValueError, match="tide floors"):
        load_risk_config(path)


def tide_config(**updates):
    rules = load_risk_config()
    rules["tide_adjustment"].update(updates)
    return rules


def test_alert_zero_does_not_change_risk():
    rules = tide_config()
    base = flood_probability(0.0, 0.0, config=rules)
    adjusted = flood_probability(0.0, 0.0, alert=0, config=rules, tide_exposed=True)
    assert adjusted == base == 0.0


@pytest.mark.parametrize("alert", [0, 1, 2, 3])
def test_unexposed_segment_does_not_change_for_any_tide_alert(alert):
    rules = tide_config()
    base = flood_probability(-1.5, 30.0, config=rules)
    adjusted = flood_probability(-1.5, 30.0, alert=alert, config=rules, tide_exposed=False)
    assert adjusted == base


@pytest.mark.parametrize(("alert", "rain_mm", "rel_m", "expected"), [
    (3, 0.0, 0.0, 0.05),     # alert III + dry: normal -> moderate
    (2, 20.0, 0.0, 0.30),    # alert II + moderate rain: normal -> moderate
    (2, 0.0, 0.0, 0.0),      # below min_rain_class: no bump
    (3, 60.0, -1.5, 0.90),   # moderate -> deep at the heavy rain matrix cell
])
def test_each_bump_rule_and_one_class_limit(alert, rain_mm, rel_m, expected):
    rules = tide_config(floor_enabled=False)
    assert flood_probability(rel_m, rain_mm, alert=alert, config=rules,
                             tide_exposed=True) == expected


@pytest.mark.parametrize(("alert", "expected"), [(0, 0.0), (1, 0.0), (2, 0.2), (3, 0.5)])
def test_tide_floor_for_each_alert_level(alert, expected):
    rules = tide_config(bump_enabled=False)
    assert flood_probability(0.0, 0.0, alert=alert, config=rules,
                             tide_exposed=True) == expected


def test_tide_floor_is_applied_after_matrix_and_cannot_lower_it():
    rules = tide_config()
    assert flood_probability(-2.0, 60.0, alert=3, config=rules,
                             tide_exposed=True) == 0.9
