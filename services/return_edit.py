"""The admin corrects a return after it is saved — even approved — so the app matches what was entered in
Phenix: its items (quantity, price, bonus, lines added or removed), its invoice number, and how much of its
value comes off which of the customer's invoices. What is not taken off an invoice stays on the customer's
account (credit). The status is kept: an approved return stays approved.

Rules:
- a rejected return can't be edited (its deductions were given back; record it again instead);
- a reason is required; the change is written to audit_log with the items and deductions before / after;
- the value can't go below what payments already took of it («مرتجعات», not cancelled), and the deductions
  plus those uses can't go above the value;
- an invoice can't get more than it had left before this return (its remaining + what this return took).
Deductions kept on the same invoice keep their original time (the payments history / receipts order by it)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Dict, List, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.audit_log import AuditLog
from models.debt_return_applications import Debt_return_applications
from models.debts import Debts
from models.pharmacies import Pharmacies
from models.products import Products
from models.return_items import Return_items
from models.returns import Returns
from services.customer_names import name_sql, normalize_name

_EPS = 0.005


class ReturnEditError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _status_for(amount: float, remaining: float) -> str:
    if remaining <= 0.01:
        return "paid"
    if remaining >= amount - 0.01:
        return "unpaid"
    return "partial"


async def _customer_debts(db: AsyncSession, ret: Returns, extra_ids: List[int]) -> List[Debts]:
    """The customer's open invoices, plus those the return already took from (even if now paid)."""
    conds = []
    if ret.pharmacy_id:
        conds.append(Debts.pharmacy_id == ret.pharmacy_id)
        name = (await db.execute(select(Pharmacies.name).where(Pharmacies.id == ret.pharmacy_id))).scalar_one_or_none()
        if name:
            conds.append(name_sql(Debts.customer_name) == normalize_name(name))
    if not conds and not extra_ids:
        return []
    stmt = select(Debts)
    if conds:
        open_or_mine = (Debts.remaining_amount > 0.01)
        if extra_ids:
            open_or_mine = or_(open_or_mine, Debts.id.in_(extra_ids))
        stmt = stmt.where(or_(*conds), open_or_mine)
    else:
        stmt = stmt.where(Debts.id.in_(extra_ids))
    rows = (await db.execute(stmt)).scalars().all()
    extra = [i for i in extra_ids if i not in {d.id for d in rows}]
    if extra:
        rows += (await db.execute(select(Debts).where(Debts.id.in_(extra)))).scalars().all()
    return sorted(rows, key=lambda d: ((d.invoice_date or ""), d.id))


async def _load(db: AsyncSession, return_id: int):
    ret = (await db.execute(select(Returns).where(Returns.id == return_id))).scalars().first()
    if ret is None:
        raise ReturnEditError(404, "المرتجع غير موجود")
    items = (await db.execute(select(Return_items).where(Return_items.return_id == return_id).order_by(Return_items.id))).scalars().all()
    apps = (await db.execute(
        select(Debt_return_applications).where(Debt_return_applications.return_id == return_id).order_by(Debt_return_applications.id)
    )).scalars().all()
    return ret, list(items), list(apps)


async def edit_options(db: AsyncSession, return_id: int) -> dict:
    """What the edit window needs: the items, and each invoice with what this return takes from it now and
    the most it can take (its remaining + what this return took)."""
    from services.return_credits import used as payment_uses

    ret, items, apps = await _load(db, return_id)
    mine: Dict[int, float] = {}
    for a in apps:
        mine[a.debt_id] = mine.get(a.debt_id, 0.0) + float(a.amount_applied or 0)
    debts = await _customer_debts(db, ret, list(mine))
    uses = (await payment_uses(db, "return", [return_id])).get(return_id, [])
    return {
        "id": ret.id,
        "status": ret.status or "pending",
        "invoice_number": ret.invoice_number,
        "items": [
            {"id": i.id, "product_id": i.product_id, "quantity": i.quantity, "bonus_quantity": i.bonus_quantity,
             "unit_price": i.unit_price, "agreement_id": i.agreement_id}
            for i in items
        ],
        "invoices": [
            {
                "debt_id": d.id,
                "invoice_number": d.invoice_number,
                "invoice_date": d.invoice_date,
                "amount": d.amount,
                "remaining": round(d.remaining_amount, 2),
                "this_return": round(mine.get(d.id, 0.0), 2),
                "max": round(min(d.remaining_amount + mine.get(d.id, 0.0), d.amount), 2),
            }
            for d in debts
        ],
        "used": uses,
        "used_total": round(sum(u["amount"] for u in uses), 2),
    }


async def edit_return(db: AsyncSession, return_id: int, data: dict, actor_id: str, actor_name: str) -> dict:
    """Apply the admin's correction (no commit; the caller commits). data: {reason, items: [{id?, product_id,
    quantity, bonus_quantity?, unit_price?}], applications: [{debt_id, amount}], invoice_number?}."""
    from services.return_credits import used as payment_uses
    from services.return_ledger import return_ledger

    reason = (data.get("reason") or "").strip()
    if not reason:
        raise ReturnEditError(422, "اكتب سبب التعديل")
    ret, items, apps = await _load(db, return_id)
    if (ret.status or "") == "rejected":
        raise ReturnEditError(409, "المرتجع مرفوض ورجع مبلغه للقائمة؛ ما ينعدل — سجّله من جديد")

    # ---- items ----
    new_items = data.get("items") or []
    if not new_items:
        raise ReturnEditError(422, "لازم يبقى صنف واحد على الأقل")
    pids = {int(i.get("product_id") or 0) for i in new_items}
    prices = dict((await db.execute(select(Products.id, Products.price).where(Products.id.in_(pids)))).all())
    value = 0.0
    clean = []
    for n, i in enumerate(new_items, start=1):
        pid = int(i.get("product_id") or 0)
        if pid not in prices:
            raise ReturnEditError(422, f"الصنف بالسطر {n} غير موجود")
        try:
            qty = int(i.get("quantity") or 0)
            bonus = int(i.get("bonus_quantity") or 0)
            price = i.get("unit_price")
            price = None if price in (None, "") else float(price)
        except (TypeError, ValueError):
            raise ReturnEditError(422, f"رقم غير صالح بالسطر {n}")
        if qty < 0 or bonus < 0 or (price is not None and price < 0):
            raise ReturnEditError(422, f"رقم سالب بالسطر {n}")
        if qty == 0 and bonus == 0:
            raise ReturnEditError(422, f"السطر {n} بدون كمية")
        value += qty * (price if price is not None else float(prices.get(pid) or 0))
        clean.append({"id": i.get("id"), "product_id": pid, "quantity": qty, "bonus_quantity": bonus or None, "unit_price": price})
    value = round(value, 2)

    # ---- deductions ----
    uses = (await payment_uses(db, "return", [return_id])).get(return_id, [])
    used_total = round(sum(u["amount"] for u in uses), 2)
    if value + _EPS < used_total:
        nums = "، ".join(f"#{u['payment_id']}" for u in uses)
        raise ReturnEditError(409, f"قيمة المرتجع ({value:,.0f}) أقل من المستخدم منه بالدفعة {nums} ({used_total:,.0f}) — ألغِ الدفعة أولاً")
    wanted: Dict[int, float] = {}
    for a in data.get("applications") or []:
        try:
            did, amt = int(a.get("debt_id")), round(float(a.get("amount") or 0), 2)
        except (TypeError, ValueError):
            raise ReturnEditError(422, "مبلغ خصم غير صالح")
        if amt < 0:
            raise ReturnEditError(422, "مبلغ خصم سالب")
        if amt > _EPS:
            wanted[did] = round(wanted.get(did, 0.0) + amt, 2)
    applied_total = round(sum(wanted.values()), 2)
    if applied_total + used_total > value + _EPS:
        raise ReturnEditError(
            422,
            f"الخصم من القوائم ({applied_total:,.0f})" + (f" + المستخدم بالدفعات ({used_total:,.0f})" if used_total else "")
            + f" أكبر من قيمة المرتجع ({value:,.0f})",
        )
    mine: Dict[int, float] = {}
    for a in apps:
        mine[a.debt_id] = mine.get(a.debt_id, 0.0) + float(a.amount_applied or 0)
    allowed = {d.id: d for d in await _customer_debts(db, ret, list(mine))}
    for did, amt in wanted.items():
        d = allowed.get(did)
        if d is None:
            raise ReturnEditError(422, "قائمة مو من قوائم هذا الزبون")
        room = min(d.remaining_amount + mine.get(did, 0.0), d.amount)
        if amt > room + _EPS:
            raise ReturnEditError(422, f"الخصم من القائمة {d.invoice_number} ({amt:,.0f}) أكثر من الباقي عليها ({room:,.0f})")

    before = await _snapshot(db, ret, items, apps)

    # invoices: give back what this return took, then take the new amounts
    for did in set(mine) | set(wanted):
        d = allowed.get(did) or (await db.execute(select(Debts).where(Debts.id == did))).scalar_one_or_none()
        if d is None:
            continue
        rem = min(d.remaining_amount + mine.get(did, 0.0), d.amount) - wanted.get(did, 0.0)
        rem = round(max(rem, 0.0), 2)
        if abs(rem - d.remaining_amount) > _EPS:
            d.remaining_amount = rem
            d.status = _status_for(d.amount, rem)
    # deduction rows: same invoice keeps its row (and time), gone invoices lose theirs, new invoices get one
    by_debt: Dict[int, List[Debt_return_applications]] = {}
    for a in apps:
        by_debt.setdefault(a.debt_id, []).append(a)
    for did, rows in by_debt.items():
        if did in wanted:
            rows[0].amount_applied = wanted[did]
            for extra in rows[1:]:
                await db.delete(extra)
        else:
            for r in rows:
                await db.delete(r)
    for did, amt in wanted.items():
        if did not in by_debt:
            db.add(Debt_return_applications(user_id=actor_id, return_id=return_id, debt_id=did, amount_applied=amt,
                                            created_at=datetime.now(timezone.utc)))

    # items: matched by id, missing ones removed, new ones added
    old = {i.id: i for i in items}
    keep = set()
    for c in clean:
        row = old.get(int(c["id"])) if c.get("id") not in (None, "", 0) else None
        if row is not None and row.id not in keep:
            keep.add(row.id)
            row.product_id, row.quantity, row.bonus_quantity, row.unit_price = c["product_id"], c["quantity"], c["bonus_quantity"], c["unit_price"]
        else:
            db.add(Return_items(user_id=ret.user_id, return_id=return_id, product_id=c["product_id"], quantity=c["quantity"],
                                bonus_quantity=c["bonus_quantity"], unit_price=c["unit_price"]))
    for iid, row in old.items():
        if iid not in keep:
            await db.delete(row)
    # the return row keeps its first item (older screens read it)
    ret.product_id, ret.quantity = clean[0]["product_id"], clean[0]["quantity"]
    inv = str(data.get("invoice_number") or "").strip()
    if inv and inv != ret.invoice_number:  # empty keeps it (a return always has one)
        ret.invoice_number = inv
    await db.flush()

    items2, apps2 = (await _load(db, return_id))[1:]
    after = await _snapshot(db, ret, items2, apps2)
    db.add(AuditLog(at=datetime.now(timezone.utc), actor_id=actor_id, actor_name=actor_name, action="edit",
                    table_name="returns", record_id=str(return_id),
                    before=json.dumps(before, ensure_ascii=False), after=json.dumps(after, ensure_ascii=False),
                    note=f"تعديل المرتجع: {reason}"[:1000]))
    await db.flush()
    return (await return_ledger(db, [return_id]))[return_id]


async def _snapshot(db: AsyncSession, ret: Returns, items, apps) -> dict:
    invs = {}
    ids = [a.debt_id for a in apps]
    if ids:
        invs = dict((await db.execute(select(Debts.id, Debts.invoice_number).where(Debts.id.in_(ids)))).all())
    return {
        "invoice_number": ret.invoice_number,
        "items": [{"product_id": i.product_id, "quantity": i.quantity, "bonus": i.bonus_quantity, "unit_price": i.unit_price} for i in items],
        "deductions": [{"invoice": invs.get(a.debt_id, a.debt_id), "amount": a.amount_applied} for a in apps],
    }
