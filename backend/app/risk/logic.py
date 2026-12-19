"""Pure risk rules driven by backend/app/risk/risk_config.json."""
from __future__ import annotations

import json
from pathlib import Path


CONFIG_PATH = Path(__file__).with_name("risk_config.json")


def load_risk_config(path: str | Path = CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        config = json.load(f)
    deep = config["depression_thresholds_m"]["deep_lte"]
    moderate = config["depression_thresholds_m"]["moderate_lte"]
    if deep >= moderate:
        raise ValueError("deep_lte must be less than moderate_lte")
    matrix = config["risk_matrix"]
    expected = ("normal", "moderate", "deep")
    if tuple(matrix) != expected or any(len(matrix[row]) != 3 for row in expected):
        raise ValueError("risk_matrix must have normal/moderate/deep rows and three rain columns")
    for row in matrix.values():
        if any(not isinstance(value, (int, float)) or not 0 <= value <= 1 for value in row):
            raise ValueError("risk probabilities must be between 0 and 1")
        if any(value == 0.7 for value in row):
            raise ValueError("risk_matrix must not contain a cell equal to 0.7")
    floor = config["hand_alert_floor"]["by_alert_and_rain_class"]
    if len(floor) != 4 or any(len(row) != 3 for row in floor):
        raise ValueError("hand alert floor must have four alert rows and three rain columns")
    if any(value == 0.7 for row in floor for value in row):
        raise ValueError("hand alert floor must not contain a cell equal to 0.7")
    return config


def alert_level(water_level: float, alert_level_1: float, alert_level_2: float, alert_level_3: float) -> int:
    if water_level >= alert_level_3: return 3
    if water_level >= alert_level_2: return 2
    if water_level >= alert_level_1: return 1
    return 0


def rain_class(rain_mm: float, config: dict | None = None) -> int:
    config = config or load_risk_config()
    thresholds = config["rain_thresholds_mm"]
    if rain_mm < thresholds["moderate_from"]: return 0
    if rain_mm < thresholds["heavy_from"]: return 1
    return 2


def depression_class(rel_m: float | None, config: dict | None = None) -> str:
    """Map relative elevation to deep/moderate/normal; NULL is normal."""
    config = config or load_risk_config()
    if rel_m is None:
        return "normal"
    thresholds = config["depression_thresholds_m"]
    if rel_m <= thresholds["deep_lte"]:
        return "deep"
    if rel_m <= thresholds["moderate_lte"]:
        return "moderate"
    return "normal"


def flood_probability(
    rel_m: float | None,
    rain_mm: float,
    alert: int = 0,
    hand_m: float | None = None,
    config: dict | None = None,
) -> float:
    config = config or load_risk_config()
    rain_idx = rain_class(rain_mm, config)
    row = depression_class(rel_m, config)
    base = float(config["risk_matrix"][row][rain_idx])

    hand_floor = config["hand_alert_floor"]
    if hand_floor["enabled"] and hand_m is not None and hand_m <= hand_floor["max_hand_m"]:
        if not isinstance(alert, int) or isinstance(alert, bool) or not 0 <= alert <= 3:
            raise ValueError("alert must be an integer from 0 to 3 when HAND floor is active")
        base = max(base, float(hand_floor["by_alert_and_rain_class"][alert][rain_idx]))
    return base


def decay_factor(dist_meters: float) -> float:
    """Distance confidence: 1 through 5 km, then decreases to a 0.2 floor."""
    if dist_meters < 0:
        raise ValueError("dist_meters must be nonnegative")
    if dist_meters <= 5000:
        return 1.0
    return max(0.2, 5000.0 / dist_meters)
