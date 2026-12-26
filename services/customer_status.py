"""Deactivating a doctor or a pharmacy instead of deleting it.

An inactive customer (is_active False) leaves the customers list, the pickers of new orders / visits /
agreements, the visit plans, the campaigns and the alerts; everything already recorded with it (orders,
visits, invoices, payments, reports) stays. Who deactivates, with a mandatory reason:
  pharmacy: admin, manager, accounting, printing, rep, sales      doctor: admin, manager, rep, scientific
(each within the customers they see). Reactivation: admin, manager, accounting, printing.
Every deactivation / reactivation is in the change log (core/data_guard.py: deactivate / reactivate).
Rows from before the column existed have is_active NULL = active.
"""
import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.data_guard import actor_label
from models.doctors import Doctors
from models.pharmacies import Pharmacies

logger = logging.getLogger(__name__)

BAGHDAD = timezone(timedelta(hours=3))
MODELS = {"pharmacy": Pharmacies, "doctor": Doctors}
KIND_LABELS = {"pharmacy": "الصيدلية", "doctor": "الطبيب"}

# separate lists; "other" needs a note. legacy_blocked: the old «حظر», never offered.
REASONS = {
    "pharmacy": {
        "closed": "أُغلقت / مسدودة",
        "moved": "انتقلت لمكان خارج المنطقة",
        "owner_changed": "تغيّر المالك أو الاسم",
        "not_buying": "ما تشتري منّا",
        "refuses": "رافضة التعامل",
        "debt": "متأخرة بالسداد / دين",
        "duplicate": "مكررة",
        "other": "سبب آخر",
    },
    "doctor": {
        "moved": "انتقل لمحافظة أو منطقة ثانية",
        "retired": "تقاعد / ترك المهنة",
        "deceased": "متوفى",
        "travel": "سفر أو إجازة طويلة",
        "refuses": "ما يستقبل مندوبين / رافض",
        "competitor": "يتعامل مع شركة منافسة",
        "specialty": "اختصاص خارج اهتمامنا",
        "duplicate": "مكرر",
        "other": "سبب آخر",
    },
}
LEGACY_REASON = "legacy_blocked"
REASON_LABELS = {**REASONS["pharmacy"], **REASONS["doctor"], LEGACY_REASON: "محظورة سابقاً"}

DEACTIVATE_ROLES = {
    "pharmacy": {"admin", "manager", "accounting", "printing", "rep", "sales"},
    "doctor": {"admin", "manager", "rep", "scientific"},
}
REACTIVATE_ROLES = {"admin", "manager", "accounting", "printing"}  # accounting + printing: the owner's ask 2026-12-27


class StatusError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail
        super().__init__(detail)


def active_filter(model):
    """SQL: the customer is active (NULL counts as active)."""
    return model.is_active.isnot(False)


def is_active(obj) -> bool:
    return obj.is_active is not False


async def require_active(db: AsyncSession, pharmacy_id: Optional[int] = None, doctor_id: Optional[int] = None,
                         what: str = "طلب أو زيارة جديدة") -> None:
    """409 when a new order / visit / agreement names an inactive pharmacy or doctor."""
    from fastapi import HTTPException

    for kind, id_ in (("pharmacy", pharmacy_id), ("doctor", doctor_id)):
        if not id_:
            continue
        obj = await db.get(MODELS[kind], int(id_))
        if obj is not None and not is_active(obj):
            why = REASON_LABELS.get(obj.deactivation_reason or "", obj.deactivation_reason or "")
            raise HTTPException(
                status_code=409,
                detail=f"{KIND_LABELS[kind]} «{obj.name}» غير مفعّل{f' ({why})' if why else ''}: ما ينسوى عليه {what}",
            )


def today_baghdad() -> date:
    return datetime.now(BAGHDAD).date()


def can_deactivate(role: Optional[str], kind: str) -> bool:
    return role is None or role in DEACTIVATE_ROLES[kind]  # None: a bootstrap account outside the role system


def can_reactivate(role: Optional[str]) -> bool:
    return role is None or role in REACTIVATE_ROLES


async def deactivate(db: AsyncSession, kind: str, obj, role: Optional[str], scope, reason: str,
                     note: Optional[str], reactivate_on: Optional[date]) -> None:
    if not can_deactivate(role, kind):
        raise StatusError(403, f"ما عندك صلاحية إلغاء تفعيل {KIND_LABELS[kind]}")
    check_scope(kind, obj, scope)
    if not is_active(obj):
        raise StatusError(409, f"{KIND_LABELS[kind]} غير مفعّل من قبل")
    if reason not in REASONS[kind]:
        raise StatusError(422, "اختار سبب الإلغاء من القائمة")
    note = (note or "").strip() or None
    if reason == "other" and not note:
        raise StatusError(422, "اكتب السبب بالملاحظة")
    if note and len(note) > 500:
        raise StatusError(422, "الملاحظة طويلة")
    if reactivate_on is not None and reactivate_on <= today_baghdad():
        raise StatusError(422, "تاريخ إعادة التفعيل لازم يكون بعد اليوم")
    obj.is_active = False
    obj.status = "inactive"
    obj.deactivation_reason = reason
    obj.deactivation_note = note
    obj.deactivated_by = actor_label()
    obj.deactivated_at = datetime.now(timezone.utc)
    obj.reactivate_on = reactivate_on


def check_scope(kind: str, obj, scope) -> None:
    """A rep / manager / branch staff only touches the customers they see (the admin's scope is open)."""
    if scope is not None and not scope.unrestricted and not scope.covers(obj.area_id, obj.representative_id):
        raise StatusError(403, f"{KIND_LABELS[kind]} مو ضمن زبائنك")


def reactivate(obj) -> None:
    """Back to active; who / why / when it was stopped is kept in the change log."""
    obj.is_active = True
    obj.status = "active"
    obj.deactivation_reason = None
    obj.deactivation_note = None
    obj.deactivated_by = None
    obj.deactivated_at = None
    obj.reactivate_on = None


async def reactivate_due(db: AsyncSession, today: Optional[date] = None) -> int:
    """Reactivate the customers whose reactivate_on has come (logged as the system)."""
    today = today or today_baghdad()
    n = 0
    for model in MODELS.values():
        rows = (await db.execute(select(model).where(model.is_active.is_(False), model.reactivate_on.isnot(None),
                                                     model.reactivate_on <= today))).scalars().all()
        for obj in rows:
            reactivate(obj)
            n += 1
    if n:
        await db.commit()
    return n


async def loop(session_maker, first_delay: int = 60, every: int = 3600) -> None:
    await asyncio.sleep(first_delay)
    while True:
        try:
            async with session_maker() as db:
                n = await reactivate_due(db)
                if n:
                    logger.info("customer status: reactivated %d customers on their date", n)
        except Exception:
            logger.exception("customer status loop")
        await asyncio.sleep(every)


def status_fields(obj) -> dict:
    return {
        "is_active": is_active(obj),
        "deactivation_reason": obj.deactivation_reason,
        "deactivation_reason_label": REASON_LABELS.get(obj.deactivation_reason or "", obj.deactivation_reason),
        "deactivation_note": obj.deactivation_note,
        "deactivated_by": obj.deactivated_by,
        "deactivated_at": obj.deactivated_at,
        "reactivate_on": obj.reactivate_on,
    }

