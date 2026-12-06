"""The customer's returns a payment may deduct («مرتجعات»): app returns still on his account and open Phenix
credit notes, less what earlier (not cancelled) payments already used. A return already deducted from an
invoice is not here, so it can never be counted twice (that closed invoices while still owed)."""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.debt_credits import CustomerCredits
from models.payment_return_uses import PaymentReturnUses
from models.payments import Payments
from models.pharmacies import Pharmacies
from models.returns import Returns
from services.customer_names import name_sql, normalize_name

_EPS = 0.005
_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    global _ready
    if _ready:
        return
    conn = await db.connection()
    await conn.run_sync(lambda c: PaymentReturnUses.__table__.create(c, checkfirst=True))
    await db.commit()
    _ready = True


async def used(db: AsyncSession, source: str, ids: List[int]) -> Dict[int, List[dict]]:
    """Per source id: the uses in payments that are not cancelled."""
    await ensure_tables(db)
    out: Dict[int, List[dict]] = {}
    if not ids:
        return out
    rows = (await db.execute(
        select(PaymentReturnUses.source_id, PaymentReturnUses.payment_id, PaymentReturnUses.amount)
        .join(Payments, Payments.id == PaymentReturnUses.payment_id)
        .where(PaymentReturnUses.source == source, PaymentReturnUses.source_id.in_(ids),
               (Payments.status.is_(None)) | (Payments.status != "canceled"))
        .order_by(PaymentReturnUses.id)
    )).all()
    for sid, pid, amount in rows:
        out.setdefault(sid, []).append({"payment_id": pid, "amount": round(float(amount), 2)})
    return out


async def available_credits(db: AsyncSession, customer_name: str) -> List[dict]:
    """[{source, id, label, date, available}] oldest first."""
    from services.debt_sync import ensure_tables as ensure_credit_tables
    from services.return_ledger import return_ledger

    key = normalize_name(customer_name)
    out: List[dict] = []
    pids = [i for (i,) in (await db.execute(select(Pharmacies.id).where(name_sql(Pharmacies.name) == key))).all()]
    if pids:
        rets = (await db.execute(select(Returns).where(Returns.pharmacy_id.in_(pids),
                                                       (Returns.status.is_(None)) | (Returns.status != "rejected"))
                                 .order_by(Returns.id))).scalars().all()
        ledger = await return_ledger(db, [r.id for r in rets])
        for r in rets:
            left = (ledger.get(r.id) or {}).get("on_account") or 0.0
            if left > _EPS:
                day = r.created_at.date().isoformat() if r.created_at else None
                out.append({"source": "return", "id": r.id, "label": f"مرتجع #{r.id}", "date": day, "available": round(left, 2)})
    await ensure_credit_tables(db)
    credits = (await db.execute(select(CustomerCredits).where(
        name_sql(CustomerCredits.customer_name) == key, CustomerCredits.status == "open",
        CustomerCredits.remaining_amount < 0).order_by(CustomerCredits.invoice_date, CustomerCredits.id))).scalars().all()
    uses = await used(db, "phenix", [c.id for c in credits])
    for c in credits:
        left = abs(c.remaining_amount) - sum(u["amount"] for u in uses.get(c.id, []))
        if left > _EPS:
            out.append({"source": "phenix", "id": c.id, "label": f"فينكس {c.invoice_number}", "date": c.invoice_date,
                        "available": round(left, 2)})
    return out


def check_picks(picks: List[dict], available: List[dict]) -> Optional[str]:
    """An Arabic reason when the picks are not allowed, else None."""
    left: Dict[Tuple[str, int], float] = {(c["source"], c["id"]): c["available"] for c in available}
    asked: Dict[Tuple[str, int], float] = {}
    for p in picks:
        if p["amount"] <= 0:
            return "مبلغ المرتجع لازم يكون أكبر من صفر"
        k = (p["source"], p["id"])
        asked[k] = asked.get(k, 0.0) + p["amount"]
    for k, amount in asked.items():
        if k not in left:
            what = "المرتجع" if k[0] == "return" else "مستند فينكس"
            return f"{what} #{k[1]} مو متاح للخصم (مخصوم من قائمة، أو مستخدم بدفعة سابقة، أو مرفوض)"
        if amount > left[k] + _EPS:
            return f"المتاح من هذا المرتجع {left[k]:,.0f} فقط"
    return None
