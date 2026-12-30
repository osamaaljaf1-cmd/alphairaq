from datetime import date

from services.leave_days import is_working, next_working_days, non_working_between, working_days_between


def test_next_working_days_skips_friday():
    # 2027-01-08 is a Friday
    assert next_working_days(date(2027, 1, 6), 3, set()) == [date(2027, 1, 7), date(2027, 1, 9), date(2027, 1, 10)]


def test_next_working_days_skips_holidays_too():
    assert next_working_days(date(2027, 1, 6), 3, {date(2027, 1, 9)}) == [date(2027, 1, 7), date(2027, 1, 10), date(2027, 1, 11)]


def test_working_days_between_leaves_out_friday_and_off_days():
    assert working_days_between(date(2027, 1, 6), date(2027, 1, 9), set()) == [date(2027, 1, 6), date(2027, 1, 7), date(2027, 1, 9)]
    assert working_days_between(date(2027, 1, 6), date(2027, 1, 9), {date(2027, 1, 7)}) == [date(2027, 1, 6), date(2027, 1, 9)]
    assert working_days_between(date(2027, 1, 9), date(2027, 1, 6), set()) == []


def test_is_working():
    assert is_working(date(2027, 1, 7), set())
    assert not is_working(date(2027, 1, 8), set())  # Friday
    assert not is_working(date(2027, 1, 7), {date(2027, 1, 7)})


def test_non_working_between_is_fridays_and_off_days():
    # 2026-12-18 and 2026-12-25 are Fridays; the 20th stands for a holiday or a leave day
    got = non_working_between(date(2026, 12, 17), date(2026, 12, 26), {date(2026, 12, 20)})
    assert got == {date(2026, 12, 18), date(2026, 12, 20), date(2026, 12, 25)}
    assert non_working_between(date(2026, 12, 26), date(2026, 12, 17), {date(2026, 12, 20)}) == set()
