"""Merge a duplicate pharmacy / doctor record into the one that stays."""
import logging
from datetime import datetime, timezone
from typing import Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete as sql_delete, func, or_, select, update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from core.data_guard import actor_label, soft_delete
from core.database import get_db
from services.customer_status import is_active
from services import customer_link, customer_merge
from dependencies.auth import get_current_user
from models.activity_logs import Activity_logs
from models.agreements import Agreements
from models.debts import Debts
from models.doctors import Doctors
from models.messages import Messages
from models.orders import Orders
from models.payments import Payments
from models.pharmacies import Pharmacies
from models.returns import Returns
from models.visits import Visits
from schemas.auth import UserResponse
from services.feature_permissions import require_feature
from services.permission_check import require_permission

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/customers", tags=["customers"])


class MergeCustomersRequest(BaseModel):
    keep_id: int
    remove_id: int
    dry_run: bool = False


def _norm(value: Optional[str]) -> str:
    return (value or "").strip().lower()


@router.post("/merge-pharmacies")
async def merge_pharmacies(
    data: MergeCustomersRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Move everything recorded against `remove_id` (activity/visit reports,
    orders, returns, messages, agreements, debts, payments) onto `keep_id`,
    fill in any contact details the kept record is missing from the removed
    one, then delete the removed record. All in one transaction. With
    `dry_run` it only reports what would be moved."""
    await require_feature(db, current_user, "customers_merge")

    if data.keep_id == data.remove_id:
        raise HTTPException(status_code=400, detail="لا يمكن دمج الزبون مع نفسه")

    keep = (await db.execute(select(Pharmacies).where(Pharmacies.id == data.keep_id))).scalar_one_or_none()
    remove = (await db.execute(select(Pharmacies).where(Pharmacies.id == data.remove_id))).scalar_one_or_none()
    if not keep or not remove:
        raise HTTPException(status_code=404, detail="أحد الزبونين غير موجود")

    remove_name = _norm(remove.name)

    # Records tied to the pharmacy by id…
    by_id = {
        "orders": (Orders, Orders.pharmacy_id),
        "returns": (Returns, Returns.pharmacy_id),
        "messages": (Messages, Messages.pharmacy_id),
        "agreements": (Agreements, Agreements.pharmacy_id),
    }
    # …and by (free-text) customer name.
    by_name = {
        "debts": (Debts, Debts.customer_name),
        "payments": (Payments, Payments.customer_name),
        "visits": (Visits, Visits.customer_name),
    }
    activity_match = or_(
        Activity_logs.pharmacy_id == remove.id,
        func.lower(func.trim(Activity_logs.pharmacy_name)) == remove_name,
    )

    counts: Dict[str, int] = {}
    counts["activity_logs"] = (
        await db.execute(select(func.count()).select_from(Activity_logs).where(activity_match))
    ).scalar_one()
    for label, (model, col) in by_id.items():
        counts[label] = (
            await db.execute(select(func.count()).select_from(model).where(col == remove.id))
        ).scalar_one()
    for label, (model, col) in by_name.items():
        counts[label] = (
            await db.execute(select(func.count()).select_from(model).where(func.lower(func.trim(col)) == remove_name))
        ).scalar_one()

    kind = "doctor" if isinstance(keep, Doctors) else "pharmacy"
    if data.dry_run:
        rest, kept = await customer_merge.move_the_rest(
            db, kind=kind, src_id=remove.id, src_name=remove.name, dst_id=keep.id, dst_name=keep.name, dry_run=True
        )
        return {"dry_run": True, "keep": keep.name, "remove": remove.name, "moved": {**counts, **rest}, "kept": kept}

    await db.execute(
        sql_update(Activity_logs)
        .where(activity_match)
        .values(pharmacy_id=keep.id, pharmacy_name=keep.name)
    )
    # the duplicate's debts / payments / credit notes (by id, or by its name) follow it, and its name
    # becomes a former name of the kept one (the Phenix sync may still send it)
    await customer_link.relink(
        db, src_id=remove.id, src_name=remove.name, dst_id=keep.id, dst_name=keep.name,
        reason="merge", actor=actor_label(), match_old_name=True,
    )
    for _label, (model, col) in by_id.items():
        await db.execute(sql_update(model).where(col == remove.id).values({col.key: keep.id}))
    for _label, (model, col) in by_name.items():
        await db.execute(
            sql_update(model).where(func.lower(func.trim(col)) == remove_name).values({col.key: keep.name})
        )

    # Keep the surviving record's own values; only fill what it's missing.
    for field in ("customer_number", "address", "phone", "area", "area_id", "contact_person", "representative_id"):
        current = getattr(keep, field)
        if current is None or (isinstance(current, str) and not current.strip()):
            incoming = getattr(remove, field)
            if incoming is not None and not (isinstance(incoming, str) and not incoming.strip()):
                setattr(keep, field, incoming)

    # everything else that names the duplicate (deliveries, location, plan, coaching, shelf counts...)
    rest, kept = await customer_merge.move_the_rest(
        db, kind="pharmacy", src_id=remove.id, src_name=remove.name, dst_id=keep.id, dst_name=keep.name, dry_run=False
    )
    counts.update(rest)

    soft_delete(remove)  # the duplicate stays in the database (hidden), its records moved to `keep`
    await db.commit()
    logger.info(
        "Merged pharmacy %s (%s) into %s (%s) by user %s: %s",
        remove.id, remove.name, keep.id, keep.name, current_user.id, counts,
    )
    return {"dry_run": False, "keep": keep.name, "remove": remove.name, "moved": counts, "kept": kept}


@router.post("/merge-doctors")
async def merge_doctors(
    data: MergeCustomersRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Same as merge-pharmacies, for doctors: move everything recorded against
    `remove_id` onto `keep_id`, fill missing details, delete the duplicate.
    With `dry_run` it only reports what would be moved."""
    await require_feature(db, current_user, "customers_merge")

    if data.keep_id == data.remove_id:
        raise HTTPException(status_code=400, detail="لا يمكن دمج الطبيب مع نفسه")

    keep = (await db.execute(select(Doctors).where(Doctors.id == data.keep_id))).scalar_one_or_none()
    remove = (await db.execute(select(Doctors).where(Doctors.id == data.remove_id))).scalar_one_or_none()
    if not keep or not remove:
        raise HTTPException(status_code=404, detail="أحد الطبيبين غير موجود")

    remove_name = _norm(remove.name)

    by_id = {
        "orders": (Orders, Orders.doctor_id),
        "returns": (Returns, Returns.doctor_id),
        "messages": (Messages, Messages.doctor_id),
        "agreements": (Agreements, Agreements.doctor_id),
    }
    by_name = {
        "debts": (Debts, Debts.customer_name),
        "payments": (Payments, Payments.customer_name),
        "visits": (Visits, Visits.customer_name),
    }
    activity_match = or_(
        Activity_logs.doctor_id == remove.id,
        func.lower(func.trim(Activity_logs.doctor_name)) == remove_name,
    )

    counts: Dict[str, int] = {}
    counts["activity_logs"] = (
        await db.execute(select(func.count()).select_from(Activity_logs).where(activity_match))
    ).scalar_one()
    for label, (model, col) in by_id.items():
        counts[label] = (
            await db.execute(select(func.count()).select_from(model).where(col == remove.id))
        ).scalar_one()
    for label, (model, col) in by_name.items():
        counts[label] = (
            await db.execute(select(func.count()).select_from(model).where(func.lower(func.trim(col)) == remove_name))
        ).scalar_one()

    kind = "doctor" if isinstance(keep, Doctors) else "pharmacy"
    if data.dry_run:
        rest, kept = await customer_merge.move_the_rest(
            db, kind=kind, src_id=remove.id, src_name=remove.name, dst_id=keep.id, dst_name=keep.name, dry_run=True
        )
        return {"dry_run": True, "keep": keep.name, "remove": remove.name, "moved": {**counts, **rest}, "kept": kept}

    await db.execute(
        sql_update(Activity_logs)
        .where(activity_match)
        .values(doctor_id=keep.id, doctor_name=keep.name)
    )
    for _label, (model, col) in by_id.items():
        await db.execute(sql_update(model).where(col == remove.id).values({col.key: keep.id}))
    for _label, (model, col) in by_name.items():
        await db.execute(
            sql_update(model).where(func.lower(func.trim(col)) == remove_name).values({col.key: keep.name})
        )

    for field in ("customer_number", "specialty", "phone", "hospital", "area", "area_id", "representative_id", "notes"):
        current = getattr(keep, field)
        if current is None or (isinstance(current, str) and not current.strip()):
            incoming = getattr(remove, field)
            if incoming is not None and not (isinstance(incoming, str) and not incoming.strip()):
                setattr(keep, field, incoming)

    rest, kept = await customer_merge.move_the_rest(
        db, kind="doctor", src_id=remove.id, src_name=remove.name, dst_id=keep.id, dst_name=keep.name, dry_run=False
    )
    counts.update(rest)

    # the duplicate stays (deactivated as a duplicate), its records now point at `keep`
    if is_active(remove):
        remove.is_active = False
        remove.status = "inactive"
        remove.deactivation_reason = "duplicate"
        remove.deactivation_note = f"دُمج مع «{keep.name}» (#{keep.id})"
        remove.deactivated_by = actor_label()
        remove.deactivated_at = datetime.now(timezone.utc)
    await db.commit()
    logger.info(
        "Merged doctor %s (%s) into %s (%s) by user %s: %s",
        remove.id, remove.name, keep.id, keep.name, current_user.id, counts,
    )
    return {"dry_run": False, "keep": keep.name, "remove": remove.name, "moved": counts, "kept": kept}
