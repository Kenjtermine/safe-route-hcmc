import csv

import pytest

from scripts.validate_risk import auc, cluster_bootstrap, normalize_name, read_labels, summarize_route


def test_normalize_name_strips_prefix_spaces_case_and_accents():
    assert normalize_name("  ĐƯỜNG   Kha Vạn Cân ") == normalize_name("kha van can")


def test_grouping_segments_by_normalized_name_and_route_summary():
    segments = [
        {"norm": normalize_name("Đường Kha Vạn Cân"), "length_m": 100, "highway": "primary", "dem_m": 3.0, "hand_m": 1.0, "rel_m": -2.0},
        {"norm": normalize_name("Kha Vạn Cân"), "length_m": 150, "highway": "primary", "dem_m": 5.0, "hand_m": 2.0, "rel_m": 0.0},
        {"norm": normalize_name("Kha Vạn Cân"), "length_m": 100, "highway": "primary", "dem_m": 7.0, "hand_m": 3.0, "rel_m": 1.0},
    ]
    route = summarize_route(segments, {m: {10: 4.0} for m in ("dem_m", "hand_m", "rel_m")})
    assert route["n_segments"] == 3
    assert route["length_m"] == 350
    assert route["dem_m_q25"] == 4.0
    assert route["dem_m_below_q10"] == pytest.approx(1 / 3)


def test_auc_known_order_and_ties():
    assert auc([3, 4], [1, 2]) == 1.0
    assert auc([1, 2], [3, 4]) == 0.0
    assert auc([1], [1]) == 0.5


@pytest.mark.parametrize("metric", ["dem_m", "hand_m", "rel_m"])
def test_low_values_are_riskier_for_all_terrain_metrics(metric):
    # Positive streets have lower indicator values; scoring negated values must yield AUC=1.
    positives = [{f"{metric}_q25": 1.0}, {f"{metric}_q25": 2.0}]
    controls = [{f"{metric}_q25": 8.0}, {f"{metric}_q25": 9.0}]
    from scripts.validate_risk import auc
    assert auc([-r[f"{metric}_q25"] for r in positives],
               [-r[f"{metric}_q25"] for r in controls]) == 1.0


def test_cluster_bootstrap_is_repeatable_with_seed():
    pos = {"a": {"cluster": "c1", "dem_m_q25": 1}, "b": {"cluster": "c2", "dem_m_q25": 2}}
    neg = {"x": {"dem_m_q25": 4}, "y": {"dem_m_q25": 5}}
    import random
    assert cluster_bootstrap(pos, neg, "dem_m", 100, random.Random(7)) == cluster_bootstrap(pos, neg, "dem_m", 100, random.Random(7))


def test_read_labels_rejects_missing_required_columns(tmp_path):
    path = tmp_path / "labels.csv"
    path.write_text("name,rep_lon\nA,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing required columns"):
        read_labels(path)
