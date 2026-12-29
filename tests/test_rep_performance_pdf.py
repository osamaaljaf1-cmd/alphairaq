from datetime import date, datetime

from services.rep_performance_pdf import file_name, render


def sample(with_tips: bool) -> dict:
    tip = ["سوّي وياه دبل فيزيت، 15% من علامته ضايعة"] if with_tips else []
    days = [{"date": "2026-12-27", "kind": "work", "holiday_name": None, "plan_area": "حي العامل", "planned": 23, "planned_done": 18,
             "adherence_pct": 78.3, "unplanned": 1, "started_at": "17:13", "first_visit": "17:56", "last_visit": "23:16", "hours": 5.33,
             "visits": 2, "due": 12700320.0, "collected": 58000.0, "orders": 0, "other_area": False, "odd": True,
             "odd_reasons": ["زيارة بعد 10 بالليل"],
             "visit_list": [{"n": 1, "time": "17:56", "name": "صيدلية روح الريحان", "visit_type": "متابعة", "collected": 0.0,
                             "distance_m": 0, "flag_labels": [], "doubtful": False}]},
            {"date": "2026-12-25", "kind": "friday", "holiday_name": None}]
    sec = lambda k, label, v, unit, st, data: {"key": k, "label": label, "value": v, "unit": unit, "status": st, "data": data, "tips": tip}  # noqa: E731
    return {"rep": {"id": 5, "name": "علي فائز", "role": "rep"}, "period": {"from": "2026-12-01", "to": "2026-12-31"},
            "order": ["plan", "score", "days"],
            "sections": {"plan": sec("plan", "السايكل بلان", 26.5, "%", "red", {"planned": 223, "planned_done": 58, "backup_done": 1, "unplanned": 1, "accounts": 565, "accounts_visited": 142, "visits": 284}),
                         "score": sec("score", "التقييم", 51.6, "", "red", {"month": "2026-12", "pillars": [{"label": "المبيعات والتحصيل", "weight": 50, "score": 40, "status": "red"}],
                                                                           "proposed": {"total": 55.8, "items": [{"label": "الوقت بالسوق", "weight": 25, "value": 56.8, "status": "red"}]}}),
                         "days": sec("days", "يوم بيوم", None, "", "none", {"rows": days})}}


def test_pdf_starts_with_magic():
    body = render(sample(True), datetime(2026, 12, 29, 18, 0))
    assert body[:4] == b"%PDF" and len(body) > 5000


def test_pdf_without_tips_has_no_tip_heading():
    with_tips = render(sample(True), datetime(2026, 12, 29, 18, 0))
    without = render(sample(False), datetime(2026, 12, 29, 18, 0))
    assert len(without) < len(with_tips)


def test_file_name():
    assert file_name("علي فائز", date(2026, 12, 1), date(2026, 12, 31)) == "أداء-المندوب_علي-فائز_2026-12-01_2026-12-31.pdf"
