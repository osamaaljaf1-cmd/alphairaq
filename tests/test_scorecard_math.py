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


# ---------------------------------------------------------------- phase 2: the manager advisor
from services.scorecard_math import advise  # noqa: E402

NONE = dict(target=None, collection=None, bnp_share=None, adherence=None, visits_pct=None, dv_close=None,
            no_result=None, hist_mean=None, hist_adherence=None, a_reach=None, c_reach=None)


def test_advise_credit_by_collection():
    assert advise({**NONE, "target": 95, "collection": 60}, D) == ["credit"]


def test_advise_credit_by_bnp_share():
    assert advise({**NONE, "target": 90, "collection": 90, "bnp_share": 30}, D) == ["credit"]
    assert advise({**NONE, "target": 89, "collection": 10}, D) == []


def test_advise_skill_by_dv():
    m = {**NONE, "adherence": 85, "visits_pct": 90, "target": 50, "dv_close": 50}
    assert advise(m, D) == ["skill"]
    assert advise({**m, "dv_close": 70}, D) == []


def test_advise_skill_by_no_result_without_dv():
    assert advise({**NONE, "adherence": 80, "visits_pct": 80, "target": 69, "no_result": 60}, D) == ["skill"]


def test_advise_will_needs_plan_and_history():
    m = {**NONE, "hist_mean": 80, "hist_adherence": 85, "adherence": 60}
    assert advise(m, D) == ["will"]
    assert advise({**m, "adherence": None}, D) == []
    assert advise({**m, "hist_mean": None}, D) == []
    assert advise({**m, "adherence": 70}, D) == []  # dropped 15, not 20


def test_advise_territory():
    assert advise({**NONE, "a_reach": 40, "c_reach": 70}, D) == ["territory"]
    assert advise({**NONE, "a_reach": 40, "c_reach": 30}, D) == []
    assert advise({**NONE, "a_reach": 60, "c_reach": 90}, D) == []


def test_advise_order_and_none():
    m = {**NONE, "target": 95, "collection": 50, "a_reach": 10, "c_reach": 50}
    assert advise(m, D) == ["credit", "territory"]
    assert advise(NONE, D) == []


def test_adv_keys_company_only():
    assert effective(D, {"adv_skill_dv": 10})["adv_skill_dv"] == 60
    assert any("adv_skill_dv" in e for e in validate({**D, "adv_skill_dv": 150}))
