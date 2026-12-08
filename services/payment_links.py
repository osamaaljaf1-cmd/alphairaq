"""A customer's payments with what each one settled: its invoices and the returns it used. Shown in the payments
history so a return is seen with the payment it went into.

- A return deducted from an invoice (debt_return_applications) goes with the first payment on that invoice made
  at or after the deduction that is not cancelled: that payment settled the invoice with the return already off.
  None yet (the invoice not paid since): it stays unlinked. A rejected return is left out.
- A return taken in a payment's «مرتجعات» (payment_return_uses) goes with that payment.

Derived on every read: nothing stored, so cancelling a payment moves the return to the next one."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.debt_return_applications import Debt_return_applications
from models.debts import Debts
from models.payment_details import PaymentDetails
from models.payment_return_uses import PaymentReturnUses
from models.payments import Payments
from models.returns import Returns


def _utc(t: Optional[datetime]) -> datetime:
    """Naive UTC for comparing (sqlite gives naive UTC, Postgres aware)."""
    if t is None:
        return datetime.min
    return t.astimezone(timezone.utc).replace(tzinfo=None) if t.tzinfo else t


def _canceled(p: Payments) -> bool:
    return (p.status or "") == "canceled"


async def payment_links(db: AsyncSession, customer_name: str) -> dict:
    """{"payments": {payment_id: {"items": [{debt_id, invoice_number, original_amount, amount_applied,
    returns_applied}], "returns": [{return_id, source, via, invoice_number, amount}]}},
    "returns": {return_id: [{payment_id, invoice_number, amount}]}} — app returns only in "returns"."""
    from services.return_credits import ensure_tables

    await ensure_tables(db)
    pays = {p.id: p for p in (await db.execute(
        select(Payments).where(Payments.customer_name == customer_name))).scalars().all()}
    out: Dict[int, dict] = {pid: {"items": [], "returns": []} for pid in pays}
    by_return: Dict[int, List[dict]] = {}
    if not pays:
        return {"payments": {}, "returns": {}}

    details = (await db.execute(
        select(PaymentDetails.payment_id, PaymentDetails.debt_id, PaymentDetails.amount_applied,
               Debts.invoice_number, Debts.amount)
        .join(Debts, Debts.id == PaymentDetails.debt_id)
        .where(PaymentDetails.payment_id.in_(list(pays)))
        .order_by(PaymentDetails.id)
    )).all()
    debt_ids = {d for _, d, _, _, _ in details}
    invoice = {d: str(inv) for _, d, _, inv, _ in details}
    apps = (await db.execute(
        select(Debt_return_applications.return_id, Debt_return_applications.debt_id,
               Debt_return_applications.amount_applied, Debt_return_applications.created_at)
        .join(Returns, Returns.id == Debt_return_applications.return_id)
        .where(Debt_return_applications.debt_id.in_(debt_ids or {-1}),
               func.coalesce(Returns.status, "") != "rejected")
        .order_by(Debt_return_applications.id)
    )).all()
    def off_before(did: int, paid_at) -> float:
        """returns off the invoice when this payment was made (a later one is not shown on it)"""
        return round(sum(float(a or 0) for _, d, a, at in apps if d == did and _utc(at) <= _utc(paid_at)), 2)

    for pid, did, applied, inv, amt in details:
        out[pid]["items"].append({"debt_id": did, "invoice_number": str(inv), "original_amount": amt,
                                  "amount_applied": round(float(applied or 0), 2),
                                  "returns_applied": off_before(did, pays[pid].created_at)})

    # payments on each invoice, oldest first, cancelled ones out
    on_debt: Dict[int, List[Payments]] = {}
    for pid, did, _, _, _ in details:
        if not _canceled(pays[pid]) and pays[pid] not in on_debt.get(did, []):
            on_debt.setdefault(did, []).append(pays[pid])
    for lst in on_debt.values():
        lst.sort(key=lambda p: (_utc(p.created_at), p.id))
    for rid, did, amount, at in apps:
        first = next((p for p in on_debt.get(did, []) if _utc(p.created_at) >= _utc(at)), None)
        if first is None:
            continue
        amt = round(float(amount or 0), 2)
        out[first.id]["returns"].append({"return_id": rid, "source": "return", "via": "invoice",
                                         "invoice_number": invoice.get(did), "amount": amt})
        by_return.setdefault(rid, []).append({"payment_id": first.id, "invoice_number": invoice.get(did), "amount": amt})

    uses = (await db.execute(
        select(PaymentReturnUses.payment_id, PaymentReturnUses.source, PaymentReturnUses.source_id, PaymentReturnUses.amount)
        .where(PaymentReturnUses.payment_id.in_(list(pays)))
        .order_by(PaymentReturnUses.id)
    )).all()
    for pid, source, sid, amount in uses:
        if _canceled(pays[pid]):
            continue
        amt = round(float(amount or 0), 2)
        out[pid]["returns"].append({"return_id": sid, "source": source, "via": "payment", "invoice_number": None, "amount": amt})
        if source == "return":
            by_return.setdefault(sid, []).append({"payment_id": pid, "invoice_number": None, "amount": amt})
    return {"payments": out, "returns": by_return}
