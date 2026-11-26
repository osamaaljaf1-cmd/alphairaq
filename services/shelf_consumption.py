"""What a pharmacy sells of each of our products, from the rep's shelf counts and our deliveries.

Between two moments where the shelf is known, consumed = units at the start + units we delivered in
between - units counted at the end; per day = consumed / days. The start is either an earlier count
or, before the first count, our last invoice (its units are taken as the shelf right after it). Each
interval has its own length, so the rate - not the amount - is compared:

- trend: the latest rate against the one before (the pharmacy now sells more or less);
- stock now: the last count + deliveries since - the latest rate x days since;
- need by: the day stock runs out, ``lead_days`` earlier, so the order arrives in time;
- other source: the shelf grew more than our deliveries explain - it bought elsewhere.

A delivery lands on its delivered day (else printed, else created)."""
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.order_items import Order_items
from models.orders import Orders
from models.products import Products
from models.shelf import Shelf_counts
from services.coaching_brief import BAGHDAD, COUNTED_ORDER_STATUSES, _as_utc

LEAD_DAYS = 3
HISTORY_DAYS = 180
MIN_DAYS = 1.0  # shorter intervals say nothing about a rate


def _days(a: datetime, b: datetime) -> float:
    """Calendar days in Baghdad between two moments (the hour of a visit should not move a rate)."""
    return float((b.astimezone(BAGHDAD).date() - a.astimezone(BAGHDAD).date()).days)


async def deliveries(db: AsyncSession, pharmacy_ids: List[int], since: datetime) -> Dict[tuple, list]:
    """(pharmacy, product) -> [(arrived_at, units)] of our counted orders since ``since``."""
    arrived = func.coalesce(Orders.delivered_at, Orders.printed_at, Orders.created_at)
    out: Dict[tuple, list] = {}
    for pid, product, qty, gift, at in (await db.execute(
        select(Orders.pharmacy_id, Order_items.product_id, Order_items.quantity, Order_items.gift_qty, arrived)
        .join(Orders, Orders.id == Order_items.order_id)
        .where(Orders.pharmacy_id.in_(pharmacy_ids or [-1]), Orders.status.in_(COUNTED_ORDER_STATUSES), arrived >= since)
    )).all():
        at = _as_utc(at)
        if at is not None:
            out.setdefault((pid, product), []).append((at, float(qty or 0) + float(gift or 0)))
    return out


def _product_consumption(counts: list, dels: list, now: datetime, today: date, lead_days: int) -> Optional[dict]:
    counts = sorted(counts, key=lambda c: c[0])
    dels = sorted(dels, key=lambda d: d[0])
    intervals = []
    first_at, first_q = counts[0]
    before = [d for d in dels if d[0] <= first_at]
    if before:
        inv_at = before[-1][0]
        received = sum(q for t, q in dels if inv_at <= t <= first_at)
        days = _days(inv_at, first_at)
        if days >= MIN_DAYS:
            consumed = received - first_q
            intervals.append({"from": inv_at, "from_kind": "invoice", "to": first_at, "days": days, "consumed": consumed})
    for (a_at, a_q), (b_at, b_q) in zip(counts, counts[1:]):
        days = _days(a_at, b_at)
        if days < MIN_DAYS:
            continue
        received = sum(q for t, q in dels if a_at < t <= b_at)
        intervals.append({"from": a_at, "from_kind": "count", "to": b_at, "days": days, "consumed": a_q + received - b_q})
    last_at, last_q = counts[-1]
    out_intervals = [{
        "from": i["from"].astimezone(BAGHDAD).date().isoformat(), "from_kind": i["from_kind"],
        "to": i["to"].astimezone(BAGHDAD).date().isoformat(), "days": round(i["days"], 1),
        "consumed": round(i["consumed"], 1), "rate_per_day": round(max(i["consumed"], 0) / i["days"], 2),
        "other_source": i["consumed"] < 0,
    } for i in intervals]
    # a period where the shelf grew beyond our deliveries says nothing about what the pharmacy sold
    other = bool(out_intervals and out_intervals[-1]["other_source"])
    rate = out_intervals[-1]["rate_per_day"] if out_intervals and not other else None
    prev = out_intervals[-2]["rate_per_day"] if len(out_intervals) > 1 and not out_intervals[-2]["other_source"] else None
    since_last = sum(q for t, q in dels if t > last_at)
    stock = last_q + since_last - (rate or 0) * max(_days(last_at, now), 0)
    stock = round(max(stock, 0), 1)
    days_left = round(stock / rate, 1) if rate else None
    need_by = (today + timedelta(days=days_left - lead_days)) if days_left is not None else None
    return {
        "last_count": last_q, "last_count_at": last_at.astimezone(BAGHDAD).date().isoformat(),
        "rate_per_day": rate, "prev_rate_per_day": prev,
        "trend_pct": round((rate - prev) / prev * 100, 1) if rate is not None and prev else None,
        "stock_now": stock, "days_left": days_left,
        "need_by": need_by.isoformat() if need_by else None,
        "status": "need_now" if days_left is not None and days_left <= lead_days else "ok",
        "other_source": other,
        "intervals": out_intervals,
    }


async def consumption(db: AsyncSession, pharmacy_ids: List[int], lead_days: int = LEAD_DAYS) -> Dict[int, List[dict]]:
    """pharmacy -> per counted product: rates, trend, stock now, need-by day."""
    if not pharmacy_ids:
        return {}
    now = datetime.now(timezone.utc)
    today = now.astimezone(BAGHDAD).date()
    rows = (await db.execute(select(Shelf_counts).where(Shelf_counts.pharmacy_id.in_(pharmacy_ids)))).scalars().all()
    if not rows:
        return {}
    counts: Dict[tuple, list] = {}
    for r in rows:
        counts.setdefault((r.pharmacy_id, r.product_id), []).append((_as_utc(r.counted_at), float(r.quantity)))
    earliest = min(c[0] for cs in counts.values() for c in cs) - timedelta(days=HISTORY_DAYS)
    dels = await deliveries(db, pharmacy_ids, earliest)
    names = dict((await db.execute(select(Products.id, Products.name).where(
        Products.id.in_({k[1] for k in counts})))).all())
    out: Dict[int, List[dict]] = {}
    for (pid, product), cs in counts.items():
        c = _product_consumption(cs, dels.get((pid, product), []), now, today, lead_days)
        if c:
            out.setdefault(pid, []).append({"product_id": product, "name": names.get(product), **c})
    for v in out.values():
        v.sort(key=lambda x: (x["days_left"] is None, x["days_left"] if x["days_left"] is not None else 0))
    return out


async def suggested_products(db: AsyncSession, pharmacy_id: int) -> List[dict]:
    """What to count: our products this pharmacy received in the last 120 days, most recent first."""
    since = datetime.now(timezone.utc) - timedelta(days=120)
    got = await deliveries(db, [pharmacy_id], since)
    last = {product: max(t for t, _ in ds) for (pid, product), ds in got.items()}
    names = dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_(set(last) or {-1})))).all())
    return [{"product_id": p, "name": names.get(p), "last_delivery": last[p].astimezone(BAGHDAD).date().isoformat()}
            for p in sorted(last, key=lambda p: last[p], reverse=True)]
