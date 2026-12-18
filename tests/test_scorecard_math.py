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


# ---------------------------------------------------------------- phase 3: PIP trigger and result rules
from services.scorecard_math import months_consecutive, pip_result, pip_trigger  # noqa: E402


def _h(month, status, total, target):
    return {"month": month, "status": status, "total": total, "target": target}


def test_pip_low_total_two_months():
    hist = [_h("2026-06", "red", 50, 70), _h("2026-05", "red", 60, 70)]
    r = pip_trigger(hist, D)
    assert r["rule"] == "low_total" and r["months"] == ["2026-06", "2026-05"]
    assert r["values"] == [50, 60]


def test_pip_needs_consecutive():
    assert pip_trigger([_h("2026-06", "red", 50, 70), _h("2026-04", "red", 50, 70)], D) is None


def test_pip_insufficient_breaks():
    assert pip_trigger([_h("2026-06", "red", 50, 70), _h("2026-05", "insufficient", 20, 20)], D) is None


def test_pip_excluded_breaks():
    assert pip_trigger([_h("2026-06", "red", 50, 70), _h("2026-05", "excluded", 20, 20)], D) is None


def test_pip_low_target_three_months():
    hist = [_h("2026-06", "yellow", 70, 50), _h("2026-05", "yellow", 70, 55), _h("2026-04", "yellow", 70, 40)]
    r = pip_trigger(hist, D)
    assert r["rule"] == "low_target" and r["months"] == ["2026-06", "2026-05", "2026-04"]
    assert r["values"] == [50, 55, 40]


def test_pip_target_none_never_counts():
    hist = [_h("2026-06", "yellow", 70, 50), _h("2026-05", "yellow", 70, None), _h("2026-04", "yellow", 70, 40)]
    assert pip_trigger(hist, D) is None


def test_pip_low_total_checked_first():
    hist = [_h("2026-06", "red", 50, 50), _h("2026-05", "red", 50, 50), _h("2026-04", "red", 50, 50)]
    assert pip_trigger(hist, D)["rule"] == "low_total"


def test_pip_year_boundary():
    assert months_consecutive(["2027-01", "2026-12"])
    assert months_consecutive(["2026-02", "2026-01", "2025-12"])
    assert not months_consecutive(["2027-01", "2026-11"])
    assert pip_trigger([_h("2027-01", "red", 50, 70), _h("2026-12", "red", 50, 70)], D)["rule"] == "low_total"


def test_pip_result():
    assert pip_result({"total": 66, "target": 61}, {"min_total": 65, "min_target": 60}) == "passed"
    assert pip_result({"total": 66, "target": 61, "status": "green"}, {"min_total": 65, "min_target": 60}) == "passed"
    assert pip_result({"total": 66, "target": 59}, {"min_total": 65, "min_target": 60}) == "failed"
    assert pip_result({"total": 65, "target": 60}, {"min_total": 65, "min_target": 60}) == "passed"


def test_pip_result_thin_data_gives_no_suggestion():
    """Missing numbers or a thin live month never suggest 'failed' (anti-goal: thin data must say so)."""
    g = {"min_total": 65, "min_target": 60}
    assert pip_result({"total": None, "target": 61}, g) is None
    assert pip_result({"total": 66, "target": None}, g) is None
    assert pip_result({"total": 40, "target": 10, "status": "insufficient"}, g) is None
    assert pip_result({"total": 40, "target": 10, "status": "excluded"}, g) is None
    assert pip_result({"total": 40, "target": 10, "status": "red"}, g) == "failed"


# ---------------------------------------------------------------- medical reps (instruction 8)
from services.scorecard_math import MEDICAL_PILLARS  # noqa: E402
from services.doctor_kpis import needed_visits, rate, working_days  # noqa: E402


def test_medical_card_weights_and_no_gate():
    s = dict(D)
    raw = {"coverage": 80.0, "frequency": 60.0, "adherence": 100.0, "quality": 50.0, "objectives": 100.0,
           "dv": 70.0, "location": 100.0, "ontime": 50.0, "collection": 10.0}
    c = score_card(raw, 1.5, s, medical=True)
    assert set(c["pillars"]) == set(MEDICAL_PILLARS)
    assert c["pillars"]["field"]["score"] == 80.0  # 80*.4 + 60*.3 + 100*.3, no multiplier
    assert c["pillars"]["quality"]["score"] == 70.0  # 50*.6 + 100*.4
    assert c["pillars"]["integrity"]["score"] == 80.0  # 100*.6 + 50*.4
    assert c["gate_applied"] is False
    assert c["total"] == 76.0  # (80*40 + 70*25 + 70*15 + 80*20) / 100
    assert c["status"] == "yellow"


def test_medical_card_thin_data_is_insufficient_never_red():
    c = score_card({"coverage": 0.0, "frequency": 0.0, "adherence": 0.0}, 1.0, dict(D), medical=True)
    assert c["weight_present"] == 40.0
    assert c["status"] == "insufficient"


def test_medical_weights_validated():
    s = dict(D)
    assert validate(s) == []
    s["mw_quality"] = 30.0
    assert any("المندوب العلمي" in e for e in validate(s))
    s = dict(D, msw_location=50.0)
    assert any("المندوب العلمي" in e for e in validate(s))


def test_medical_pip_result_uses_total_only():
    goals = {"min_total": 65, "min_target": 60}
    assert pip_result({"kind": "medical", "total": 70, "target": None, "status": "yellow"}, goals) == "passed"
    assert pip_result({"kind": "medical", "total": 50, "target": None, "status": "red"}, goals) == "failed"
    assert pip_result({"kind": "medical", "total": 50, "status": "insufficient"}, goals) is None
    assert pip_result({"total": 70, "target": None, "status": "yellow"}, goals) is None  # a sales rep still needs the target


def test_needed_visits_and_working_days():
    assert needed_visits(3, 1.0) == 3
    assert needed_visits(3, 0.5) == 2
    assert needed_visits(1, 0.1) == 1
    assert needed_visits(2, 0.0) == 1
    assert working_days(date(2026, 12, 1), date(2026, 12, 7)) == 6  # one Friday (4 Dec)
    assert rate(1, 3) == {"num": 1, "den": 3, "pct": 33.3}
    assert rate(0, 0)["pct"] is None
