"""Cycle Plan (permission page "cycle_plan"): the rep's monthly cycle by territory, the weekly plan
(one area per day, sent to the manager for approval) with a territory card for each day, and the
customer classification (Tier + Loyalty) the manager may override.

Two plans by rep kind: a sales rep (rep / sales) plans pharmacies, warehouses and points of sale; a
medical rep (scientific) plans doctors, with the pharmacies each doctor works with.

A rep works on his own plan; a manager reads and approves his team's (rep_id); other roles with
the page read anyone's. See services/cycle_plan.py and services/customer_classification.py."""
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.areas import Areas
from models.cycle import (
    CUSTOMER_TYPES, DAILY_VISITS_RANGE, LOYALTY, REP_ROLES, TIERS, Customer_classifications, Customer_types, Cycle_week_days,
    Cycle_weeks, Rep_daily_targets, plan_kind,
)
from models.doctor_calls import DoctorPharmacies
from models.doctors import Doctors
from core.data_guard import actor_label
from models.pharmacies import Pharmacies
from models.representatives import Representatives
from routers.coaching import _display_name, _rep_area_groups, _team_ids
from schemas.auth import UserResponse
from services.access import require_view_any
from services.area_scope import get_customer_scope
from services.coaching_brief import BAGHDAD
from services.customer_classification import classify, pharmacy_auto
from services.cycle_day import daily_target, month_adherence
from services.permission_check import has_permission
from services.cycle_plan import customer_types, doctor_links, get_settings, territory_card, territory_summaries
from services.shift_split import SHIFTS, describe, parse_day, rep_splits, save_rep_split
from services.shift_split import total as split_total, validate as validate_split

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/cycle", tags=["cycle-plan"])

PAGE = "cycle_plan"
SATURDAY = 5  # date.weekday()
WORK_DAYS = 6  # Saturday to Thursday


def _today() -> date:
    return datetime.now(timezone.utc).astimezone(BAGHDAD).date()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="تاريخ غير صحيح")


async def _target_rep(db: AsyncSession, user: UserResponse, rep_id: Optional[int]) -> Representatives:
    """The rep whose plan is read: a rep's own; a manager's team member; anyone for other roles."""
    role = await require_view_any(db, user, (PAGE,))
    me = (await db.execute(select(Representatives).where(Representatives.user_id == user.id))).scalars().first()
    if role in REP_ROLES:
        if not me or (rep_id is not None and rep_id != me.id):
            raise HTTPException(status_code=403, detail="هذه الخطة ليست لك")
        return me
    if rep_id is None:
        raise HTTPException(status_code=422, detail="اختر المندوب")
    if role == "manager":
        team = await _team_ids(db, user)
        if team is not None and rep_id not in team:
            raise HTTPException(status_code=403, detail="هذا المندوب ليس من فريقك")
    rep = await db.get(Representatives, rep_id)
    if not rep or not rep.user_id:
        raise HTTPException(status_code=404, detail="المندوب غير موجود")
    return rep


async def _area_ids_of(db: AsyncSession, rep: Representatives) -> Dict[int, dict]:
    return {g["id"]: g for g in await _rep_area_groups(db, rep.id)}


# ---------------------------------------------------------------- classification

@router.get("/classification")
async def get_classification(kind: str = Query("pharmacy"), db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The classes of the customers this user can see (a rep's / a manager's team / everyone)."""
    if kind not in ("pharmacy", "doctor"):
        raise HTTPException(status_code=422, detail="نوع غير معروف")
    await require_view_any(db, current_user, (PAGE,))
    scope = await get_customer_scope(db, current_user)
    model = Pharmacies if kind == "pharmacy" else Doctors
    q = select(model.id, model.name)
    if not scope.unrestricted:
        q = q.where(scope.customer_filter(model))
    rows = (await db.execute(q.order_by(model.name))).all()
    settings = await get_settings(db)
    cls = await classify(db, kind, [r[0] for r in rows], _today(), int(settings["credit_days"]))
    types = await customer_types(db, rows) if kind == "pharmacy" else {}
    return [dict(cls[i], name=name, kind=kind, customer_type=types.get(i)) for i, name in rows]


class ClassificationRequest(BaseModel):
    kind: str
    customer_id: int
    tier: Optional[str] = None
    loyalty: Optional[str] = None


async def _can_classify(db: AsyncSession, user: UserResponse, kind: str, customer_id: int) -> None:
    role = await require_view_any(db, user, (PAGE,))
    if role not in ("manager", "admin", None):
        raise HTTPException(status_code=403, detail="التصنيف يعدّله المدير")
    model = Pharmacies if kind == "pharmacy" else Doctors
    row = await db.get(model, customer_id)
    if row is None:
        raise HTTPException(status_code=404, detail="الزبون غير موجود")
    if role == "manager" and not (await get_customer_scope(db, user)).covers(row.area_id, row.representative_id):
        raise HTTPException(status_code=403, detail="هذا الزبون ليس ضمن فريقك")


@router.put("/classification")
async def set_classification(data: ClassificationRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    if data.kind not in ("pharmacy", "doctor"):
        raise HTTPException(status_code=422, detail="نوع غير معروف")
    if (data.tier and data.tier not in TIERS) or (data.loyalty and data.loyalty not in LOYALTY) or not (data.tier or data.loyalty):
        raise HTTPException(status_code=422, detail="اختر التصنيف (A/B/C) أو الولاء")
    await _can_classify(db, current_user, data.kind, data.customer_id)
    row = (await db.execute(select(Customer_classifications).where(
        Customer_classifications.kind == data.kind, Customer_classifications.customer_id == data.customer_id))).scalars().first()
    if row is None:
        row = Customer_classifications(kind=data.kind, customer_id=data.customer_id)
        db.add(row)
    if data.tier:
        row.tier = data.tier
    if data.loyalty:
        row.loyalty = data.loyalty
    row.set_by, row.set_at = current_user.id, _now()
    await db.commit()
    settings = await get_settings(db)
    return (await classify(db, data.kind, [data.customer_id], _today(), int(settings["credit_days"])))[data.customer_id]


@router.delete("/classification/{kind}/{customer_id}")
async def reset_classification(kind: str, customer_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Back to the computed class."""
    if kind not in ("pharmacy", "doctor"):
        raise HTTPException(status_code=422, detail="نوع غير معروف")
    await _can_classify(db, current_user, kind, customer_id)
    row = (await db.execute(select(Customer_classifications).where(
        Customer_classifications.kind == kind, Customer_classifications.customer_id == customer_id))).scalars().first()
    if row is not None:
        await db.delete(row)
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- monthly overview, territory card

@router.get("/overview")
async def cycle_overview(
    month: Optional[str] = Query(None),
    rep_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """The cycle by territory: accounts, visits required by tier vs done, coverage, A/B accounts
    overdue for a visit, and what is due for collection."""
    rep = await _target_rep(db, current_user, rep_id)
    today = _today()
    if month:
        try:
            y, m = (int(x) for x in month.split("-"))
            day = date(y, m, 1)
        except ValueError:
            raise HTTPException(status_code=422, detail="الشهر بصيغة YYYY-MM")
        day = today if (y, m) == (today.year, today.month) else (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    else:
        day = today
    settings = await get_settings(db)
    auto = await pharmacy_auto(db, today, int(settings["credit_days"]))
    groups = list((await _area_ids_of(db, rep)).values())
    # an area of the rep lying inside another of his areas is counted with that one, not twice
    top = [g for g in groups if not any(h is not g and g["id"] in h["area_ids"] for h in groups)]
    areas = []
    kind = plan_kind(rep.role)
    sums = await territory_summaries(db, rep.user_id, top, day, settings, auto, kind)
    for g in top:
        c = sums[g["id"]]["coverage"]
        areas.append({
            "area_id": g["id"], "name": g["name"], "accounts": c["accounts"], "visited": c["visited"],
            "required_visits": c["required_visits"], "done_visits": c["done_visits"],
            "coverage_pct": round(c["visited"] / c["accounts"] * 100, 1) if c["accounts"] else None,
            "overdue_priority": sums[g["id"]]["overdue_priority"],
            "collections_due": sums[g["id"]]["collections_due"],
            "overdue_amount": sums[g["id"]]["overdue_amount"],
        })
    tot = lambda k: sum(a[k] for a in areas)  # noqa: E731
    first = day.replace(day=1)
    adh = await month_adherence(db, rep.id, rep.user_id, first, min(day, today)) if first <= today else None
    return {
        "rep_id": rep.id, "rep_name": rep.name, "plan_kind": kind, "month": f"{day.year}-{day.month:02d}",
        "areas": areas,
        "plan_areas": [{"area_id": g["id"], "name": g["name"]} for g in groups],  # every area a day can go to
        "totals": {"accounts": tot("accounts"), "visited": tot("visited"), "required_visits": tot("required_visits"),
                   "done_visits": tot("done_visits"), "collections_due": tot("collections_due"),
                   "overdue_amount": round(tot("overdue_amount"), 2)},
        "adherence": adh,  # the month's daily call plans: planned calls kept
        "daily_target": await _target_of(db, rep.id, settings) if kind == "sales" else None,
        "settings": settings,
    }


@router.get("/plan-areas")
async def cycle_plan_areas(rep_id: Optional[int] = Query(None), db: AsyncSession = Depends(get_db),
                           current_user: UserResponse = Depends(get_current_user)):
    """The areas a day of the rep can go to: what the weekly and daily plans need, without waiting
    for the month overview."""
    rep = await _target_rep(db, current_user, rep_id)
    return {"rep_id": rep.id, "plan_kind": plan_kind(rep.role),
            "areas": [{"area_id": g["id"], "name": g["name"]} for g in (await _area_ids_of(db, rep)).values()]}


@router.get("/territory")
async def cycle_territory(
    area_id: int = Query(...),
    date_: str = Query(..., alias="date"),
    rep_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """The territory intelligence card of one of the rep's areas on a day."""
    rep = await _target_rep(db, current_user, rep_id)
    groups = await _area_ids_of(db, rep)
    allowed = {a for g in groups.values() for a in g["area_ids"]}
    if area_id not in allowed:
        raise HTTPException(status_code=403, detail="المنطقة ليست من مناطق المندوب")
    area_ids = groups[area_id]["area_ids"] if area_id in groups else [area_id]
    settings = await get_settings(db)
    card = await territory_card(db, rep.user_id, area_ids, _day(date_), settings, kind=plan_kind(rep.role))
    name = (await db.execute(select(Areas.name).where(Areas.id == area_id))).scalar()
    return {"area_id": area_id, "area_name": name, "date": date_, **card}


# ---------------------------------------------------------------- weekly plan + approval

async def _week_out(db: AsyncSession, w: Optional[Cycle_weeks], rep: Representatives, week_start: str) -> dict:
    days = []
    if w is not None:
        rows = (await db.execute(select(Cycle_week_days).where(Cycle_week_days.week_id == w.id).order_by(Cycle_week_days.plan_date))).scalars().all()
        names = dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_({d.area_id for d in rows} or {-1})))).all())
        own = {d.plan_date: parse_day(d.shift_split) for d in rows}
        ids = {p[s]["area_id"] for p in own.values() if p and not p.get("none") for s in SHIFTS if p[s]["area_id"]}
        names.update(dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_(ids or {-1})))).all()))
        days = [{"plan_date": d.plan_date, "area_id": d.area_id, "area_name": names.get(d.area_id), "note": d.note,
                 "shift_split": (own[d.plan_date] if own[d.plan_date].get("none") else describe(own[d.plan_date], names)) if own[d.plan_date] else None}
                for d in rows]
    rule = (await rep_splits(db, [rep.id])).get(rep.id) if plan_kind(rep.role) == "sales" else None
    if rule:
        rule = describe(rule, dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_(
            {rule[s]["area_id"] for s in SHIFTS if rule[s]["area_id"]} or {-1})))).all()))
    return {
        "plan_kind": plan_kind(rep.role), "rep_split": rule,
        "id": w.id if w else None, "representative_id": rep.id, "rep_name": rep.name, "week_start": week_start,
        "status": w.status if w else "draft", "days": days,
        "submitted_at": w.submitted_at if w else None, "decided_at": w.decided_at if w else None,
        "approved_by_name": (await _display_name(db, w.decided_by)) if w and w.decided_by else None,
        "manager_note": w.manager_note if w else None,
    }


def _saturday(value: str) -> date:
    d = _day(value)
    if d.weekday() != SATURDAY:
        raise HTTPException(status_code=422, detail="الأسبوع يبدأ يوم السبت")
    return d


async def _week(db: AsyncSession, rep_id: int, week_start: str) -> Optional[Cycle_weeks]:
    return (await db.execute(select(Cycle_weeks).where(
        Cycle_weeks.representative_id == rep_id, Cycle_weeks.week_start == week_start))).scalars().first()


@router.get("/weeks")
async def get_week(week_start: str = Query(...), rep_id: Optional[int] = Query(None), db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    rep = await _target_rep(db, current_user, rep_id)
    ws = _saturday(week_start).isoformat()
    return await _week_out(db, await _week(db, rep.id, ws), rep, ws)


class WeekDayRequest(BaseModel):
    plan_date: str
    area_id: Optional[int] = None  # None removes the day
    note: Optional[str] = Field(None, max_length=300)
    rep_id: Optional[int] = None  # a manager changing a rep's plan


async def _my_rep(db: AsyncSession, user: UserResponse) -> Representatives:
    role = await require_view_any(db, user, (PAGE,))
    me = (await db.execute(select(Representatives).where(Representatives.user_id == user.id))).scalars().first()
    if role not in REP_ROLES or not me:
        raise HTTPException(status_code=403, detail="المندوب يضع خطته، والمدير يعتمدها")
    return me


async def _manager_change_day(db: AsyncSession, user: UserResponse, ws: date, d: date, data: WeekDayRequest) -> dict:
    """A manager (or admin) sets a day of the rep's plan from today on, the day marked with his name.
    A plan the rep made keeps its status; a week the rep has not planned is started by the manager as
    approved (he decided it, nothing waits for approval)."""
    rep = await _target_rep(db, user, data.rep_id)
    if d < _today():
        raise HTTPException(status_code=422, detail="هذا اليوم فات — يتغير من اليوم وطالع")
    if data.area_id is not None:
        allowed = {a for g in (await _area_ids_of(db, rep)).values() for a in g["area_ids"]}
        if data.area_id not in allowed:
            raise HTTPException(status_code=422, detail="المنطقة ليست من مناطق المندوب")
    w = await _week(db, rep.id, ws.isoformat())
    if w is None:
        if data.area_id is None:
            return await _week_out(db, None, rep, ws.isoformat())
        w = Cycle_weeks(representative_id=rep.id, rep_user_id=rep.user_id, week_start=ws.isoformat(),
                        status="approved", decided_by=user.id, decided_at=_now())
        db.add(w)
        await db.flush()
    row = (await db.execute(select(Cycle_week_days).where(Cycle_week_days.week_id == w.id, Cycle_week_days.plan_date == d.isoformat()))).scalars().first()
    note = f"غيّرها {await _display_name(db, user.id) or 'المدير'}"
    if data.area_id is None:
        if row is not None:
            await db.delete(row)
    elif row is None:
        db.add(Cycle_week_days(week_id=w.id, plan_date=d.isoformat(), area_id=data.area_id, note=note))
    elif row.area_id != data.area_id:
        row.area_id, row.note = data.area_id, note
    await db.commit()
    return await _week_out(db, w, rep, ws.isoformat())


@router.put("/weeks/{week_start}/days")
async def set_week_day(week_start: str, data: WeekDayRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    ws = _saturday(week_start)
    d = _day(data.plan_date)
    if not 0 <= (d - ws).days < WORK_DAYS:
        raise HTTPException(status_code=422, detail="اليوم خارج هذا الأسبوع")
    role = await require_view_any(db, current_user, (PAGE,))
    if role not in REP_ROLES:
        if role not in ("manager", "admin", None):
            raise HTTPException(status_code=403, detail="المندوب يضع خطته، والمدير يعتمدها")
        return await _manager_change_day(db, current_user, ws, d, data)
    rep = await _my_rep(db, current_user)
    if data.area_id is not None:
        allowed = {a for g in (await _area_ids_of(db, rep)).values() for a in g["area_ids"]}
        if data.area_id not in allowed:
            raise HTTPException(status_code=422, detail="المنطقة ليست من مناطقك")
    w = await _week(db, rep.id, ws.isoformat())
    if w is None:
        w = Cycle_weeks(representative_id=rep.id, rep_user_id=rep.user_id, week_start=ws.isoformat(), status="draft")
        db.add(w)
        await db.flush()
    if w.status not in ("draft", "rejected"):
        raise HTTPException(status_code=409, detail="الخطة مرسلة للاعتماد، لا يمكن تعديلها")
    row = (await db.execute(select(Cycle_week_days).where(Cycle_week_days.week_id == w.id, Cycle_week_days.plan_date == d.isoformat()))).scalars().first()
    if data.area_id is None:
        if row is not None:
            await db.delete(row)
    elif row is None:
        db.add(Cycle_week_days(week_id=w.id, plan_date=d.isoformat(), area_id=data.area_id, note=(data.note or "").strip() or None))
    else:
        row.area_id, row.note = data.area_id, (data.note or "").strip() or None
    await db.commit()
    return await _week_out(db, w, rep, ws.isoformat())


@router.post("/weeks/{week_start}/submit")
async def submit_week(week_start: str, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    ws = _saturday(week_start).isoformat()
    rep = await _my_rep(db, current_user)
    w = await _week(db, rep.id, ws)
    if w is None or not (await db.execute(select(Cycle_week_days.id).where(Cycle_week_days.week_id == w.id))).first():
        raise HTTPException(status_code=422, detail="حدّد منطقة يوم واحد على الأقل")
    if w.status not in ("draft", "rejected"):
        raise HTTPException(status_code=409, detail="الخطة مرسلة مسبقاً")
    w.status, w.submitted_at = "submitted", _now()
    await db.commit()
    return await _week_out(db, w, rep, ws)


@router.get("/approvals")
async def pending_approvals(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Weekly plans waiting for this manager (his team), or for an admin (everyone)."""
    role = await require_view_any(db, current_user, (PAGE,))
    if role not in ("manager", "admin", None):
        raise HTTPException(status_code=403, detail="الاعتماد للمدير")
    q = select(Cycle_weeks).where(Cycle_weeks.status == "submitted")
    team = await _team_ids(db, current_user) if role == "manager" else None
    if team is not None:
        q = q.where(Cycle_weeks.representative_id.in_(team or [-1]))
    out = []
    for w in (await db.execute(q.order_by(Cycle_weeks.week_start, Cycle_weeks.id))).scalars().all():
        rep = await db.get(Representatives, w.representative_id)
        out.append(await _week_out(db, w, rep, w.week_start))
    return out


class DecisionRequest(BaseModel):
    note: Optional[str] = Field(None, max_length=500)


async def _decide(db: AsyncSession, user: UserResponse, week_id: int, status: str, note: Optional[str]) -> dict:
    role = await require_view_any(db, user, (PAGE,))
    if role not in ("manager", "admin", None):
        raise HTTPException(status_code=403, detail="الاعتماد للمدير")
    w = await db.get(Cycle_weeks, week_id)
    if w is None:
        raise HTTPException(status_code=404, detail="الخطة غير موجودة")
    if role == "manager":
        team = await _team_ids(db, user)
        if team is not None and w.representative_id not in team:
            raise HTTPException(status_code=403, detail="هذا المندوب ليس من فريقك")
    if w.status != "submitted":
        raise HTTPException(status_code=409, detail="الخطة ليست بانتظار الاعتماد")
    w.status, w.decided_by, w.decided_at = status, user.id, _now()
    w.manager_note = (note or "").strip() or None
    await db.commit()
    rep = await db.get(Representatives, w.representative_id)
    return await _week_out(db, w, rep, w.week_start)


@router.post("/weeks/{week_id}/approve")
async def approve_week(week_id: int, data: DecisionRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    return await _decide(db, current_user, week_id, "approved", data.note)


@router.post("/weeks/{week_id}/reject")
async def reject_week(week_id: int, data: DecisionRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    if not (data.note or "").strip():
        raise HTTPException(status_code=422, detail="اكتب سبب الإرجاع للمندوب")
    return await _decide(db, current_user, week_id, "rejected", data.note)


@router.get("/reps")
async def cycle_reps(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The reps whose plans this user may open (a manager's team, everyone for other roles)."""
    role = await require_view_any(db, current_user, (PAGE,))
    q = select(Representatives.id, Representatives.name, Representatives.role).where(Representatives.role.in_(REP_ROLES))
    if role in REP_ROLES:
        q = q.where(Representatives.user_id == current_user.id)
    elif role == "manager":
        team = await _team_ids(db, current_user)
        if team is not None:
            q = q.where(Representatives.id.in_(team or [-1]))
    return [{"representative_id": i, "name": n, "plan_kind": plan_kind(r)} for i, n, r in (await db.execute(q.order_by(Representatives.name))).all()]


# ---------------------------------------------------------------- customer types, doctor <-> pharmacy links

class CustomerTypeRequest(BaseModel):
    pharmacy_id: int
    customer_type: str


@router.put("/customer-type")
async def set_customer_type(data: CustomerTypeRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """A manager corrects a customer's type (pharmacy / warehouse / point of sale)."""
    if data.customer_type not in CUSTOMER_TYPES:
        raise HTTPException(status_code=422, detail="النوع: صيدلية أو مذخر أو نقطة بيع")
    await _can_classify(db, current_user, "pharmacy", data.pharmacy_id)
    row = await db.get(Customer_types, data.pharmacy_id)
    if row is None:
        db.add(Customer_types(pharmacy_id=data.pharmacy_id, customer_type=data.customer_type, set_by=current_user.id, set_at=_now()))
    else:
        row.customer_type, row.set_by, row.set_at = data.customer_type, current_user.id, _now()
    await db.commit()
    return {"pharmacy_id": data.pharmacy_id, "customer_type": data.customer_type}


async def _can_link(db: AsyncSession, user: UserResponse, doctor_id: int) -> None:
    """The medical rep of the doctor, or a manager / admin."""
    role = await require_view_any(db, user, (PAGE,))
    doctor = await db.get(Doctors, doctor_id)
    if doctor is None:
        raise HTTPException(status_code=404, detail="الطبيب غير موجود")
    if role == "scientific":
        me = (await db.execute(select(Representatives).where(Representatives.user_id == user.id))).scalars().first()
        mine = me and (doctor.representative_id == me.id or doctor.area_id in
                       {a for g in (await _rep_area_groups(db, me.id)) for a in g["area_ids"]})
        if not mine:
            raise HTTPException(status_code=403, detail="هذا الطبيب ليس من أطبائك")
    elif role not in ("manager", "admin", None):
        raise HTTPException(status_code=403, detail="ربط الطبيب بالصيدليات لمندوب الإعلام الطبي أو المدير")


@router.get("/doctor-links/{doctor_id}")
async def get_doctor_links(doctor_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await require_view_any(db, current_user, (PAGE,))
    return (await doctor_links(db, [doctor_id])).get(doctor_id, [])


class DoctorLinkRequest(BaseModel):
    doctor_id: int
    pharmacy_id: int


@router.post("/doctor-links")
async def add_doctor_link(data: DoctorLinkRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _can_link(db, current_user, data.doctor_id)
    if await db.get(Pharmacies, data.pharmacy_id) is None:
        raise HTTPException(status_code=422, detail="الصيدلية غير موجودة")
    row = (await db.execute(select(DoctorPharmacies).where(
        DoctorPharmacies.doctor_id == data.doctor_id, DoctorPharmacies.pharmacy_id == data.pharmacy_id))).scalars().first()
    if row is not None and row.deleted_at is None:
        raise HTTPException(status_code=409, detail="الصيدلية مربوطة بالطبيب مسبقاً")
    if row is not None:  # removed before: linked again
        row.deleted_at = row.deleted_by = None
        row.created_by, row.created_at = current_user.id, _now()
    else:
        db.add(DoctorPharmacies(doctor_id=data.doctor_id, pharmacy_id=data.pharmacy_id, created_by=current_user.id, created_at=_now()))
    await db.commit()
    return (await doctor_links(db, [data.doctor_id])).get(data.doctor_id, [])


@router.delete("/doctor-links/{doctor_id}/{pharmacy_id}")
async def remove_doctor_link(doctor_id: int, pharmacy_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _can_link(db, current_user, doctor_id)
    row = (await db.execute(select(DoctorPharmacies).where(
        DoctorPharmacies.doctor_id == doctor_id, DoctorPharmacies.pharmacy_id == pharmacy_id,
        DoctorPharmacies.deleted_at.is_(None)))).scalars().first()
    if row is not None:  # kept, marked removed
        row.deleted_at, row.deleted_by = _now(), actor_label()
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- daily visits per rep (his profile)

async def _target_of(db: AsyncSession, rep_id: int, settings: dict) -> int:
    """A sales rep's calls a day: the sum of his shifts when his day is split, else his daily visits."""
    rule = (await rep_splits(db, [rep_id])).get(rep_id)
    return split_total(rule) if rule else await daily_target(db, rep_id, settings)


class WeekSplitRequest(BaseModel):
    plan_date: str
    rep_id: Optional[int] = None
    mode: str  # rep: follow the rep's split | custom: this day's own split | none: one list
    split: Optional[dict] = None


@router.put("/weeks/{week_start}/split")
async def set_week_split(week_start: str, data: WeekSplitRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """A manager (or the admin) changes the morning/evening split of one day of a sales rep: its own
    split, the whole day one list, or back to the rep's standing split. The day needs its area first."""
    ws = _saturday(week_start)
    d = _day(data.plan_date)
    if not 0 <= (d - ws).days < WORK_DAYS:
        raise HTTPException(status_code=422, detail="اليوم خارج هذا الأسبوع")
    role = await require_view_any(db, current_user, (PAGE,))
    if role not in ("manager", "admin", None):
        raise HTTPException(status_code=403, detail="تقسيم اليوم يحدده المدير")
    rep = await _target_rep(db, current_user, data.rep_id)
    if plan_kind(rep.role) != "sales":
        raise HTTPException(status_code=422, detail="التقسيم لمندوب المبيعات")
    if d < _today():
        raise HTTPException(status_code=422, detail="هذا اليوم فات — يتغير من اليوم وطالع")
    w = await _week(db, rep.id, ws.isoformat())
    row = None if w is None else (await db.execute(select(Cycle_week_days).where(
        Cycle_week_days.week_id == w.id, Cycle_week_days.plan_date == d.isoformat()))).scalars().first()
    if row is None:
        raise HTTPException(status_code=422, detail="حدّد منطقة هذا اليوم أولاً")
    if data.mode == "rep":
        row.shift_split = None
    elif data.mode == "none":
        row.shift_split = json.dumps({"none": True})
    elif data.mode == "custom":
        try:
            split = validate_split(data.split or {})
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        allowed = {a for g in (await _area_ids_of(db, rep)).values() for a in g["area_ids"]}
        if any(split[s]["area_id"] not in allowed for s in SHIFTS if split[s]["area_id"]):
            raise HTTPException(status_code=422, detail="المنطقة ليست من مناطق المندوب")
        row.shift_split = json.dumps(split)
    else:
        raise HTTPException(status_code=422, detail="اختيار غير معروف")
    row.note = f"غيّر التقسيم {await _display_name(db, current_user.id) or 'المدير'}"
    await db.commit()
    return await _week_out(db, w, rep, ws.isoformat())


@router.get("/rep-targets")
async def get_rep_targets(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Each rep's daily visits as set in his profile (missing = the default), and the default."""
    await require_view_any(db, current_user, ("admin_users", PAGE))
    settings = await get_settings(db)
    rows = dict((await db.execute(select(Rep_daily_targets.representative_id, Rep_daily_targets.daily_visits))).all())
    splits = await rep_splits(db)
    return {"default": int(settings["daily_visits"]), "range": list(DAILY_VISITS_RANGE), "targets": {str(k): v for k, v in rows.items()},
            "splits": {str(k): v for k, v in splits.items()}}


class RepSplitRequest(BaseModel):
    split: Optional[dict] = None  # None: the day is one list again


@router.put("/rep-split/{rep_id}")
async def set_rep_split(rep_id: int, data: RepSplitRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """A sales rep's standing morning/evening split (e.g. warehouses in the morning, pharmacies in the
    evening): set from his profile by whoever may set his daily visits."""
    role = await require_view_any(db, current_user, ("admin_users", PAGE))
    if role in REP_ROLES:
        raise HTTPException(status_code=403, detail="التقسيم يحدده المدير")
    if role not in (None, "admin") and not await has_permission(db, role, "admin_users", "edit"):
        team = await _team_ids(db, current_user) if role == "manager" else []
        if team is not None and rep_id not in team:
            raise HTTPException(status_code=403, detail="التقسيم يحدده المدير أو من يعدّل الفريق")
    rep = await db.get(Representatives, rep_id)
    if rep is None:
        raise HTTPException(status_code=404, detail="المندوب غير موجود")
    if plan_kind(rep.role) != "sales":
        raise HTTPException(status_code=422, detail="التقسيم لمندوب المبيعات")
    split = None
    if data.split is not None:
        try:
            split = validate_split(data.split)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        allowed = {a for g in (await _area_ids_of(db, rep)).values() for a in g["area_ids"]}
        if any(split[s]["area_id"] not in allowed for s in SHIFTS if split[s]["area_id"]):
            raise HTTPException(status_code=422, detail="المنطقة ليست من مناطق المندوب")
    await save_rep_split(db, rep_id, split, current_user.id, _now())
    await db.commit()
    return {"representative_id": rep_id, "split": split}


class RepTargetRequest(BaseModel):
    daily_visits: Optional[int] = None  # None: back to the default


@router.put("/rep-targets/{rep_id}")
async def set_rep_target(rep_id: int, data: RepTargetRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Set from the rep's profile: by whoever may edit the team (admin_users), or his manager."""
    role = await require_view_any(db, current_user, ("admin_users", PAGE))
    if role not in (None, "admin") and not await has_permission(db, role, "admin_users", "edit"):
        team = await _team_ids(db, current_user) if role == "manager" else []
        if team is not None and rep_id not in team:
            raise HTTPException(status_code=403, detail="عدد الزيارات يحدده المدير أو من يعدّل الفريق")
    rep = await db.get(Representatives, rep_id)
    if rep is None:
        raise HTTPException(status_code=404, detail="المندوب غير موجود")
    lo, hi = DAILY_VISITS_RANGE
    if data.daily_visits is not None and not lo <= data.daily_visits <= hi:
        raise HTTPException(status_code=422, detail=f"عدد الزيارات اليومي من {lo} إلى {hi}")
    row = await db.get(Rep_daily_targets, rep_id)
    if data.daily_visits is None:
        if row is not None:
            await db.delete(row)
    elif row is None:
        db.add(Rep_daily_targets(representative_id=rep_id, daily_visits=data.daily_visits, set_by=current_user.id, set_at=_now()))
    else:
        row.daily_visits, row.set_by, row.set_at = data.daily_visits, current_user.id, _now()
    await db.commit()
    return {"representative_id": rep_id, "daily_visits": data.daily_visits}
