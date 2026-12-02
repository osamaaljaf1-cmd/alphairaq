from datetime import date

from services.scorecard_math import DEFAULTS as D, closeable, effective, gps_score, multiplier, returns_score, score_card, shelf_score, validate

ALL = dict(target=100, focus=100, collection=100, reach=100, frequency=100, adherence=100, dv=100, gps=100, shelf=100, returns=100)


def test_full_marks():
    c = score_card(ALL, 1.0, D)
    assert c["total"] == 100 and c["status"] == "green"


def test_missing_focus_reweights_inside_pillar():
    c = score_card({**ALL, "target": 50, "focus": None}, 1.0, D)
    assert c["pillars"]["commercial"]["score"] == 62.5  # (50*60 + 100*20) / 80


def test_gate_caps_sales():
    c = score_card({**ALL, "collection": 70}, 1.0, D)
    assert c["gate_applied"] and c["subs"]["target"]["score"] == 70 and c["subs"]["focus"]["score"] == 70
    assert c["pillars"]["commercial"]["score"] == 70.0


def test_gate_skipped_without_collection_data():
    assert not score_card({**ALL, "collection": None}, 1.0, D)["gate_applied"]


def test_multiplier_then_cap():
    c = score_card({**ALL, "target": 70, "reach": 50}, 1.5, D)
    assert c["subs"]["target"]["score"] == 100 and c["subs"]["reach"]["score"] == 75


def test_insufficient_when_little_weight():
    raw = {k: None for k in ALL} | {"dv": 90}
    c = score_card(raw, 1.0, D)
    assert c["status"] == "insufficient" and c["weight_present"] == 15


def test_status_boundaries():
    for v, st in ((80, "green"), (79.9, "yellow"), (65, "yellow"), (64.9, "red")):
        assert score_card({k: v for k in ALL}, 1.0, D)["status"] == st


def test_small_scores():
    assert gps_score(0, 0) is None and gps_score(3, 4) == 75
    assert shelf_score(15, 100, 30) == 50 and shelf_score(40, 100, 30) == 100 and shelf_score(0, 0, 30) is None
    assert returns_score(1.0, 2.0) == 100 and returns_score(4.0, 2.0) == 0 and returns_score(3.0, 2.0) == 50
    assert returns_score(0, 0) == 100 and returns_score(1, 0) == 0 and returns_score(None, 2) is None


def test_multiplier_weighted_by_accounts():
    assert multiplier({1: "emerging", 2: "mature"}, {1: 30, 2: 10}, D) == 1.375
    assert multiplier({}, {}, D) == 1.0


def test_effective_ignores_company_only_keys():
    e = effective(D, {"w_commercial": 40, "w_field": 35, "green_min": 50})
    assert e["w_commercial"] == 40 and e["green_min"] == 80


def test_validate():
    assert any("100" in m for m in validate({**D, "w_commercial": 49}))
    assert validate(D) == []


def test_closeable_day_three():
    assert not closeable(2026, 11, date(2026, 12, 2), D) and closeable(2026, 11, date(2026, 12, 3), D)
