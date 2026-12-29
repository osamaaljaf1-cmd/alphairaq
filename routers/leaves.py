"""Rep leave (ask / cancel / approve / reject, with what happens to the leave days' customers), the
team's leave calendar and company holidays. Permissions: leaves_request, leaves_approve,
holidays_manage (services/feature_permissions). A manager acts on his own reps only; nobody decides
his own request."""
import calendar
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.activity_logs import Activity_logs
from models.cycle import plan_kind
from models.leaves import CompanyHolidays, LeaveRequests
from models.order_deliveries import OrderEvents
from models.representatives import Representatives
from schemas.auth import UserResponse
from services.area_scope import get_customer_scope
from services.feature_permissions import has_feature, require_feature
from services.leave_apply import apply_approval, summary
from services.leave_days import (KINDS, MAX_DAYS, STATUSES, ensure_tables, holidays_between, today_baghdad,
                                 working_days_between)
from services.permission_check import resolve_user_role

router = APIRouter(prefix="/api/v1/leaves", tags=["leaves"])

MAX_REASON = 500
MAX_HOLIDAY_DAYS = 15


def _day(s: str) -> date:
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="تاريخ غير صحيح")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _my_rep(db: AsyncSession, user: UserResponse) -> Optional[Representatives]:
    return (await db.execute(select(Representatives).where(Representatives.user_id == str(user.id))
                             .order_by(Representatives.id))).scalars().first()


async def _team(db: AsyncSession, user: UserResponse) -> Optional[set]:
    """The reps this approver may act on; None = everyone (admin / unrestricted)."""
    scope = await get_customer_scope(db, user)
    return None if scope.unrestricted else set(scope.rep_ids)


async def _can(db: AsyncSession, user: UserResponse, feature: str) -> bool:
    role = await resolve_user_role(db, user)
    return True if role is None else await has_feature(db, role, feature)


async def _notify(db: AsyncSession, user_ids: List[str], kind: str, leave: LeaveRequests, message: str) -> None:
    from routers.order_deliveries import ensure_tables as ensure_events

    await ensure_events(db)
    for uid in dict.fromkeys(str(u) for u in user_ids if u):
        db.add(OrderEvents(target_user_id=uid, kind=kind, order_id=leave.id, message=message))


def _span_text(lv: LeaveRequests) -> str:
    return lv.start_date.isoformat() if lv.start_date == lv.end_date else f"من {lv.start_date.isoformat()} إلى {lv.end_date.isoformat()}"


def _out(lv: LeaveRequests, names: Dict[int, str], holidays: set) -> dict:
    return {
        "id": lv.id, "representative_id": lv.representative_id, "rep_name": names.get(lv.representative_id),
        "start_date": lv.start_date.isoformat(), "end_date": lv.end_date.isoformat(),
        "kind": lv.kind, "kind_label": KINDS.get(lv.kind, lv.kind), "reason": lv.reason,
        "status": lv.status, "status_label": STATUSES.get(lv.status, lv.status),
        "days": len(working_days_between(lv.start_date, lv.end_date, holidays)),
        "coverage": lv.coverage, "cover_rep_id": lv.cover_rep_id, "cover_rep_name": names.get(lv.cover_rep_id),
        "requested_at": lv.requested_at.isoformat() if lv.requested_at else None,
        "decided_by_name": lv.decided_by_name, "decided_at": lv.decided_at.isoformat() if lv.decided_at else None,
        "manager_note": lv.manager_note,
    }


async def _names(db: AsyncSession, ids) -> Dict[int, str]:
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    return dict((await db.execute(select(Representatives.id, Representatives.name).where(Representatives.id.in_(ids)))).all())


async def _outs(db: AsyncSession, rows: List[LeaveRequests]) -> List[dict]:
    if not rows:
        return []
    names = await _names(db, [r.representative_id for r in rows] + [r.cover_rep_id for r in rows])
    hol = set(await holidays_between(db, min(r.start_date for r in rows), max(r.end_date for r in rows)))
    return [_out(r, names, hol) for r in rows]


# ---------------------------------------------------------------- who am I

@router.get("/me")
async def me(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    rep = await _my_rep(db, current_user)
    return {
        "rep_id": rep.id if rep else None,
        "can_request": bool(rep) and await _can(db, current_user, "leaves_request"),
        "can_approve": await _can(db, current_user, "leaves_approve"),
        "can_holidays": await _can(db, current_user, "holidays_manage"),
        "kinds": KINDS, "statuses": STATUSES, "max_days": MAX_DAYS, "today": today_baghdad().isoformat(),
    }


# ---------------------------------------------------------------- the rep's requests

class LeaveIn(BaseModel):
    start_date: str
    end_date: str
    kind: str
    reason: Optional[str] = None


@router.post("/requests", status_code=201)
async def create_request(data: LeaveIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    await require_feature(db, current_user, "leaves_request")
    rep = await _my_rep(db, current_user)
    if not rep:
        raise HTTPException(status_code=403, detail="طلب الإجازة للمندوبين فقط")
    start, end = _day(data.start_date), _day(data.end_date)
    today = today_baghdad()
    if data.kind not in KINDS:
        raise HTTPException(status_code=422, detail="نوع إجازة غير معروف")
    if end < start:
        raise HTTPException(status_code=422, detail="تاريخ النهاية قبل البداية")
    if start < today:
        raise HTTPException(status_code=422, detail="الإجازة للأيام الجاية بس — ما تنطلب ليوم فات")
    if (end - start).days + 1 > MAX_DAYS:
        raise HTTPException(status_code=422, detail=f"أكثر شي {MAX_DAYS} يوم بالطلب الواحد")
    if start == today:
        since = datetime(today.year, today.month, today.day, tzinfo=timezone(timedelta(hours=3))).astimezone(timezone.utc)
        visited = (await db.execute(select(Activity_logs.id).where(
            Activity_logs.user_id == str(current_user.id), Activity_logs.type.in_(("pharmacy_visit", "doctor_visit")),
            Activity_logs.timestamp >= since).limit(1))).first()
        if visited:
            raise HTTPException(status_code=422, detail="سجلت زيارة اليوم — الإجازة تبدي من باچر")
    clash = (await db.execute(select(LeaveRequests.id).where(
        LeaveRequests.representative_id == rep.id, LeaveRequests.status.in_(("pending", "approved")),
        LeaveRequests.start_date <= end, LeaveRequests.end_date >= start).limit(1))).first()
    if clash:
        raise HTTPException(status_code=409, detail="عندك طلب إجازة بنفس الأيام (بالانتظار أو موافق عليه)")
    reason = (data.reason or "").strip()[:MAX_REASON] or None
    lv = LeaveRequests(representative_id=rep.id, rep_user_id=str(rep.user_id), start_date=start, end_date=end,
                       kind=data.kind, reason=reason, status="pending", requested_by=str(current_user.id), requested_at=_now())
    db.add(lv)
    await db.flush()
    from services.rep_pip import admin_user_ids, manager_user_ids

    targets = [u for u in await manager_user_ids(db, rep.id) if u != str(rep.user_id)] or await admin_user_ids(db)
    await _notify(db, targets, "leave_requested", lv,
                  f"طلب إجازة {KINDS[lv.kind]} من {rep.name}: {_span_text(lv)}")
    await db.commit()
    return (await _outs(db, [lv]))[0]


@router.get("/requests/mine")
async def my_requests(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    rep = await _my_rep(db, current_user)
    if not rep:
        return []
    rows = (await db.execute(select(LeaveRequests).where(LeaveRequests.representative_id == rep.id)
                             .order_by(LeaveRequests.start_date.desc(), LeaveRequests.id.desc()).limit(100))).scalars().all()
    return await _outs(db, list(rows))


@router.post("/requests/{leave_id}/cancel")
async def cancel_request(leave_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    lv = await db.get(LeaveRequests, leave_id)
    rep = await _my_rep(db, current_user)
    if not lv or not rep or lv.representative_id != rep.id:
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    if lv.status != "pending":
        raise HTTPException(status_code=409, detail="ينلغي الطلب بس وهو بالانتظار")
    lv.status, lv.canceled_at = "canceled", _now()
    await db.commit()
    return (await _outs(db, [lv]))[0]


# ---------------------------------------------------------------- the approver

async def _approver(db: AsyncSession, user: UserResponse) -> Optional[set]:
    await require_feature(db, user, "leaves_approve")
    return await _team(db, user)


@router.get("/requests/pending")
async def pending(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    team = await _approver(db, current_user)
    me_rep = await _my_rep(db, current_user)
    q = select(LeaveRequests).where(LeaveRequests.status == "pending").order_by(LeaveRequests.start_date, LeaveRequests.id)
    rows = [r for r in (await db.execute(q)).scalars().all()
            if (team is None or r.representative_id in team) and not (me_rep and r.representative_id == me_rep.id)]
    outs = await _outs(db, rows)
    for o, r in zip(outs, rows):
        o.update(await summary(db, r))
    return outs


@router.get("/requests/team")
async def team_requests(status: Optional[str] = Query(None), db: AsyncSession = Depends(get_db),
                        current_user: UserResponse = Depends(get_current_user)):
    """Decided requests of the team (latest first), for the record."""
    await ensure_tables(db)
    team = await _approver(db, current_user)
    q = select(LeaveRequests).order_by(LeaveRequests.id.desc()).limit(200)
    if status:
        q = q.where(LeaveRequests.status == status)
    rows = [r for r in (await db.execute(q)).scalars().all() if team is None or r.representative_id in team]
    return await _outs(db, rows)


async def _cover_candidates(db: AsyncSession, rep: Representatives, team: Optional[set]) -> List[Representatives]:
    kind = plan_kind(rep.role)
    reps = (await db.execute(select(Representatives).where(Representatives.role.in_(("rep", "sales", "scientific")))
                             .order_by(Representatives.name))).scalars().all()
    return [r for r in reps if r.id != rep.id and plan_kind(r.role) == kind and r.user_id and (team is None or r.id in team)]


@router.get("/requests/{leave_id}/cover-candidates")
async def cover_candidates(leave_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    team = await _approver(db, current_user)
    lv = await db.get(LeaveRequests, leave_id)
    if not lv or (team is not None and lv.representative_id not in team):
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    rep = await db.get(Representatives, lv.representative_id)
    return [{"id": r.id, "name": r.name} for r in await _cover_candidates(db, rep, team)]


class DecideIn(BaseModel):
    decision: str  # approve | reject
    note: Optional[str] = None
    coverage: Optional[str] = None  # postpone | transfer
    cover_rep_id: Optional[int] = None


@router.post("/requests/{leave_id}/decide")
async def decide(leave_id: int, data: DecideIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    team = await _approver(db, current_user)
    lv = await db.get(LeaveRequests, leave_id)
    if not lv:
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    if team is not None and lv.representative_id not in team:
        raise HTTPException(status_code=403, detail="هذا المندوب ليس من فريقك")
    me_rep = await _my_rep(db, current_user)
    if me_rep and me_rep.id == lv.representative_id:
        raise HTTPException(status_code=403, detail="ما تگدر تقرر على طلبك أنت")
    if lv.status != "pending":
        raise HTTPException(status_code=409, detail="هذا الطلب مو بالانتظار")
    if data.decision not in ("approve", "reject"):
        raise HTTPException(status_code=422, detail="القرار: موافقة أو رفض")
    rep = await db.get(Representatives, lv.representative_id)
    note = (data.note or "").strip()[:MAX_REASON] or None
    result: dict = {}
    if data.decision == "approve":
        if lv.end_date < today_baghdad():
            raise HTTPException(status_code=409, detail="أيام هذا الطلب فاتت — ارفضه أو خلي المندوب يطلب من جديد")
        if data.coverage not in ("postpone", "transfer"):
            raise HTTPException(status_code=422, detail="اختار شنو يصير بزبائن أيام الإجازة: تأجيل أو نقل لمندوب ثاني")
        cover = None
        if data.coverage == "transfer":
            cover = await db.get(Representatives, data.cover_rep_id) if data.cover_rep_id else None
            if not cover or cover.id not in {r.id for r in await _cover_candidates(db, rep, team)}:
                raise HTTPException(status_code=422, detail="اختار مندوب من نفس النوع ومن فريقك")
            if (await db.execute(select(LeaveRequests.id).where(
                    LeaveRequests.representative_id == cover.id, LeaveRequests.status == "approved",
                    LeaveRequests.start_date <= lv.end_date, LeaveRequests.end_date >= lv.start_date).limit(1))).first():
                raise HTTPException(status_code=409, detail=f"{cover.name} هم بإجازة بهاي الأيام")
        overlap = (await db.execute(select(LeaveRequests.id).where(
            LeaveRequests.representative_id == lv.representative_id, LeaveRequests.status == "approved",
            LeaveRequests.id != lv.id, LeaveRequests.start_date <= lv.end_date, LeaveRequests.end_date >= lv.start_date).limit(1))).first()
        if overlap:
            raise HTTPException(status_code=409, detail="عنده إجازة موافق عليها بنفس الأيام")
        lv.status, lv.coverage, lv.cover_rep_id = "approved", data.coverage, cover.id if cover else None
        lv.decided_at, lv.decided_by, lv.manager_note = _now(), str(current_user.id), note
        lv.decided_by_name = await _actor_name(db, current_user)
        result = await apply_approval(db, lv, rep, data.coverage, cover, current_user)
        how = "تتأجل زياراتها ومواعيدها لأول أيام رجوعك" if data.coverage == "postpone" else f"ينقل زبائنها لـ {cover.name}"
        await _notify(db, [lv.rep_user_id], "leave_decided", lv, f"تمت الموافقة على إجازتك {_span_text(lv)} — {how}" + (f" ({note})" if note else ""))
        if cover:
            await _notify(db, [cover.user_id], "leave_decided", lv,
                          f"نُقل لك زبائن {rep.name} خلال إجازته {_span_text(lv)}: {result['moved_calls']} زيارة و{result['moved_appointments']} موعد تحصيل")
    else:
        lv.status, lv.decided_at, lv.decided_by, lv.manager_note = "rejected", _now(), str(current_user.id), note
        lv.decided_by_name = await _actor_name(db, current_user)
        await _notify(db, [lv.rep_user_id], "leave_decided", lv, f"رُفض طلب إجازتك {_span_text(lv)}" + (f": {note}" if note else ""))
    await db.commit()
    out = (await _outs(db, [lv]))[0]
    out.update(result)
    return out


async def _actor_name(db: AsyncSession, user: UserResponse) -> Optional[str]:
    from models.app_users import App_users

    name = (await db.execute(select(App_users.name).where(App_users.user_id == str(user.id)))).scalars().first()
    if not name:
        rep = await _my_rep(db, user)
        name = rep.name if rep else None
    return name or getattr(user, "name", None) or getattr(user, "email", None)


# ---------------------------------------------------------------- calendar

@router.get("/calendar")
async def leave_calendar(month: str = Query(..., description="YYYY-MM"), db: AsyncSession = Depends(get_db),
                         current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    try:
        y, m = (int(x) for x in month.split("-"))
        first = date(y, m, 1)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="الشهر بصيغة YYYY-MM")
    last = date(y, m, calendar.monthrange(y, m)[1])
    if await _can(db, current_user, "leaves_approve"):
        team = await _team(db, current_user)
    else:  # a rep sees his own leave and the holidays
        rep = await _my_rep(db, current_user)
        team = {rep.id} if rep else set()
    rows = [r for r in (await db.execute(select(LeaveRequests).where(
        LeaveRequests.status.in_(("pending", "approved")), LeaveRequests.start_date <= last,
        LeaveRequests.end_date >= first))).scalars().all() if team is None or r.representative_id in team]
    names = await _names(db, [r.representative_id for r in rows])
    hol = await holidays_between(db, first, last)
    days: Dict[str, dict] = {}
    for i in range((last - first).days + 1):
        d = first + timedelta(days=i)
        entry = {"friday": d.weekday() == 4, "holiday": hol.get(d), "leaves": []}
        for r in rows:
            if r.start_date <= d <= r.end_date:
                entry["leaves"].append({"id": r.id, "rep_name": names.get(r.representative_id), "kind": r.kind,
                                        "kind_label": KINDS.get(r.kind, r.kind), "status": r.status})
        days[d.isoformat()] = entry
    return {"month": f"{y:04d}-{m:02d}", "days": days}


# ---------------------------------------------------------------- company holidays

@router.get("/holidays")
async def list_holidays(year: Optional[int] = Query(None), db: AsyncSession = Depends(get_db),
                        current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    y = year or today_baghdad().year
    rows = (await db.execute(select(CompanyHolidays).where(
        CompanyHolidays.deleted_at.is_(None), CompanyHolidays.day >= date(y, 1, 1), CompanyHolidays.day <= date(y, 12, 31))
        .order_by(CompanyHolidays.day))).scalars().all()
    return [{"id": h.id, "day": h.day.isoformat(), "name": h.name} for h in rows]


class HolidayIn(BaseModel):
    start_date: str
    end_date: Optional[str] = None
    name: str


@router.post("/holidays", status_code=201)
async def add_holidays(data: HolidayIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    await require_feature(db, current_user, "holidays_manage")
    start = _day(data.start_date)
    end = _day(data.end_date) if data.end_date else start
    name = (data.name or "").strip()[:100]
    if not name:
        raise HTTPException(status_code=422, detail="اكتب اسم العطلة (مثلاً عيد الفطر)")
    if end < start or (end - start).days + 1 > MAX_HOLIDAY_DAYS:
        raise HTTPException(status_code=422, detail=f"العطلة من يوم لـ {MAX_HOLIDAY_DAYS} يوم")
    have = set(await holidays_between(db, start, end))
    added = []
    for i in range((end - start).days + 1):
        d = start + timedelta(days=i)
        if d in have:
            continue
        h = CompanyHolidays(day=d, name=name, created_by=str(current_user.id), created_at=_now())
        db.add(h)
        added.append(h)
    await db.commit()
    return [{"id": h.id, "day": h.day.isoformat(), "name": h.name} for h in added]


@router.post("/holidays/{holiday_id}/delete")
async def delete_holiday(holiday_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await ensure_tables(db)
    await require_feature(db, current_user, "holidays_manage")
    h = await db.get(CompanyHolidays, holiday_id)
    if not h or h.deleted_at is not None:
        raise HTTPException(status_code=404, detail="العطلة غير موجودة")
    h.deleted_at, h.deleted_by = _now(), str(current_user.id)
    await db.commit()
    return {"ok": True}
