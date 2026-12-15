"""One definition per figure, used by every screen (dashboard, Target, Smart Report, scorecard,
coaching). Two screens that show the same figure must call the same function here.

  * sales ("مبيعات"): orders once printed (printed / delivering / delivered), on the day they were
    printed (Baghdad), created 30/10 + printed 1/11 = a November sale.
  * entered orders ("طلبات مُدخلة"): orders created in the period, rejected and cancelled left out.
  * returns ("المرتجع"): approved returns, on the day they were entered, valued at the item's
    current price, and charged to the rep who entered them (Returns.user_id -> Representatives).
  * net sales ("صافي المبيعات"): sales - returns. It can go below zero.
  * target amount: sum(item quantity x price) of the rep's month, else the overall amount typed in.
  * achievement %: net sales / target amount, not capped (a bar may cap at 100, the number does not).
  * collected ("التحصيل"): net received on the payments (after discount / returns), cancelled left
    out, on the day recorded."""
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.orders import Orders
from models.payments import Payments
from models.products import Products
from models.representatives import Representatives
from models.returns import Returns

SALE_STATUSES = ("printed", "delivering", "delivered")
NOT_ENTERED_STATUSES = ("rejected", "canceled")


def sale_day():
    """The day an order became a sale (every printed order has printed_at; created_at just in case)."""
    return func.coalesce(Orders.printed_at, Orders.created_at)


def sale_conds(start: datetime, end: datetime) -> list:
    return [Orders.status.in_(SALE_STATUSES), sale_day() >= start, sale_day() < end]


def entered_conds(start: datetime, end: datetime) -> list:
    return [Orders.created_at >= start, Orders.created_at < end, Orders.status.notin_(NOT_ENTERED_STATUSES)]


def returns_conds(start: datetime, end: datetime) -> list:
    return [Returns.status == "approved", Returns.created_at >= start, Returns.created_at < end]


async def rep_by_user(db: AsyncSession) -> Dict[str, int]:
    """user_id -> representative id (who entered a return is whose sales it comes off)."""
    out: Dict[str, int] = {}
    for rid, uid in (await db.execute(select(Representatives.id, Representatives.user_id).order_by(Representatives.id))).all():
        if uid and uid not in out:
            out[uid] = rid
    return out


def return_value():
    return func.coalesce(Products.price, 0) * func.coalesce(Returns.quantity, 0)


async def returns_rows(db: AsyncSession, start: datetime, end: datetime, extra: Iterable = ()) -> List[Tuple[Optional[int], Optional[int], float, float]]:
    """[(rep id of who entered it, product id, quantity, value)] of the period's approved returns."""
    reps = await rep_by_user(db)
    rows = (await db.execute(
        select(Returns.user_id, Returns.product_id, Returns.quantity, return_value())
        .outerjoin(Products, Products.id == Returns.product_id)
        .where(*returns_conds(start, end), *extra)
    )).all()
    return [(reps.get(uid), pid, float(qty or 0), float(val or 0)) for uid, pid, qty, val in rows]


async def gross_sales_by_rep(db: AsyncSession, start: datetime, end: datetime) -> Dict[Optional[int], Tuple[int, float]]:
    """rep id (None = no rep on the order) -> (sales count, sales amount)."""
    out: Dict[Optional[int], Tuple[int, float]] = {}
    for rid, n, total in (await db.execute(
        select(Orders.representative_id, func.count(Orders.id), func.sum(Orders.total_amount))
        .where(*sale_conds(start, end)).group_by(Orders.representative_id)
    )).all():
        out[rid] = (int(n or 0), float(total or 0))
    return out


async def net_sales_by_rep(db: AsyncSession, start: datetime, end: datetime) -> Dict[int, float]:
    """rep id -> sales - the returns that rep entered (can be negative)."""
    out: Dict[int, float] = {}
    for rid, (_, total) in (await gross_sales_by_rep(db, start, end)).items():
        if rid is not None:
            out[rid] = total
    for rid, _, _, value in await returns_rows(db, start, end):
        if rid is not None:
            out[rid] = out.get(rid, 0.0) - value
    return out


async def company_net_sales(db: AsyncSession, start: datetime, end: datetime) -> dict:
    """The whole company: every sale (with or without a rep) - every approved return."""
    gross = await gross_sales_by_rep(db, start, end)
    returns = await returns_rows(db, start, end)
    g = sum(t for _, t in gross.values())
    r = sum(v for *_, v in returns)
    return {"sales_count": sum(n for n, _ in gross.values()), "gross": g, "returns": r, "returns_count": len(returns), "net": g - r}


def target_amount(qty_targets: Dict[int, float], prices: Dict[int, float], overall: Optional[float]) -> Optional[float]:
    """The month's target in money: items x price when any item has a quantity, else the overall amount."""
    derived = sum((q or 0) * (prices.get(p) or 0) for p, q in qty_targets.items())
    return derived if derived > 0 else (overall or None)


def achievement_pct(net: float, target: Optional[float]) -> Optional[float]:
    return round(net / target * 100, 1) if target else None


async def collected_total(db: AsyncSession, start: datetime, end: datetime, user_ids: Optional[Iterable[str]] = None) -> float:
    q = select(func.coalesce(func.sum(Payments.net_received), 0)).where(
        (Payments.status.is_(None)) | (Payments.status != "canceled"),
        Payments.created_at >= start, Payments.created_at < end)
    if user_ids is not None:
        q = q.where(Payments.user_id.in_(list(user_ids) or [""]))
    return float((await db.execute(q)).scalar() or 0)


async def scope_figures(db: AsyncSession, start: datetime, end: datetime, rep_ids: Optional[List[int]] = None) -> dict:
    """Sales / returns / net / entered orders of the period for these reps (None = the whole company)."""
    sales_q = select(func.count(Orders.id), func.coalesce(func.sum(Orders.total_amount), 0)).where(*sale_conds(start, end))
    entered_q = select(func.count(Orders.id)).where(*entered_conds(start, end))
    extra = []
    if rep_ids is not None:
        ids = list(rep_ids) or [-1]
        sales_q = sales_q.where(Orders.representative_id.in_(ids))
        entered_q = entered_q.where(Orders.representative_id.in_(ids))
        users = [uid for uid, rid in (await rep_by_user(db)).items() if rid in set(ids)]
        extra = [Returns.user_id.in_(users or [""])]
    n, gross = (await db.execute(sales_q)).one()
    returns = await returns_rows(db, start, end, extra)
    r = sum(v for *_, v in returns)
    return {"sales_count": int(n or 0), "gross": float(gross or 0), "returns_count": len(returns), "returns_total": r,
            "net": float(gross or 0) - r, "entered_count": int((await db.execute(entered_q)).scalar() or 0)}


async def targets_by_rep(db: AsyncSession, year: int, month: int, rep_ids: Optional[Iterable[int]] = None) -> Dict[int, float]:
    """rep id -> the month's target amount (items x price, else the overall amount)."""
    from models.rep_targets import RepTargets

    q = select(RepTargets).where(RepTargets.year == year, RepTargets.month == month)
    if rep_ids is not None:
        q = q.where(RepTargets.representative_id.in_(list(rep_ids) or [-1]))
    overall: Dict[int, float] = {}
    qty: Dict[int, Dict[int, float]] = {}
    for row in (await db.execute(q)).scalars().all():
        if row.product_id is None:
            if row.target_amount:
                overall[row.representative_id] = float(row.target_amount)
        elif row.target_qty:
            qty.setdefault(row.representative_id, {})[row.product_id] = float(row.target_qty)
    pids = {p for t in qty.values() for p in t}
    prices = {k: float(v or 0) for k, v in (await db.execute(select(Products.id, Products.price).where(Products.id.in_(pids or {-1})))).all()}
    out = {}
    for rid in set(overall) | set(qty):
        t = target_amount(qty.get(rid, {}), prices, overall.get(rid))
        if t:
            out[rid] = t
    return out
