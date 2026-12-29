"""«أداء المندوب» (Smart Reports): the report, one day's detail, the reps the caller may open, the PDF.
Every endpoint checks the feature rep_performance_view (the PDF also rep_performance_export) and the rep
scope on the server (services/rep_performance.visible_rep_ids). A rep gets no manager tips.
Spec: docs/superpowers/specs/2026-12-29-rep-performance-report-design.md."""
from datetime import date, datetime
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from schemas.auth import UserResponse
from services import rep_performance as rp
from services.feature_permissions import has_feature

router = APIRouter(prefix="/api/v1/reports/rep-performance", tags=["rep-performance"])


async def _open(db: AsyncSession, user: UserResponse, rep_id: Optional[int]):
    role = await rp.require_view(db, user)
    if rep_id is None:
        reps = await rp.rep_list(db, user)
        if not reps:
            raise HTTPException(status_code=403, detail="ما عندك مندوبين تشوف تقريرهم")
        rep_id = reps[0]["id"]
    rep = await rp.require_rep(db, user, rep_id)
    return role, rep


def _with_tips(role: str) -> bool:
    return role not in rp.REP_ROLES


@router.get("/reps")
async def reps(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    role = await rp.require_view(db, current_user)
    return {"reps": await rp.rep_list(db, current_user),
            "can_export": await has_feature(db, role, "rep_performance_export"),
            "sections": [{"key": k, "label": rp.SECTION_LABELS[k]} for k in rp.SECTIONS]}


@router.get("")
async def report(
    rep_id: Optional[int] = Query(None),
    period: str = Query("week"),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None),
    sections: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    role, rep = await _open(db, current_user, rep_id)
    today = rp.today_baghdad()
    first, last = rp.parse_period(period, from_, to, today)
    out = await rp.build(db, rep, first, last, rp.parse_sections(sections), today, _with_tips(role))
    out["period"]["kind"] = period
    out["can_export"] = await has_feature(db, role, "rep_performance_export")
    return out


@router.get("/day")
async def day(
    rep_id: int = Query(...),
    date_: str = Query(..., alias="date"),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    _, rep = await _open(db, current_user, rep_id)
    try:
        d = date.fromisoformat(date_)
    except ValueError:
        raise HTTPException(status_code=422, detail="التاريخ بصيغة YYYY-MM-DD")
    return await rp.day_detail(db, rep, d, rp.today_baghdad())


@router.get("/pdf")
async def pdf(
    rep_id: Optional[int] = Query(None),
    period: str = Query("week"),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None),
    sections: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    from services.rep_performance_pdf import file_name, render

    role, rep = await _open(db, current_user, rep_id)
    if not await has_feature(db, role, "rep_performance_export"):
        raise HTTPException(status_code=403, detail="ما عندك صلاحية تصدير التقرير")
    today = rp.today_baghdad()
    first, last = rp.parse_period(period, from_, to, today)
    # the PDF has no map: a week or less lists every day's visits, a longer period only the odd days'
    visit_days = "all" if (last - first).days < 7 else "odd"
    data = await rp.build(db, rep, first, last, rp.parse_sections(sections), today, _with_tips(role), visit_days)
    body = render(data, datetime.now(rp.BAGHDAD))
    name = file_name(data["rep"]["name"], first, last)
    return Response(content=body, media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename=\"rep-performance.pdf\"; filename*=UTF-8''{quote(name)}",
        "Access-Control-Expose-Headers": "Content-Disposition",
    })
