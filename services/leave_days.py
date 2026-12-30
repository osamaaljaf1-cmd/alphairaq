"""The one rule for days off: Friday (weekly), company holidays (everyone) and a rep's approved leave.
Every consumer (plan day, Auto-Fill, adherence, working days, visit saving) asks here."""
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Set

from fastapi import HTTPException
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.leaves import AppointmentMoves, CompanyHolidays, LeavePlanMoves, LeaveRequests

BAGHDAD = timezone(timedelta(hours=3))
FRIDAY = 4
MAX_DAYS = 30

KINDS: Dict[str, str] = {"annual": "اعتيادية", "sick": "مرضية", "emergency": "طارئة", "other": "غيرها"}
STATUSES: Dict[str, str] = {"pending": "بالانتظار", "approved": "موافق", "rejected": "مرفوض", "canceled": "ملغي"}
ON_LEAVE_MSG = "أنت بإجازة اليوم — ما تگدر تسجل زيارة"

_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    """The tables come with create_all at startup (core/database imports models.leaves); this is for the
    leave endpoints only, called first thing (it commits)."""
    global _ready
    if _ready:
        return
    conn = await db.connection()
    for model in (LeaveRequests, CompanyHolidays, AppointmentMoves, LeavePlanMoves):
        await conn.run_sync(lambda c, m=model: m.__table__.create(c, checkfirst=True))
    await db.commit()
    _ready = True


def today_baghdad() -> date:
    return datetime.now(BAGHDAD).date()


def is_working(day: date, off: Set[date]) -> bool:
    return day.weekday() != FRIDAY and day not in off


def working_days_between(first: date, last: date, off: Set[date]) -> List[date]:
    if last < first:
        return []
    days = (first + timedelta(days=i) for i in range((last - first).days + 1))
    return [d for d in days if is_working(d, off)]


def non_working_between(first: date, last: date, off: Set[date]) -> Set[date]:
    """The days of [first, last] that are a Friday or in ``off`` (holiday / leave)."""
    if last < first:
        return set()
    return {d for d in _span(first, last) if not is_working(d, off)}


def next_working_days(after: date, n: int, off: Set[date]) -> List[date]:
    out: List[date] = []
    d = after
    while len(out) < n:
        d += timedelta(days=1)
        if is_working(d, off):
            out.append(d)
    return out


def _span(first: date, last: date) -> Iterable[date]:
    return (first + timedelta(days=i) for i in range((last - first).days + 1))


async def holidays_between(db: AsyncSession, first: date, last: date) -> Dict[date, str]:
    rows = (await db.execute(select(CompanyHolidays.day, CompanyHolidays.name).where(
        CompanyHolidays.deleted_at.is_(None), CompanyHolidays.day >= first, CompanyHolidays.day <= last))).all()
    return {d: n for d, n in rows}


async def leave_days_of(db: AsyncSession, rep_id: int, first: date, last: date) -> Dict[date, LeaveRequests]:
    """The rep's approved leave days in [first, last] (every calendar day of the leave)."""
    rows = (await db.execute(select(LeaveRequests).where(
        LeaveRequests.representative_id == rep_id, LeaveRequests.status == "approved",
        LeaveRequests.start_date <= last, LeaveRequests.end_date >= first))).scalars().all()
    out: Dict[date, LeaveRequests] = {}
    for lv in rows:
        for d in _span(max(lv.start_date, first), min(lv.end_date, last)):
            out[d] = lv
    return out


async def off_days(db: AsyncSession, rep_id: Optional[int], first: date, last: date) -> Dict[date, str]:
    """{day: "leave" | "holiday"} over [first, last]; Friday is left to the caller. Leave wins."""
    out: Dict[date, str] = {d: "holiday" for d in await holidays_between(db, first, last)}
    if rep_id is not None:
        out.update({d: "leave" for d in await leave_days_of(db, rep_id, first, last)})
    return out


async def plan_off_days(db: AsyncSession, rep_id: int, first: date, last: date) -> Set[date]:
    """Days left out of plan adherence (every screen): Fridays, company holidays and the rep's approved
    leave, even when the daily plan has calls on them. Today stays in as it is."""
    if last < first:
        return set()
    return non_working_between(first, last, set(await off_days(db, rep_id, first, last)))


async def rep_working_days(db: AsyncSession, rep_id: int, first: date, last: date) -> int:
    """Saturday to Thursday over [first, last], minus company holidays and the rep's approved leave."""
    if last < first:
        return 0
    off = set(await off_days(db, rep_id, first, last))
    return len(working_days_between(first, last, off))


async def next_working_day(db: AsyncSession, after: date) -> date:
    """The first day after ``after`` that is neither a Friday nor a company holiday."""
    off = set(await holidays_between(db, after, after + timedelta(days=30)))
    return next_working_days(after, 1, off)[0]


async def on_leave(db: AsyncSession, rep_id: int, day: date) -> Optional[LeaveRequests]:
    return (await leave_days_of(db, rep_id, day, day)).get(day)


async def rep_id_of_user(db: AsyncSession, user_id: str) -> Optional[int]:
    from models.representatives import Representatives

    return (await db.execute(select(Representatives.id).where(Representatives.user_id == str(user_id))
                             .order_by(Representatives.id))).scalars().first()


async def require_not_on_leave(db: AsyncSession, user_id: str, day: Optional[date] = None) -> None:
    rep_id = await rep_id_of_user(db, user_id)
    if rep_id is not None and await on_leave(db, rep_id, day or today_baghdad()):
        raise HTTPException(status_code=409, detail=ON_LEAVE_MSG)
