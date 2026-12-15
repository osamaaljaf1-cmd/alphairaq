"""The change log (audit_log, written by core/data_guard.py): who changed what, before and after.
Page "audit_log" of the permissions matrix: the admin sees it, any other role once given view."""
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.audit_log import AuditLog
from schemas.auth import UserResponse
from services.access import require_view_any
from services.customer_status import REASON_LABELS

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/audit-log", tags=["audit_log"])

BAGHDAD = timezone(timedelta(hours=3))
TABLE_LABELS = {
    "orders": "الطلبات",
    "order_items": "أصناف الطلبات",
    "pharmacies": "الصيدليات",
    "doctors": "الأطباء",
    "debts": "فواتير الديون",
    "products": "الأصناف",
    "app_users": "المستخدمين",
    "representatives": "المندوبين",
    "payments": "التسديدات",
    "returns": "المرتجعات",
}
ACTION_LABELS = {
    "create": "إنشاء",
    "update": "تعديل",
    "status": "تغيير حالة",
    "delete": "حذف",
    "restore": "استرجاع",
    "cancel": "إلغاء",
    "deactivate": "إلغاء تفعيل",
    "reactivate": "إعادة تفعيل",
    "hard_delete": "حذف نهائي",
    "bulk_update": "تعديل جماعي",
    "bulk_delete": "حذف جماعي",
}


PAGE = "audit_log"


def _day_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=BAGHDAD).astimezone(timezone.utc)


def _load(text: Optional[str]):
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


class AuditEntry(BaseModel):
    id: int
    at: Optional[datetime]
    actor_id: Optional[str]
    actor_name: Optional[str]
    action: str
    action_label: str
    table_name: str
    table_label: str
    record_id: Optional[str]
    before: Optional[object] = None
    after: Optional[object] = None


class AuditActor(BaseModel):
    actor_id: str
    actor_name: Optional[str]


class AuditPage(BaseModel):
    items: List[AuditEntry]
    total: int
    skip: int
    limit: int
    actors: List[AuditActor]
    tables: dict
    actions: dict
    reasons: dict = {}  # deactivation reason code -> Arabic (services/customer_status.py)


@router.get("", response_model=AuditPage)
async def list_audit_log(
    actor_id: Optional[str] = None,
    table: Optional[str] = None,
    action: Optional[str] = None,
    record_id: Optional[str] = None,
    date_from: Optional[date] = Query(None, description="Baghdad day, inclusive"),
    date_to: Optional[date] = Query(None, description="Baghdad day, inclusive"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await require_view_any(db, current_user, (PAGE,))
    where = []
    if actor_id:
        where.append(AuditLog.actor_id == actor_id)
    if table:
        where.append(AuditLog.table_name == table)
    if action:
        where.append(AuditLog.action == action)
    if record_id:
        where.append(AuditLog.record_id == record_id.strip())
    if date_from:
        where.append(AuditLog.at >= _day_utc(date_from))
    if date_to:
        where.append(AuditLog.at < _day_utc(date_to + timedelta(days=1)))

    total = (await db.execute(select(func.count()).select_from(AuditLog).where(*where))).scalar_one()
    rows = (
        await db.execute(select(AuditLog).where(*where).order_by(AuditLog.id.desc()).offset(skip).limit(limit))
    ).scalars().all()
    # everyone who appears in the log, for the filter (latest name of each account)
    actors = (
        await db.execute(
            select(AuditLog.actor_id, func.max(AuditLog.actor_name)).where(AuditLog.actor_id.isnot(None)).group_by(AuditLog.actor_id)
        )
    ).all()
    return AuditPage(
        items=[
            AuditEntry(
                id=r.id, at=r.at, actor_id=r.actor_id, actor_name=r.actor_name, action=r.action,
                action_label=ACTION_LABELS.get(r.action, r.action), table_name=r.table_name,
                table_label=TABLE_LABELS.get(r.table_name, r.table_name), record_id=r.record_id,
                before=_load(r.before), after=_load(r.after),
            )
            for r in rows
        ],
        total=total,
        skip=skip,
        limit=limit,
        actors=sorted((AuditActor(actor_id=a, actor_name=n) for a, n in actors), key=lambda a: a.actor_name or a.actor_id),
        tables=TABLE_LABELS,
        actions=ACTION_LABELS,
        reasons=REASON_LABELS,
    )
