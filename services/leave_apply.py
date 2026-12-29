"""What a leave's days hold (plan calls, collection appointments) and what its approval does to them:
postpone to the working days after the return, or hand over to another rep. Only rows of the leave's
own days are touched; every change is recorded (leave_plan_moves, appointment_moves)."""
from datetime import date, timedelta
from typing import Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.cycle import Cycle_day_items
from models.debts import Debts
from models.leaves import AppointmentMoves, LeavePlanMoves, LeaveRequests
from models.representatives import Representatives
from schemas.auth import UserResponse
from services.leave_days import holidays_between, leave_days_of, next_working_days, working_days_between

LOOKAHEAD_DAYS = 90  # how far after the return the postponed days may land


async def leave_items(db: AsyncSession, leave: LeaveRequests) -> List[Cycle_day_items]:
    """The rep's open plan calls on the leave's days."""
    return list((await db.execute(select(Cycle_day_items).where(
        Cycle_day_items.representative_id == leave.representative_id,
        Cycle_day_items.plan_date >= leave.start_date.isoformat(),
        Cycle_day_items.plan_date <= leave.end_date.isoformat(),
        Cycle_day_items.status == "open"))).scalars().all())


async def leave_appointments(db: AsyncSession, leave: LeaveRequests) -> List[dict]:
    from services.cycle_plan import own_appointments_between

    if not leave.rep_user_id:
        return []
    return await own_appointments_between(db, leave.rep_user_id, leave.start_date, leave.end_date)


async def owed_by_pharmacy(db: AsyncSession, pharmacy_ids: List[int]) -> Dict[int, float]:
    if not pharmacy_ids:
        return {}
    rows = (await db.execute(select(Debts.pharmacy_id, func.sum(Debts.remaining_amount)).where(
        Debts.pharmacy_id.in_(pharmacy_ids), Debts.deleted_at.is_(None), Debts.remaining_amount > 0)
        .group_by(Debts.pharmacy_id))).all()
    return {pid: round(float(total or 0), 2) for pid, total in rows}


async def summary(db: AsyncSession, leave: LeaveRequests) -> dict:
    """For the manager's decision: working days, planned calls, appointments and what they owe."""
    holidays = set(await holidays_between(db, leave.start_date, leave.end_date))
    items = await leave_items(db, leave)
    appts = await leave_appointments(db, leave)
    owed = await owed_by_pharmacy(db, list({a["pharmacy_id"] for a in appts}))
    seen = set()
    total = 0.0
    for a in appts:
        a["amount"] = owed.get(a["pharmacy_id"], 0.0)
        if a["pharmacy_id"] not in seen:
            seen.add(a["pharmacy_id"])
            total += a["amount"]
    return {
        "working_days": len(working_days_between(leave.start_date, leave.end_date, holidays)),
        "planned_calls": sum(1 for i in items if not i.backup),
        "appointments": [{"pharmacy_id": a["pharmacy_id"], "pharmacy_name": a["pharmacy_name"],
                          "date": a["date"].isoformat(), "amount": a["amount"]} for a in appts],
        "appointments_total": round(total, 2),
    }


async def return_days(db: AsyncSession, leave: LeaveRequests, n: int) -> List[date]:
    """The first n working days after the leave: not Friday, not a holiday, not another leave of the rep."""
    after = leave.end_date
    horizon = after + timedelta(days=LOOKAHEAD_DAYS)
    off = set(await holidays_between(db, after, horizon))
    off |= {d for d, lv in (await leave_days_of(db, leave.representative_id, after, horizon)).items() if lv.id != leave.id}
    return next_working_days(after, max(n, 1), off)


def _item_dict(i: Cycle_day_items, extra_tag: Optional[str] = None) -> dict:
    tags = [t for t in (i.tags or "").split(",") if t]
    if extra_tag and extra_tag not in tags:
        tags.append(extra_tag)
    return {"kind": i.kind, "id": i.customer_id, "reason": i.reason, "tags": tags, "code": i.code,
            "amount": i.amount, "appointment_date": i.appointment_date, "need_by": i.need_by}


async def _has_row(db: AsyncSession, rep_id: int, day: str, kind: str, customer_id: int) -> bool:
    return (await db.execute(select(Cycle_day_items.id).where(
        Cycle_day_items.representative_id == rep_id, Cycle_day_items.plan_date == day,
        Cycle_day_items.kind == kind, Cycle_day_items.customer_id == customer_id))).first() is not None


async def apply_approval(db: AsyncSession, leave: LeaveRequests, rep: Representatives, coverage: str,
                         cover: Optional[Representatives], user: UserResponse) -> dict:
    """Postpone or hand over the leave days' calls and appointments. Caller commits."""
    from routers.cycle_day import _new_item

    holidays = set(await holidays_between(db, leave.start_date, leave.end_date))
    leave_work = working_days_between(leave.start_date, leave.end_date, holidays)
    position = {d.isoformat(): k for k, d in enumerate(leave_work)}
    items = await leave_items(db, leave)
    appts = await leave_appointments(db, leave)
    moved_calls = moved_appts = 0

    if coverage == "postpone":
        back = await return_days(db, leave, len(leave_work))
        for i in items:
            to = back[min(position.get(i.plan_date, 0), len(back) - 1)].isoformat()
            new_id = None
            if not await _has_row(db, rep.id, to, i.kind, i.customer_id):
                row = _new_item(rep, date.fromisoformat(to), _item_dict(i, "leave"), i.shift, True, 0, user, reason="postponed", backup=bool(i.backup))
                db.add(row)
                await db.flush()
                new_id = row.id
            i.status, i.postponed_to = "postponed", to
            i.note = ((i.note + " — ") if i.note else "") + "أُجّلت (إجازة)"
            db.add(LeavePlanMoves(leave_id=leave.id, item_id=i.id, action="postponed", new_item_id=new_id))
            moved_calls += 1
        first_back = back[0]
        for a in appts:
            db.add(AppointmentMoves(log_id=a["log_id"], original_date=a["original_date"], new_date=first_back,
                                    new_user_id=leave.rep_user_id, leave_id=leave.id))
            moved_appts += 1
    else:  # transfer
        for i in items:
            new_id = None
            if not await _has_row(db, cover.id, i.plan_date, i.kind, i.customer_id):
                row = _new_item(cover, date.fromisoformat(i.plan_date), _item_dict(i, "leave_cover"), i.shift, True, 0, user, backup=bool(i.backup))
                db.add(row)
                await db.flush()
                new_id = row.id
            i.status = "skipped"
            i.note = ((i.note + " — ") if i.note else "") + f"نُقلت لـ {cover.name} (إجازة)"
            db.add(LeavePlanMoves(leave_id=leave.id, item_id=i.id, action="transferred", new_item_id=new_id))
            moved_calls += 1
        for a in appts:
            db.add(AppointmentMoves(log_id=a["log_id"], original_date=a["original_date"], new_date=a["date"],
                                    new_user_id=str(cover.user_id), leave_id=leave.id))
            moved_appts += 1
    return {"moved_calls": moved_calls, "moved_appointments": moved_appts}
