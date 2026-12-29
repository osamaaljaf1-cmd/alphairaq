from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models.base import Base
from models.order_deliveries import OrderEvents
from services import staging_guard
from services.scorecard_math import DEFAULTS, validate
from services.feature_permissions import FEATURES


def test_defaults_have_new_keys():
    for k, v in {"burst_count": 3.0, "burst_window_s": 300.0, "pw_collect_quality": 25.0, "pw_area": 25.0,
                 "pw_market": 25.0, "pw_followup": 25.0, "market_hours": 6.0}.items():
        assert DEFAULTS[k] == v
    assert validate(dict(DEFAULTS)) == []


def test_validate_rejects_pw_sum():
    s = dict(DEFAULTS, pw_area=15.0)
    assert any("البنود المقترحة" in e for e in validate(s))


def test_validate_rejects_bad_burst_and_hours():
    assert validate(dict(DEFAULTS, burst_count=0.0))
    assert validate(dict(DEFAULTS, burst_window_s=0.0))
    assert validate(dict(DEFAULTS, market_hours=0.0))


def test_features_defaults():
    assert FEATURES["rep_performance_view"]["roles"] == ("admin", "manager")
    assert FEATURES["rep_performance_export"]["roles"] == ("admin", "manager")
    assert FEATURES["rep_performance_all"]["roles"] == ("admin",)


def _count_after_add(monkeypatch, staging: bool) -> int:
    if staging:
        monkeypatch.setenv("STAGING", "1")
    else:
        monkeypatch.delenv("STAGING", raising=False)
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng, tables=[OrderEvents.__table__])
    with Session(eng) as s:
        s.add(OrderEvents(target_user_id="u", kind="leave_requested", order_id=1, message="x"))
        s.commit()
        return s.query(OrderEvents).count()


def test_staging_guard_drops_events(monkeypatch):
    staging_guard.install()
    assert _count_after_add(monkeypatch, staging=True) == 0
    assert _count_after_add(monkeypatch, staging=False) == 1
