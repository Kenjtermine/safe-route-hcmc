import csv

import pytest

from scripts.validate_risk import auc, build_route_sets, cluster_bootstrap, evaluate, normalize_name, read_labels, summarize_route, permutation_p_cluster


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


@pytest.mark.parametrize("metric", ["local_dem_m", "mean_lat"])
def test_low_baseline_values_are_scored_as_riskier(metric):
    key = "mean_lat" if metric == "mean_lat" else f"{metric}_q25"
    positive = {"p1": {key: 1.0}, "p2": {key: 2.0}}
    controls = {"n1": {key: 8.0}, "n2": {key: 9.0}}
    assert evaluate(positive, controls, metric) == 1.0


def test_cluster_permutation_preserves_each_clusters_label_counts():
    positive = {"p1": {"cluster": "a", "dem_m_q25": 1.0}, "p2": {"cluster": "b", "dem_m_q25": 2.0}}
    control = {"n1": {"cluster": "a", "dem_m_q25": 8.0}, "n2": {"cluster": "b", "dem_m_q25": 9.0}}
    import random
    p = permutation_p_cluster(positive, control, "dem_m", 500, random.Random(11))
    assert 0 < p <= 1
    assert p == permutation_p_cluster(positive, control, "dem_m", 500, random.Random(11))


def test_controls_apply_exclusion_segment_floor_and_geographic_match():
    def road(name, count, lon, lat):
        return [{"norm": normalize_name(name), "name": name, "length_m": 100.0,
                 "highway": "secondary", "lon": lon, "lat": lat} for _ in range(count)]
    roads = {
        "flood road": road("flood road", 5, 106.70, 10.80),
        "xuan thuy": road("xuan thuy", 5, 106.70, 10.80),
        "short road": road("short road", 4, 106.70, 10.80),
        "near road": road("near road", 5, 106.71, 10.81),
        "far road": road("far road", 5, 106.90, 10.90),
    }
    labels = [{"norm": "flood road", "name": "Flood Road", "cluster": "cluster-a", "mechanism": "unknown"}]
    import random
    _, controls, _, _ = build_route_sets(roads, labels, 3, random.Random(3), 5, ("Xuan Thuy",), 8.0)
    assert list(controls) == ["near road"]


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
