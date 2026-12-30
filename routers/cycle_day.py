"""Daily Call Plan of the Cycle Plan (permission page "cycle_plan"): the calls of a rep's day, filled
by hand or by Auto-Fill, ticked off by his visit logs and payments, with planned vs unplanned calls
and the adherence. A sales rep's day is pharmacies and collections; a medical rep's is doctors, in
a morning and an evening shift. The rep edits his own days (today and later); a manager (or the
admin) can build and edit them too (fill, add, skip, postpone, remove), while starting the day, the
visits and the nearby replacement stay the rep's own field work.
When a call falls through, the nearest customer of the same territory that still needs a visit can
replace it (a reserve call, so the day's adherence keeps it).

See services/cycle_day.py."""
import logging
from datetime import date, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.areas import Areas
from models.cycle import Cycle_day_items, Cycle_days, Cycle_week_days, Cycle_weeks, plan_kind
from models.doctors import Doctors
from models.pharmacies import Pharmacies
from models.representatives import Representatives
from routers.cycle_plan import PAGE, REP_ROLES, _area_ids_of, _day, _my_rep, _now, _target_rep, _today
from services.access import require_view_any
from schemas.auth import UserResponse
from services.customer_classification import classify
from services.cycle_day import (
    PRIORITY, adherence, backup_count, candidates, capacity, daily_target, day_started, distance_m, locations, debt_names, fieldwork, item_state, pharmacy_keys, shifts_for,
)
from services.cycle_plan import bought_since, customer_types, doctor_links, get_settings
from services.shift_split import SHIFTS, day_split, describe, shift_of, total, type_fits

logger = logging.getLogger(__name__)

from services.leave_days import KINDS as LEAVE_KINDS, holidays_between, off_days, on_leave

router = APIRouter(prefix="/api/v1/cycle/day", tags=["cycle-plan"])

MAX_POSTPONE_DAYS = 14


async def _week_day(db: AsyncSession, rep_id: int, d: date) -> Optional[dict]:
    """The area the rep's weekly plan gives this day, with the week's status."""
    row = (await db.execute(
        select(Cycle_week_days.area_id, Cycle_weeks.status, Areas.name)
        .join(Cycle_weeks, Cycle_weeks.id == Cycle_week_days.week_id)
        .join(Areas, Areas.id == Cycle_week_days.area_id, isouter=True)
        .where(Cycle_weeks.representative_id == rep_id, Cycle_week_days.plan_date == d.isoformat())
    )).first()
    return {"area_id": row[0], "week_status": row[1], "area_name": row[2]} if row else None


async def _plan_rep(db: AsyncSession, user: UserResponse, rep_id: Optional[int]) -> Representatives:
    """Whose day plan is edited: a rep's own; a manager's team member or, for the admin, anyone."""
    role = await require_view_any(db, user, (PAGE,))
    if role in REP_ROLES:
        return await _my_rep(db, user)
    if role not in ("manager", "admin", None):
        raise HTTPException(status_code=403, detail="خطة اليوم يعدلها المندوب أو المدير")
    return await _target_rep(db, user, rep_id)


async def _area_scope(db: AsyncSession, rep: Representatives, area_id: int) -> List[int]:
    groups = await _area_ids_of(db, rep)
    if area_id not in {a for g in groups.values() for a in g["area_ids"]}:
        raise HTTPException(status_code=422, detail="المنطقة ليست من مناطق المندوب")
    return groups[area_id]["area_ids"] if area_id in groups else [area_id]


async def _split_of(db: AsyncSession, rep: Representatives, d: date) -> tuple[Optional[dict], Optional[str]]:
    """A sales rep's morning/evening split of the day, and where it comes from (services/shift_split.py)."""
    if plan_kind(rep.role) != "sales":
        return None, None
    return await day_split(db, rep.id, d)


async def _shift_areas(db: AsyncSession, rep: Representatives, split: dict, day_area: Optional[int]) -> Dict[str, List[int]]:
    """Each shift's area ids (its own area, else the day's), sub-areas included."""
    groups = await _area_ids_of(db, rep)
    out = {}
    for s in SHIFTS:
        aid = split[s]["area_id"] or day_area
        out[s] = (groups[aid]["area_ids"] if aid in groups else [aid]) if aid else []
    return out


async def _ptypes(db: AsyncSession, ids) -> Dict[int, str]:
    rows = (await db.execute(select(Pharmacies.id, Pharmacies.name).where(Pharmacies.id.in_(list(ids) or [-1])))).all()
    return await customer_types(db, rows)


async def _items(db: AsyncSession, rep_id: int, d: date) -> List[Cycle_day_items]:
    return list((await db.execute(select(Cycle_day_items).where(
        Cycle_day_items.representative_id == rep_id, Cycle_day_items.plan_date == d.isoformat()
    ).order_by(Cycle_day_items.sort_order, Cycle_day_items.id))).scalars().all())


async def _names(db: AsyncSession, kind: str, ids) -> Dict[int, tuple]:
    """id -> (name, area_id, area_name)"""
    model = Pharmacies if kind == "pharmacy" else Doctors
    rows = (await db.execute(select(model.id, model.name, model.area_id, Areas.name).join(
        Areas, Areas.id == model.area_id, isouter=True).where(model.id.in_(list(ids) or [-1])))).all()
    return {i: (n, a, an) for i, n, a, an in rows}


async def _day_out(db: AsyncSession, user: UserResponse, rep: Representatives, d: date) -> dict:
    settings = await get_settings(db)
    kind = plan_kind(rep.role)
    items = await _items(db, rep.id, d)
    started = await day_started(db, rep.id, rep.user_id, d)
    visits, paid = await fieldwork(db, rep.user_id, d, d)
    in_plan = {(i.kind, i.customer_id) for i in items}
    extra = [(k, cid, v) for (day, k, cid), v in visits.items() if day == d and (k, cid) not in in_plan]
    ph_ids = {i.customer_id for i in items if i.kind == "pharmacy"} | {cid for k, cid, _ in extra if k == "pharmacy"}
    dr_ids = {i.customer_id for i in items if i.kind == "doctor"} | {cid for k, cid, _ in extra if k == "doctor"}
    names = {"pharmacy": await _names(db, "pharmacy", ph_ids), "doctor": await _names(db, "doctor", dr_ids)}
    keys = await pharmacy_keys(db, ph_ids)
    debt_of = await debt_names(db, {p: keys.get(p, []) for p in ph_ids})
    links = await doctor_links(db, list(dr_ids))
    bought = await bought_since(db, {l["pharmacy_id"] for ls in links.values() for l in ls}, _today() - timedelta(days=30))
    ptypes = await customer_types(db, [(i, n[0]) for i, n in names["pharmacy"].items()])
    split, split_source = await _split_of(db, rep, d)
    week_day = await _week_day(db, rep.id, d)
    area_sets = await _shift_areas(db, rep, split, (week_day or {}).get("area_id")) if split else {}

    def base(k: str, cid: int) -> dict:
        n = names[k].get(cid, (None, None, None))
        out = {"kind": k, "customer_id": cid, "name": n[0], "area_id": n[1], "area_name": n[2]}
        if k == "pharmacy":
            out["debt_name"] = debt_of.get(cid)
            out["customer_type"] = ptypes.get(cid)
        else:
            out["linked_pharmacies"] = [{"name": l["name"], "bought_30d": l["pharmacy_id"] in bought} for l in links.get(cid, [])]
        return out

    rows = []
    for i in items:
        st = item_state(i, d, visits, paid, keys)
        rows.append({
            **base(i.kind, i.customer_id), "id": i.id, "shift": i.shift, "reason": i.reason,
            "tags": [t for t in (i.tags or "").split(",") if t], "code": i.code, "amount": i.amount,
            "appointment_date": i.appointment_date, "need_by": i.need_by, "planned": True,  # in the plan = planned
            "status": "done" if st["done"] else i.status, "postponed_to": i.postponed_to, "note": i.note,
            "visited_at": st["visited_at"], "log_id": st["log_id"], "collected": st["collected"], "backup": bool(i.backup),
        })
    unplanned_visits = []
    for k, cid, v in extra:
        collected = sum(paid.get((d, key), 0.0) for key in keys.get(cid, [])) if k == "pharmacy" else 0.0
        shift = "evening" if k == "doctor" else shift_of(split, ptypes.get(cid), names[k].get(cid, (0, None))[1], area_sets) if split else "day"
        unplanned_visits.append({**base(k, cid), "id": None, "shift": shift, "reason": "unplanned",
                                 "tags": [], "code": None, "amount": None, "planned": False, "status": "done",
                                 "visited_at": v["at"], "log_id": v["log_id"], "collected": round(collected, 2)})
    target = (total(split) if split else await daily_target(db, rep.id, settings)) if kind == "sales" else None
    cap = capacity(settings, kind, target, split)
    for r in rows:
        if r["shift"] not in cap:  # a call planned before the day was split (or unsplit)
            r["shift"] = shift_of(split, r.get("customer_type"), r["area_id"], area_sets) if split else next(iter(cap))
    for s, c in cap.items():
        # a replacement stands in for the main call it replaced
        c["count"] = sum(1 for r in rows if r["shift"] == s and (not r.get("backup") or r["reason"] == "replacement")
                         and r["status"] not in ("postponed", "skipped"))
        c["load"] = "over" if c["count"] > c["max"] else "under" if c["count"] < c["min"] else "ok"
    me = (await db.execute(select(Representatives.id).where(Representatives.user_id == user.id))).scalar()
    own = me == rep.id
    manages = not own and (await require_view_any(db, user, (PAGE,))) in ("manager", "admin", None)
    # a day off: the rep's approved leave (nothing required, nothing to add) or a company holiday (like Friday)
    off = (await off_days(db, rep.id, d, d)).get(d)
    leave = await on_leave(db, rep.id, d) if off == "leave" else None
    holiday_name = (await holidays_between(db, d, d)).get(d) if off == "holiday" else None
    if off:
        target = 0 if kind == "sales" else None
    stats = adherence([] if off == "leave" else rows + unplanned_visits)
    if off or d.weekday() == 4:  # a Friday or holiday is out of adherence (as month_adherence), even with calls planned
        stats["adherence_pct"] = None
    return {
        "date": d.isoformat(), "rep_id": rep.id, "rep_name": rep.name, "plan_kind": kind,
        "off": off, "holiday_name": holiday_name,
        "leave": {"id": leave.id, "kind": leave.kind, "kind_label": LEAVE_KINDS.get(leave.kind, leave.kind),
                  "start_date": leave.start_date.isoformat(), "end_date": leave.end_date.isoformat()} if leave else None,
        "editable": (own or manages) and d >= _today() and off != "leave", "own": own, "is_today": d == _today(),
        "started_at": started, "week_day": week_day,
        "split": describe(split, await _area_names(db, area_set_ids(split))) if split else None, "split_source": split_source,
        "items": rows, "unplanned_visits": unplanned_visits,
        "stats": stats, "capacity": cap,
        "daily_target": target, "backup_target": backup_count(settings, target) if target else 0,
        "backup_count": sum(1 for r in rows if r["backup"] and r["reason"] != "replacement" and r["status"] not in ("postponed", "skipped")),
        "collect_total": round(sum(r["amount"] or 0 for r in rows if r["reason"] == "collection" and r["status"] != "postponed"), 2),
    }


def area_set_ids(split: dict) -> set:
    return {split[s]["area_id"] for s in SHIFTS if split[s]["area_id"]}


async def _area_names(db: AsyncSession, ids) -> Dict[int, str]:
    return dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_(list(ids) or [-1])))).all())


async def _not_on_leave(db: AsyncSession, rep: Representatives, d: date) -> None:
    if await on_leave(db, rep.id, d):
        raise HTTPException(status_code=409, detail="المندوب بإجازة بهذا اليوم — ما تنضاف له زيارات")


def _editable_day(value: str) -> date:
    d = _day(value)
    if d < _today():
        raise HTTPException(status_code=409, detail="لا يمكن تعديل خطة يوم مضى")
    return d


async def _snapshot(db: AsyncSession, rep: Representatives, d: date, kind: str, customer_id: int, area_id: Optional[int]) -> dict:
    """What the plan says about a customer on that day (from the suggestions of its area)."""
    settings = await get_settings(db)
    if area_id is not None:
        try:
            area_ids = await _area_scope(db, rep, area_id)
        except HTTPException:
            area_ids = [area_id]
        for c in await candidates(db, rep.user_id, area_ids, d, settings, plan_kind(rep.role)):
            if (c["kind"], c["id"]) == (kind, customer_id):
                return c
    cls = (await classify(db, kind, [customer_id], _today(), int(settings["credit_days"])))[customer_id]
    return {"reason": "manual", "tags": ["manual"], "code": cls["code"]}


def _new_item(rep: Representatives, d: date, c: dict, shift: str, planned: bool, order: int, user: UserResponse,
              reason: Optional[str] = None, backup: bool = False) -> Cycle_day_items:
    tags = list(c.get("tags") or [])
    return Cycle_day_items(
        representative_id=rep.id, plan_date=d.isoformat(), kind=c["kind"], customer_id=c["id"], shift=shift,
        reason=reason or c["reason"], tags=",".join(tags) or None, code=c.get("code"), amount=c.get("amount"),
        appointment_date=c.get("appointment_date"), need_by=c.get("need_by"), planned=planned, backup=backup, status="open",
        sort_order=order, added_by=user.id, added_at=_now(),
    )


# ---------------------------------------------------------------- read

@router.get("")
async def get_day(date_: str = Query(..., alias="date"), rep_id: Optional[int] = Query(None),
                  db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    rep = await _target_rep(db, current_user, rep_id)
    return await _day_out(db, current_user, rep, _day(date_))


@router.get("/{plan_date}/candidates")
async def day_candidates(plan_date: str, area_id: int = Query(...), rep_id: Optional[int] = Query(None),
                         db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The area's customers ranked for the day, those already in the plan marked."""
    rep = await _target_rep(db, current_user, rep_id)
    d = _day(plan_date)
    area_ids = await _area_scope(db, rep, area_id)
    settings = await get_settings(db)
    taken = {(i.kind, i.customer_id) for i in await _items(db, rep.id, d)}
    return [dict(c, in_plan=(c["kind"], c["id"]) in taken)
            for c in await candidates(db, rep.user_id, area_ids, d, settings, plan_kind(rep.role))]


# ---------------------------------------------------------------- the rep's edits

@router.post("/{plan_date}/start")
async def start_day(plan_date: str, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The rep starts his day (recorded; calls of the plan stay planned whenever they are added)."""
    rep = await _my_rep(db, current_user)
    d = _day(plan_date)
    if d != _today():
        raise HTTPException(status_code=409, detail="تبدأ يوم اليوم فقط")
    await _not_on_leave(db, rep, d)
    row = (await db.execute(select(Cycle_days).where(Cycle_days.representative_id == rep.id, Cycle_days.plan_date == d.isoformat()))).scalars().first()
    if row is None:
        db.add(Cycle_days(representative_id=rep.id, plan_date=d.isoformat(), started_at=_now()))
    elif row.started_at is None:
        row.started_at = _now()
    await db.commit()
    return await _day_out(db, current_user, rep, d)


class AutoFillRequest(BaseModel):
    area_id: Optional[int] = None  # default: the weekly plan's area of the day
    rep_id: Optional[int] = None  # a manager filling a rep's day


@router.post("/{plan_date}/autofill")
async def autofill_day(plan_date: str, data: AutoFillRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Fill the day from the suggestions, most urgent first, up to the day's capacity. Calls already
    in the plan stay; collection appointments are always added. A sales day takes the rep's daily
    visits as main calls, then the reserve; if the area runs out first, ``short`` says how many main
    calls are missing (another area can complete the day)."""
    rep = await _plan_rep(db, current_user, data.rep_id)
    d = _editable_day(plan_date)
    await _not_on_leave(db, rep, d)
    area_id = data.area_id or ((await _week_day(db, rep.id, d)) or {}).get("area_id")
    split, _src = await _split_of(db, rep, d)
    if split:
        return await _autofill_split(db, current_user, rep, d, split, area_id)
    if not area_id:
        raise HTTPException(status_code=422, detail="حدّد منطقة اليوم أولاً (من الخطة الأسبوعية أو هنا)")
    area_ids = await _area_scope(db, rep, area_id)
    settings = await get_settings(db)
    kind = plan_kind(rep.role)
    items = await _items(db, rep.id, d)
    taken = {(i.kind, i.customer_id) for i in items}
    target = await daily_target(db, rep.id, settings) if kind == "sales" else None
    cap = capacity(settings, kind, target)
    count = {s: sum(1 for i in items if (i.shift == s or len(cap) == 1) and i.status == "open" and (not i.backup or i.reason == "replacement")) for s in cap}
    reserve_left = (backup_count(settings, target) - sum(1 for i in items if i.backup and i.reason != "replacement" and i.status == "open")) if target else 0
    planned = True  # every call of the plan is planned, whenever it was added (owner 2026-12-28)
    order = max([i.sort_order for i in items] or [0]) + 1
    added = added_backup = 0
    for c in await candidates(db, rep.user_id, area_ids, d, settings, kind):
        if (c["kind"], c["id"]) in taken:
            continue
        backup = False
        if kind == "sales":
            must = c["reason"] == "collection" and c.get("appointment_date")
            if count["day"] >= cap["day"]["max"] and not must:
                if reserve_left <= 0:
                    continue
                backup = True
                reserve_left -= 1
            shift = "day"
        else:
            shift = next((s for s in ("evening", "morning") if count[s] < cap[s]["max"]), None)
            if shift is None:
                break
        db.add(_new_item(rep, d, c, shift, planned, order, current_user, backup=backup))
        if backup:
            added_backup += 1
        else:
            count[shift] += 1
            added += 1
        order += 1
    await db.commit()
    out = await _day_out(db, current_user, rep, d)
    out["added"], out["added_backup"] = added, added_backup
    out["short"] = max(0, target - count["day"]) if target else 0
    out["area_name"] = (await db.execute(select(Areas.name).where(Areas.id == area_id))).scalar()
    return out


async def _autofill_split(db: AsyncSession, user: UserResponse, rep: Representatives, d: date, split: dict, day_area: Optional[int]) -> dict:
    """A split sales day: each shift filled from its own kind of customer and area (its own, else the
    day's) up to its number, most urgent first (a collection appointment always goes in); then the
    reserve from what was left of both. ``short_shifts`` says what each shift could not fill."""
    missing = [s for s in SHIFTS if not split[s]["area_id"] and not day_area]
    if missing:
        raise HTTPException(status_code=422, detail="حدّد منطقة اليوم أولاً — " + " و".join(
            "الفترة الصباحية" if s == "morning" else "الفترة المسائية" for s in missing) + " تاخذ منطقة اليوم")
    groups = await _area_ids_of(db, rep)
    allowed = {a for g in groups.values() for a in g["area_ids"]}
    settings = await get_settings(db)
    items = await _items(db, rep.id, d)
    taken = {(i.kind, i.customer_id) for i in items}
    target = total(split)
    cap = capacity(settings, "sales", target, split)
    shift_ids = await _shift_areas(db, rep, split, day_area)
    names = await _names(db, "pharmacy", {i.customer_id for i in items if i.kind == "pharmacy"})
    types = await customer_types(db, [(i, n[0]) for i, n in names.items()])

    def fit(i: Cycle_day_items) -> str:
        return i.shift if i.shift in cap else shift_of(split, types.get(i.customer_id), names.get(i.customer_id, (0, None))[1], shift_ids)

    count = {s: sum(1 for i in items if fit(i) == s and i.status == "open" and (not i.backup or i.reason == "replacement")) for s in cap}
    reserve_left = backup_count(settings, target) - sum(1 for i in items if i.backup and i.reason != "replacement" and i.status == "open")
    planned = True  # every call of the plan is planned, whenever it was added (owner 2026-12-28)
    order = max([i.sort_order for i in items] or [0]) + 1
    added = added_backup = 0
    left: List[tuple] = []
    short = []
    area_names = await _area_names(db, {split[s]["area_id"] or day_area for s in SHIFTS})
    for s in SHIFTS:
        aid = split[s]["area_id"] or day_area
        if aid not in allowed:
            raise HTTPException(status_code=422, detail=f"منطقة {'الفترة الصباحية' if s == 'morning' else 'الفترة المسائية'} ({area_names.get(aid, aid)}) مو من مناطق المندوب")
        cands = await candidates(db, rep.user_id, shift_ids[s], d, settings, "sales")
        ctypes = await customer_types(db, [(c["id"], c["name"]) for c in cands])
        for c in cands:
            if (c["kind"], c["id"]) in taken or not type_fits(split[s]["type"], ctypes.get(c["id"])):
                continue
            must = c["reason"] == "collection" and c.get("appointment_date")
            if count[s] >= cap[s]["max"] and not must:
                left.append((s, c, sum(1 for x in left if x[0] == s)))
                continue
            db.add(_new_item(rep, d, c, s, planned, order, user))
            taken.add((c["kind"], c["id"]))
            count[s] += 1
            added += 1
            order += 1
        short.append({"shift": s, "short": max(0, cap[s]["max"] - count[s]), "area_name": area_names.get(aid)})
    # most urgent first; among equals the shifts take turns, each in its own ranking
    left.sort(key=lambda x: (PRIORITY[x[1]["reason"]], x[2]))
    for s, c, _n in left:
        if reserve_left <= 0:
            break
        if (c["kind"], c["id"]) in taken:
            continue
        db.add(_new_item(rep, d, c, s, planned, order, user, backup=True))
        taken.add((c["kind"], c["id"]))
        reserve_left -= 1
        added_backup += 1
        order += 1
    await db.commit()
    out = await _day_out(db, user, rep, d)
    out["added"], out["added_backup"] = added, added_backup
    out["short"] = sum(x["short"] for x in short)
    out["short_shifts"] = [x for x in short if x["short"]]
    out["area_name"] = None
    return out


class AddItemRequest(BaseModel):
    kind: str
    customer_id: int
    shift: Optional[str] = None
    rep_id: Optional[int] = None  # a manager adding to a rep's day


@router.post("/{plan_date}/items")
async def add_item(plan_date: str, data: AddItemRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Add a call by hand. It is part of the plan (planned) whenever it is added."""
    rep = await _plan_rep(db, current_user, data.rep_id)
    d = _editable_day(plan_date)
    await _not_on_leave(db, rep, d)
    kind = plan_kind(rep.role)
    want = "pharmacy" if kind == "sales" else "doctor"
    if data.kind != want:
        raise HTTPException(status_code=422, detail="خطة المبيعات للصيدليات، وخطة الإعلام الطبي للأطباء")
    split, _src = await _split_of(db, rep, d)
    model = Pharmacies if want == "pharmacy" else Doctors
    customer = await db.get(model, data.customer_id)
    allowed = {a for g in (await _area_ids_of(db, rep)).values() for a in g["area_ids"]}
    if customer is None or (customer.area_id not in allowed and customer.representative_id != rep.id):
        raise HTTPException(status_code=403, detail="الزبون ليس ضمن مناطق المندوب")
    if data.shift:
        shift = data.shift
    elif split:  # the shift of its kind of customer (a warehouse goes to the warehouses' shift)
        ctype = (await customer_types(db, [(customer.id, customer.name)])).get(customer.id)
        day_area = ((await _week_day(db, rep.id, d)) or {}).get("area_id")
        shift = shift_of(split, ctype, customer.area_id, await _shift_areas(db, rep, split, day_area))
    else:
        shift = shifts_for(kind)[-1]
    if shift not in shifts_for(kind, split):
        raise HTTPException(status_code=422, detail="فترة غير معروفة")
    if (await db.execute(select(Cycle_day_items.id).where(
            Cycle_day_items.representative_id == rep.id, Cycle_day_items.plan_date == d.isoformat(),
            Cycle_day_items.kind == want, Cycle_day_items.customer_id == data.customer_id))).first():
        raise HTTPException(status_code=409, detail="موجود بخطة اليوم")
    c = dict(await _snapshot(db, rep, d, want, data.customer_id, customer.area_id), kind=want, id=data.customer_id)
    planned = True  # every call of the plan is planned, whenever it was added (owner 2026-12-28)
    order = max([i.sort_order for i in await _items(db, rep.id, d)] or [0]) + 1
    db.add(_new_item(rep, d, c, shift, planned, order, current_user))
    await db.commit()
    return await _day_out(db, current_user, rep, d)


class ItemUpdate(BaseModel):
    status: Optional[str] = None  # open | skipped | postponed
    postpone_to: Optional[str] = None
    shift: Optional[str] = None
    note: Optional[str] = Field(None, max_length=300)
    backup: Optional[bool] = None  # False moves a reserve call into the main plan


async def _my_item(db: AsyncSession, user: UserResponse, item_id: int) -> tuple[Representatives, Cycle_day_items]:
    rep = await _my_rep(db, user)
    item = await db.get(Cycle_day_items, item_id)
    if item is None or item.representative_id != rep.id:
        raise HTTPException(status_code=404, detail="الزيارة غير موجودة بخطتك")
    _editable_day(item.plan_date)
    return rep, item


async def _plan_item(db: AsyncSession, user: UserResponse, item_id: int) -> tuple[Representatives, Cycle_day_items]:
    """A call the user may edit: the rep's own, or (a manager / the admin) one of a rep he plans for."""
    role = await require_view_any(db, user, (PAGE,))
    if role in REP_ROLES:
        return await _my_item(db, user, item_id)
    item = await db.get(Cycle_day_items, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="الزيارة غير موجودة")
    rep = await _plan_rep(db, user, item.representative_id)
    _editable_day(item.plan_date)
    return rep, item


@router.patch("/items/{item_id}")
async def update_item(item_id: int, data: ItemUpdate, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Skip a call (why in the note), postpone it to a later day, or move it between shifts."""
    rep, item = await _plan_item(db, current_user, item_id)
    d = date.fromisoformat(item.plan_date)
    if data.shift is not None:
        if data.shift not in shifts_for(plan_kind(rep.role), (await _split_of(db, rep, d))[0]):
            raise HTTPException(status_code=422, detail="فترة غير معروفة")
        item.shift = data.shift
    if data.note is not None:
        item.note = data.note.strip() or None
    if data.backup is not None:
        item.backup = data.backup
    if data.status is not None:
        if data.status not in ("open", "skipped", "postponed"):
            raise HTTPException(status_code=422, detail="حالة غير معروفة")
        if data.status == "postponed":
            to = _day(data.postpone_to or "")
            if not 0 < (to - d).days <= MAX_POSTPONE_DAYS:
                raise HTTPException(status_code=422, detail=f"أجّل ليوم بعده، خلال {MAX_POSTPONE_DAYS} يوم")
            exists = (await db.execute(select(Cycle_day_items.id).where(
                Cycle_day_items.representative_id == rep.id, Cycle_day_items.plan_date == to.isoformat(),
                Cycle_day_items.kind == item.kind, Cycle_day_items.customer_id == item.customer_id))).first()
            if not exists:
                c = {"kind": item.kind, "id": item.customer_id, "reason": item.reason, "tags": [t for t in (item.tags or "").split(",") if t],
                     "code": item.code, "amount": item.amount, "appointment_date": item.appointment_date, "need_by": item.need_by}
                planned = True
                db.add(_new_item(rep, to, c, item.shift, planned, 0, current_user, reason="postponed"))
            item.postponed_to = to.isoformat()
        else:
            item.postponed_to = None
        item.status = data.status
    await db.commit()
    return await _day_out(db, current_user, rep, d)


@router.delete("/items/{item_id}")
async def remove_item(item_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    rep, item = await _plan_item(db, current_user, item_id)
    d = date.fromisoformat(item.plan_date)
    visits, paid = await fieldwork(db, rep.user_id, d, d)
    if item_state(item, d, visits, paid, await pharmacy_keys(db, [item.customer_id] if item.kind == "pharmacy" else []))["done"]:
        raise HTTPException(status_code=409, detail="الزيارة تمت، ما تنحذف")
    await db.delete(item)
    await db.commit()
    return await _day_out(db, current_user, rep, d)



# ---------------------------------------------------------------- nearby backup (بديل ذكي)

async def _territory_of(db: AsyncSession, rep: Representatives, area_id: Optional[int]) -> List[int]:
    """The rep's territory a customer lies in (the widest of his areas holding it)."""
    groups = list((await _area_ids_of(db, rep)).values())
    holding = [g for g in groups if area_id in g["area_ids"]]
    if not holding:
        raise HTTPException(status_code=422, detail="الزبون خارج مناطقك")
    return max(holding, key=lambda g: len(g["area_ids"]))["area_ids"]


@router.get("/items/{item_id}/backups")
async def item_backups(item_id: int, lat: Optional[float] = Query(None), lng: Optional[float] = Query(None),
                       db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The nearest customers of the same territory that still need a visit, to replace this call:
    measured from where the rep is (lat / lng) or else from the customer of the call. The day's
    reserve calls come in too (marked), customers with no known place last."""
    rep, item = await _my_item(db, current_user, item_id)
    d = date.fromisoformat(item.plan_date)
    model = Pharmacies if item.kind == "pharmacy" else Doctors
    customer = await db.get(model, item.customer_id)
    area_ids = await _territory_of(db, rep, customer.area_id if customer else None)
    settings = await get_settings(db)
    plan = {(i.kind, i.customer_id): i for i in await _items(db, rep.id, d)}
    rows = []
    for c in await candidates(db, rep.user_id, area_ids, d, settings, plan_kind(rep.role)):
        if c["id"] == item.customer_id:
            continue
        mine = plan.get((c["kind"], c["id"]))
        if mine is not None and not (mine.backup and mine.status == "open"):
            continue  # already a main call of the day (or dropped from it)
        rows.append(dict(c, backup_item_id=mine.id if mine is not None else None))
    where = await locations(db, item.kind, [item.customer_id] + [r["id"] for r in rows])
    origin = (lat, lng) if lat is not None and lng is not None else where.get(item.customer_id)
    for r in rows:
        r["distance_m"] = round(distance_m(origin, where[r["id"]])) if origin and r["id"] in where else None
    rows.sort(key=lambda r: (r["distance_m"] is None, r["distance_m"] or 0, PRIORITY.get(r["reason"], 9)))
    return {"origin": "gps" if lat is not None and lng is not None else ("customer" if origin else None), "items": rows[:8]}


class ReplaceRequest(BaseModel):
    kind: str
    customer_id: int
    note: Optional[str] = Field(None, max_length=300)


@router.post("/items/{item_id}/replace")
async def replace_item(item_id: int, data: ReplaceRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The call falls through (skipped, with why) and another customer takes its place as a reserve
    call, so a visit there keeps the day's adherence. Sending it twice changes nothing."""
    rep, item = await _my_item(db, current_user, item_id)
    d = date.fromisoformat(item.plan_date)
    await _not_on_leave(db, rep, d)
    if data.kind != item.kind:
        raise HTTPException(status_code=422, detail="البديل من نفس النوع")
    visits, paid = await fieldwork(db, rep.user_id, d, d)
    if item_state(item, d, visits, paid, await pharmacy_keys(db, [item.customer_id] if item.kind == "pharmacy" else []))["done"]:
        raise HTTPException(status_code=409, detail="الزيارة تمت، ما تحتاج بديل")
    model = Pharmacies if data.kind == "pharmacy" else Doctors
    sub = await db.get(model, data.customer_id)
    if sub is None or data.customer_id == item.customer_id:
        raise HTTPException(status_code=422, detail="اختر زبون ثاني")
    allowed = {a for g in (await _area_ids_of(db, rep)).values() for a in g["area_ids"]}
    if sub.area_id not in allowed and sub.representative_id != rep.id:
        raise HTTPException(status_code=403, detail="الزبون ليس ضمن مناطقك")
    old_name = (await _names(db, item.kind, [item.customer_id])).get(item.customer_id, (None,))[0]
    existing = (await db.execute(select(Cycle_day_items).where(
        Cycle_day_items.representative_id == rep.id, Cycle_day_items.plan_date == d.isoformat(),
        Cycle_day_items.kind == data.kind, Cycle_day_items.customer_id == data.customer_id))).scalars().first()
    note = f"بديل عن {old_name}" if old_name else "بديل"
    if existing is None:
        c = dict(await _snapshot(db, rep, d, data.kind, data.customer_id, sub.area_id), kind=data.kind, id=data.customer_id)
        order = item.sort_order
        new = _new_item(rep, d, c, item.shift, item.planned, order, current_user, reason="replacement", backup=True)
        new.note = note
        db.add(new)
    elif existing.backup or existing.status != "open":
        existing.backup, existing.status, existing.postponed_to = True, "open", None
        existing.note = existing.note or note
    else:
        raise HTTPException(status_code=409, detail="هذا الزبون موجود بخطة اليوم")
    item.status, item.postponed_to = "skipped", None
    reason = (data.note or "").strip()
    item.note = reason or item.note or (f"استُبدلت بـ {sub.name}")
    await db.commit()
    return await _day_out(db, current_user, rep, d)
