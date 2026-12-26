from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services import visit_outcomes as vo


def req(**kw):
    base = dict(outcome=None, no_order_reason=None, no_order_note=None, competitor_product=None, competitor_price=None,
                collection_kind=None, unplanned_reason=None, unplanned_note=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_outcome_required():
    with pytest.raises(vo.OutcomeError):
        vo.clean(req(), True)
    with pytest.raises(vo.OutcomeError):
        vo.clean(req(outcome="nope"), True)


def test_order_needs_no_reason():
    out = vo.clean(req(outcome="order", no_order_reason="price"), True)
    assert out["outcome"] == "order" and out["no_order_reason"] is None


def test_no_order_needs_reason_and_other_needs_text():
    with pytest.raises(vo.OutcomeError):
        vo.clean(req(outcome="refused"), True)
    with pytest.raises(vo.OutcomeError):
        vo.clean(req(outcome="refused", no_order_reason="other", no_order_note="  "), True)
    out = vo.clean(req(outcome="refused", no_order_reason="other", no_order_note=" ما عنده   ميزانية "), True)
    assert out["no_order_note"] == "ما عنده ميزانية"


def test_competitor_optional_fields():
    out = vo.clean(req(outcome="follow_up", no_order_reason="competitor", competitor_product="بنادول", competitor_price=2500), True)
    assert out["competitor_product"] == "بنادول" and out["competitor_price"] == 2500.0
    out = vo.clean(req(outcome="follow_up", no_order_reason="competitor"), True)
    assert out["competitor_product"] is None
    # only kept for the competitor reason
    out = vo.clean(req(outcome="follow_up", no_order_reason="price", competitor_product="x"), True)
    assert out["competitor_product"] is None


def test_collection_kind_required_with_collection():
    with pytest.raises(vo.OutcomeError):
        vo.clean(req(outcome="collection", no_order_reason="old_debts"), True)
    out = vo.clean(req(outcome="order_collection", collection_kind="partial"), True)
    assert out["collection_kind"] == "partial"
    assert vo.needs_promise("order_collection", "partial")
    assert not vo.needs_promise("collection", "full")
    assert vo.needs_promise("payment_promise", None)


def test_unplanned_reason_only_when_not_planned():
    with pytest.raises(vo.OutcomeError):
        vo.clean(req(outcome="order"), False)
    assert vo.clean(req(outcome="order", unplanned_reason="on_my_way"), False)["unplanned_reason"] == "on_my_way"
    assert vo.clean(req(outcome="order", unplanned_reason="on_my_way"), True)["unplanned_reason"] is None
    assert vo.clean(req(outcome="order"), None)["unplanned_reason"] is None


def test_visit_type_mapping_covers_every_outcome():
    assert set(vo.VISIT_TYPE) == set(vo.OUTCOMES)
    assert vo.VISIT_TYPE["order_collection"] == "new_order"
    assert vo.VISIT_TYPE["payment_promise"] == "debt_follow_up"
    assert vo.VISIT_TYPE["owner_absent"] == "follow_up"


def test_duration():
    t = datetime(2026, 12, 27, 9, 0, tzinfo=timezone.utc)
    assert vo.duration(t, t + timedelta(seconds=90)) == 90
    assert vo.duration(None, t) is None
    assert vo.duration(t, t - timedelta(seconds=5)) is None
    assert vo.duration(t, t + timedelta(hours=13)) is None
