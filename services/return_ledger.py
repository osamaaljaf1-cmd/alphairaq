"""Where a return's value went: deducted from which of the customer's invoices (debt_return_applications),
and what is left on the customer's account. Shared by the payments history, the customer's history and the
returns page.

A return's value is the sum of its items (quantity x unit price, the product's price when the item has none).
Returns saved before 2026-12-06 lost their items (a schema bug): their value is what was deducted, if anything,
else unknown (None) — never guessed."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.debt_return_applications import Debt_return_applications
from models.debts import Debts
from models.products import Products
from models.return_items import Return_items
from models.returns import Returns

_EPS = 0.005


async def return_ledger(db: AsyncSession, return_ids: Iterable[int]) -> Dict[int, dict]:
    """Per return id: {rejected, value, items, applications: [{debt_id, invoice_number, amount}], applied_total, on_account}."""
    ids = [int(i) for i in set(return_ids)]
    if not ids:
        return {}
    returns = {r.id: r for r in (await db.execute(select(Returns).where(Returns.id.in_(ids)))).scalars().all()}
    items = (await db.execute(select(Return_items).where(Return_items.return_id.in_(ids)))).scalars().all()
    pids = {i.product_id for i in items if i.product_id}
    prices = dict((await db.execute(select(Products.id, Products.price).where(Products.id.in_(pids or {-1})))).all())
    value: Dict[int, float] = {}
    count: Dict[int, int] = {}
    for i in items:
        price = i.unit_price if i.unit_price is not None else (prices.get(i.product_id) or 0.0)
        value[i.return_id] = value.get(i.return_id, 0.0) + float(i.quantity or 0) * float(price or 0)
        count[i.return_id] = count.get(i.return_id, 0) + 1
    apps: Dict[int, List[dict]] = {}
    rows = (await db.execute(
        select(Debt_return_applications.return_id, Debt_return_applications.debt_id, Debt_return_applications.amount_applied,
               Debts.invoice_number)
        .outerjoin(Debts, Debts.id == Debt_return_applications.debt_id)
        .where(Debt_return_applications.return_id.in_(ids))
        .order_by(Debt_return_applications.id)
    )).all()
    for rid, did, amount, inv in rows:
        apps.setdefault(rid, []).append({"debt_id": did, "invoice_number": inv, "amount": round(float(amount or 0), 2)})
    from services.return_credits import used as payment_uses

    uses = await payment_uses(db, "return", ids)
    out: Dict[int, dict] = {}
    for rid in ids:
        if rid not in returns:
            continue
        applied = round(sum(a["amount"] for a in apps.get(rid, [])), 2)
        spent = round(sum(u["amount"] for u in uses.get(rid, [])), 2)
        if count.get(rid):
            val: Optional[float] = round(value.get(rid, 0.0), 2)
        else:
            val = applied if applied > _EPS else None  # items lost: what was deducted is all that is known
        rejected = (returns[rid].status or "") == "rejected"
        out[rid] = {
            "rejected": rejected,  # its deductions were given back to the invoices (routers/returns set_return_status)
            "value": val,
            "items": count.get(rid, 0),
            "applications": apps.get(rid, []),
            "applied_total": applied,
            "used": uses.get(rid, []),  # taken in payments («مرتجعات»), not cancelled
            "on_account": 0.0 if rejected else (None if val is None else round(max(val - applied - spent, 0.0), 2)),
        }
    return out


async def returns_applied_by_debt(db: AsyncSession, debt_ids: Iterable[int], before: Optional[datetime] = None) -> Dict[int, float]:
    """Per invoice (debt id): the returns deducted from it (debt_return_applications), a rejected return left
    out — shown on the payment receipt beside the invoice's value. ``before``: only those made by then (a
    payment's receipt shows the returns that were off the invoice when it was paid, not a later one)."""
    ids = [int(i) for i in set(debt_ids)]
    if not ids:
        return {}
    rows = (await db.execute(
        select(Debt_return_applications.debt_id, Debt_return_applications.amount_applied, Debt_return_applications.created_at)
        .join(Returns, Returns.id == Debt_return_applications.return_id)
        .where(Debt_return_applications.debt_id.in_(ids), func.coalesce(Returns.status, "") != "rejected")
    )).all()
    out: Dict[int, float] = {}
    for did, amount, at in rows:
        if before is not None and naive_utc(at) > naive_utc(before):
            continue
        out[did] = round(out.get(did, 0.0) + float(amount or 0), 2)
    return out


def naive_utc(t: Optional[datetime]) -> datetime:
    """Naive UTC for comparing times (sqlite gives naive UTC, Postgres aware); None sorts first."""
    if t is None:
        return datetime.min
    return t.astimezone(timezone.utc).replace(tzinfo=None) if t.tzinfo else t
