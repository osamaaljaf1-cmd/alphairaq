"""The month's figures for the viewer's scope, from services.metrics (the one definition every screen
uses): sales, returns, net, entered orders, target and achievement %. A rep sees their own, a manager
their reps, the others (or ?rep_id=) every rep."""
import calendar
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.representatives import Representatives
from schemas.auth import UserResponse
from services import metrics
from services.area_scope import get_customer_scope

router = APIRouter(prefix="/api/v1/metrics", tags=["metrics"])
_BAGHDAD = timezone(timedelta(hours=3))


@router.get("/month")
async def month_metrics(
    year: Optional[int] = Query(None, ge=2000, le=2100),
    month: Optional[int] = Query(None, ge=1, le=12),
    rep_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    today = datetime.now(_BAGHDAD).date()
    year, month = year or today.year, month or today.month
    start = datetime(year, month, 1, tzinfo=_BAGHDAD).astimezone(timezone.utc)
    end_y, end_m = (year + 1, 1) if month == 12 else (year, month + 1)
    end = datetime(end_y, end_m, 1, tzinfo=_BAGHDAD).astimezone(timezone.utc)

    scope = await get_customer_scope(db, current_user)
    all_reps = [r for (r,) in (await db.execute(select(Representatives.id).where(Representatives.role == "rep"))).all()]
    rep_ids = all_reps if scope.unrestricted else list(scope.rep_ids)
    if rep_id is not None:
        rep_ids = [rep_id] if rep_id in rep_ids else []
    # the whole company when nothing narrows it: orders with no rep and returns entered by others still count
    whole = scope.unrestricted and rep_id is None
    fig = await metrics.scope_figures(db, start, end, None if whole else rep_ids)
    target = sum((await metrics.targets_by_rep(db, year, month, rep_ids)).values())
    return {
        "year": year, "month": month, "days_in_month": calendar.monthrange(year, month)[1],
        "rep_ids": None if whole else rep_ids, **fig,
        "target": target, "achievement_pct": metrics.achievement_pct(fig["net"], target),
        "remaining": max(target - fig["net"], 0.0),
    }
