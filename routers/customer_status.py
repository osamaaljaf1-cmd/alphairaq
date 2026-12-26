"""Deactivate / reactivate a doctor or a pharmacy (services/customer_status.py has the rules)."""
import logging
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from schemas.auth import UserResponse
from services import customer_status as cs
from services.area_scope import get_customer_scope
from services.permission_check import resolve_user_role

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/customer-status", tags=["customer_status"])

Kind = Literal["pharmacy", "doctor"]


class DeactivateRequest(BaseModel):
    reason: str
    note: Optional[str] = None
    reactivate_on: Optional[date] = None


@router.get("/meta")
async def meta(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The reason lists and what the caller may do (the dialogs and buttons follow it)."""
    role = await resolve_user_role(db, current_user)
    return {
        "reasons": {k: [{"code": c, "label": l} for c, l in v.items()] for k, v in cs.REASONS.items()},
        "reason_labels": cs.REASON_LABELS,
        "can_deactivate": {k: cs.can_deactivate(role, k) for k in cs.REASONS},
        "can_reactivate": cs.can_reactivate(role),
    }


async def _load(db: AsyncSession, kind: str, id: int):
    obj = await db.get(cs.MODELS[kind], id)
    if obj is None:
        raise HTTPException(status_code=404, detail=f"{cs.KIND_LABELS[kind]} غير موجود")
    return obj


@router.post("/{kind}/{id}/deactivate")
async def deactivate(
    kind: Kind,
    id: int,
    data: DeactivateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    obj = await _load(db, kind, id)
    role = await resolve_user_role(db, current_user)
    try:
        await cs.deactivate(db, kind, obj, role, await get_customer_scope(db, current_user),
                            data.reason, data.note, data.reactivate_on)
    except cs.StatusError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    await db.commit()
    logger.info("%s %s deactivated by %s: %s", kind, id, current_user.id, data.reason)
    return {"id": obj.id, "name": obj.name, **cs.status_fields(obj)}


@router.post("/{kind}/{id}/reactivate")
async def reactivate(
    kind: Kind,
    id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    role = await resolve_user_role(db, current_user)
    if not cs.can_reactivate(role):
        raise HTTPException(status_code=403, detail="إعادة التفعيل للمسؤول والمدير والحسابات والطابعة فقط")
    obj = await _load(db, kind, id)
    try:
        cs.check_scope(kind, obj, await get_customer_scope(db, current_user))
    except cs.StatusError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    if cs.is_active(obj):
        raise HTTPException(status_code=409, detail=f"{cs.KIND_LABELS[kind]} مفعّل")
    cs.reactivate(obj)
    await db.commit()
    logger.info("%s %s reactivated by %s", kind, id, current_user.id)
    return {"id": obj.id, "name": obj.name, **cs.status_fields(obj)}
