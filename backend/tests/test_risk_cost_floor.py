import pytest

from app.routing.service import effective_risk_for_cost, _validate_risk_floor_for_cost


@pytest.mark.parametrize("value", [0.0, 0.2, 1.0])
def test_risk_floor_for_cost_accepts_probability_range(value):
    assert _validate_risk_floor_for_cost(value) == value


@pytest.mark.parametrize("value", [-0.01, 1.01])
def test_risk_floor_for_cost_rejects_values_outside_probability_range(value):
    with pytest.raises(ValueError):
        _validate_risk_floor_for_cost(value)


@pytest.mark.parametrize("risk, floor, expected", [
    (None, 0.0, 0.5), (0.15, 0.0, 0.15), (0.15, 0.2, 0.0),
    (0.5, 0.2, 0.3), (1.0, 0.2, 0.8),
])
def test_effective_risk_for_cost(risk, floor, expected):
    assert effective_risk_for_cost(risk, floor) == pytest.approx(expected)
