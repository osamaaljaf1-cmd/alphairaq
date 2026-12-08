"""Undoing a return's effect on the customer's invoices — when it is rejected or deleted.

What it took off invoices (debt_return_applications) goes back, like cancelling a payment does. A return taken
in a payment's «مرتجعات» can't be undone while that payment stands: its value is inside the payment."""
from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.debt_return_applications import Debt_return_applications
from models.debts import Debts


class ReturnInUse(Exception):
    """The return was taken in a payment that is not cancelled (message in Arabic, for the user)."""


async def check_not_used(db: AsyncSession, return_id: int, action: str) -> None:
    from services.return_credits import used as payment_uses

    uses = (await payment_uses(db, "return", [return_id])).get(return_id, [])
    if uses:
        nums = "، ".join(f"#{u['payment_id']}" for u in uses)
        raise ReturnInUse(f"المرتجع مستخدم بالدفعة {nums}؛ ألغِ الدفعة أولاً ثم {action}")


async def give_back_deductions(db: AsyncSession, return_id: int) -> None:
    """Put what the return took off invoices back on them (no commit)."""
    rows = (await db.execute(select(Debt_return_applications).where(Debt_return_applications.return_id == return_id))).scalars().all()
    for app in rows:
        debt = (await db.execute(select(Debts).where(Debts.id == app.debt_id))).scalar_one_or_none()
        if debt is None:
            continue
        debt.remaining_amount = round(max(min(debt.remaining_amount + float(app.amount_applied or 0), debt.amount), 0), 2)
        if debt.remaining_amount >= debt.amount - 0.01:
            debt.status = "unpaid"
        elif debt.remaining_amount <= 0.01:
            debt.status = "paid"
        else:
            debt.status = "partial"


async def forget_deductions(db: AsyncSession, return_id: int) -> None:
    """Drop the return's application rows (when the return itself is deleted; no commit)."""
    await db.execute(delete(Debt_return_applications).where(Debt_return_applications.return_id == return_id))
