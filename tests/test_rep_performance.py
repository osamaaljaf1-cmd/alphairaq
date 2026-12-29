from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from services import rep_performance as rp
from services.rep_performance_tips import tips_for

TODAY = date(2026, 12, 29)  # a Tuesday


def test_week_starts_saturday():
    assert rp.parse_period("week", None, None, TODAY) == (date(2026, 12, 26), date(2027, 1, 1))
    assert rp.parse_period("week", "2026-12-26", None, TODAY) == (date(2026, 12, 26), date(2027, 1, 1))
    assert rp.parse_period("week", "2027-01-01", None, TODAY) == (date(2026, 12, 26), date(2027, 1, 1))


def test_month_and_day():
    assert rp.parse_period("month", "2026-12-10", None, TODAY) == (date(2026, 12, 1), date(2026, 12, 31))
    assert rp.parse_period("day", "2026-12-28", None, TODAY) == (date(2026, 12, 28), date(2026, 12, 28))


def test_range_cap_and_order():
    assert rp.parse_period("range", "2026-11-01", "2027-01-01", TODAY)[1] == date(2027, 1, 1)
    with pytest.raises(HTTPException) as e:
        rp.parse_period("range", "2026-11-01", "2027-01-02", TODAY)
    assert e.value.status_code == 422
    with pytest.raises(HTTPException):
        rp.parse_period("range", "2026-12-10", "2026-12-01", TODAY)


def test_day_kinds_marks_friday_holiday_leave():
    k = rp.day_kinds(date(2026, 12, 24), date(2026, 12, 27), {date(2026, 12, 26): "عيد", date(2026, 12, 27): "عيد"}, [date(2026, 12, 27)])
    assert k == {date(2026, 12, 24): "work", date(2026, 12, 25): "friday", date(2026, 12, 26): "holiday", date(2026, 12, 27): "leave"}


def test_due_once_takes_max_per_customer():
    assert rp.due_once([("a", 100), ("a", 80), ("b", 50)]) == 150
    assert rp.due_once([]) == 0


def test_status_and_weighted():
    assert rp.status_of(None) == "none"
    assert rp.status_of(80) == "green" and rp.status_of(65) == "yellow" and rp.status_of(64.9) == "red"
    assert rp.weighted({"a": 100, "b": None, "c": 50}, {"a": 25, "b": 25, "c": 25}) == 75.0
    assert rp.weighted({"a": None}, {"a": 25}) is None


def test_after_10pm_and_3min_gap():
    b = timezone(timedelta(hours=3))
    t = [datetime(2026, 12, 28, 21, 58, tzinfo=b), datetime(2026, 12, 28, 22, 0, tzinfo=b), datetime(2026, 12, 28, 22, 30, tzinfo=b)]
    f = rp.visit_time_flags(t)
    assert f[0] == set()
    assert f[1] == {"gap", "late"}
    assert f[2] == {"late"}


def test_parse_sections():
    assert rp.parse_sections(None) == list(rp.SECTIONS)
    assert rp.parse_sections("score,plan,bogus") == ["score", "plan"]
    with pytest.raises(HTTPException):
        rp.parse_sections("bogus")


def test_tips_brief_examples():
    assert "28/12" in tips_for("plan", {"planned": 10, "kept": 4, "low_days": ["2026-12-28"]}, {})[0]
    assert tips_for("plan", {"planned": 10, "kept": 6}, {}) == []
    assert "راجع مرتجع زنك" in tips_for("sales", {"returns_pct": 30, "top_return_product": {"name": "زنك"}}, {})[0]
    assert "15% من علامته ضايعة" in tips_for("score", {"dv_sessions": 0, "dv_weight": 15.0}, {})[0]
    assert "اتفق وياه على وقت بداية ثابت" in tips_for("time", {"early_start_days": 2}, {})[0]
    t = tips_for("integrity", {"collection_visits": 10, "collection_no_money": 6}, {"owed": {"top": [{"name": "صيدلية س"}]}})
    assert "صيدلية س" in t[0]
    assert "حطهم أول الخطة الأسبوعية" in tips_for("coverage", {"a_not_visited_count": 1, "a_not_visited": ["ص"]}, {})[0]
