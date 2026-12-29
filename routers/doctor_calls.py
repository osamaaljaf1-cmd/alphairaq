"""Doctor calls (permission page "doctor_visits"), Veeva style. See services/doctor_calls.py.

Who does what (checked here, on the server):
* the medical rep (role scientific, can_add on doctor_visits) starts, fills, submits and cancels his
  OWN calls; a resend with the same client_uuid returns the same call;
* a manager sees his team's calls, the admin everyone's (other roles with the page: by scope);
  manager / admin unlock a submitted call (reason required) and approve a late submit;
* the objection list and the call settings: manager / admin."""
import base64
import binascii
import json
import logging
from datetime import date, datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.cycle import Cycle_day_items, Cycle_settings
from models.doctor_calls import (
    COMMITMENTS, PURPOSES, REACTIONS, CallAuditLog, CallObjections, CallObjectives, CallProducts, CallSamples, DoctorCalls,
    DoctorProfiles, ObjectionCodes,
)
from models.activity_logs import Activity_logs
from models.detailing import CallKeyMessages, DetailingMaterials, MaterialSlides
from models.samples import CallSignatures, SampleLots
from models.areas import Areas
from models.doctors import Doctors
from models.orders import Orders
from models.pharmacies import Pharmacies
from models.products import Products
from models.representatives import Representatives
from schemas.auth import UserResponse
from services import doctor_calls as rules
from services import samples as stock_rules
from services.access import require_view_any, visible_user_ids
from services.area_scope import get_customer_scope
from services.customer_classification import classify
from services.customer_status import require_active
from services.cycle_plan import day_start_utc, doctor_links, required_per_month
from services.cycle_plan import get_settings as cycle_settings
from services.permission_check import has_permission, require_permission
from models.visit_integrity import VisitChecks
from services.visit_integrity import distance_m, record_visit, spots

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/doctor-calls", tags=["doctor-calls"])

PAGE = "doctor_visits"
REP_ROLE = "scientific"
LEADS = ("manager", "admin", None)  # None: an account with no role row (unrestricted)
EXPORT_MAX = 10000


# ---------------------------------------------------------------- who

async def _me(db: AsyncSession, user: UserResponse) -> Optional[Representatives]:
    return (await db.execute(select(Representatives).where(Representatives.user_id == str(user.id)))).scalars().first()


async def _rep_writer(db: AsyncSession, user: UserResponse, action: str = "add") -> Representatives:
    role = await require_permission(db, user, PAGE, action)
    me = await _me(db, user)
    if role != REP_ROLE or me is None:
        raise HTTPException(status_code=403, detail="زيارة الطبيب يسجلها مندوب الإعلام الطبي")
    return me


async def _lead(db: AsyncSession, user: UserResponse) -> str:
    role = await require_view_any(db, user, (PAGE,))
    if role not in LEADS:
        raise HTTPException(status_code=403, detail="هذا الإجراء للمدير أو الأدمن")
    return role


async def _scope(db: AsyncSession, user: UserResponse) -> tuple:
    """(role, the user ids whose calls the caller sees; None = everyone). The user's rule: a medical
    rep sees his own; manager, admin and whoever may export the page see everyone's; other roles
    with the page see their scope."""
    role = await require_view_any(db, user, (PAGE,))
    if role in LEADS or await has_permission(db, role, PAGE, "export"):
        return role, None
    if role == REP_ROLE:
        return role, {str(user.id)}
    return role, await visible_user_ids(db, user)


async def _readable(db: AsyncSession, user: UserResponse, call: DoctorCalls) -> str:
    role, allowed = await _scope(db, user)
    if allowed is not None and call.user_id not in allowed:
        raise HTTPException(status_code=404, detail="الزيارة غير موجودة")
    return role


async def _call(db: AsyncSession, call_id: int) -> DoctorCalls:
    call = await db.get(DoctorCalls, call_id)
    if call is None:
        raise HTTPException(status_code=404, detail="الزيارة غير موجودة")
    return call


async def _own(db: AsyncSession, user: UserResponse, call_id: int, action: str = "edit") -> DoctorCalls:
    await _rep_writer(db, user, "add")
    call = await _call(db, call_id)
    if call.user_id != str(user.id):
        raise HTTPException(status_code=404, detail="الزيارة غير موجودة")
    return call


# ---------------------------------------------------------------- read

async def _out(db: AsyncSession, call: DoctorCalls, settings: dict, full: bool = True) -> dict:
    doctor = await db.get(Doctors, call.doctor_id)
    out = {c.name: getattr(call, c.name) for c in DoctorCalls.__table__.columns}
    out["doctor_name"] = doctor.name if doctor else None
    out["status_label"] = rules.status_label(call)
    out["unlocked"] = rules.is_unlocked(call)
    out["visit_no"] = rules.visit_no(call)
    out["call_type_label"] = rules.LABELS["call_type"].get(call.call_type or "")
    out["flag_labels"] = rules.label_flags(call.flags, settings)
    out["location_label"] = (rules.LABELS["location"]["no_gps"] if call.check_in_lat is None
                             else rules.location_label(call.distance_to_doctor_m, settings) if call.distance_to_doctor_m is not None else None)
    rep = await db.get(Representatives, call.rep_id)
    out["rep_name"] = rep.name if rep else None
    if not full:
        return out
    # the report's header (the design doc's "DOCTOR VISIT REPORT")
    profile = (await db.execute(select(DoctorProfiles).where(DoctorProfiles.doctor_id == call.doctor_id))).scalars().first()
    manager = await db.get(Representatives, call.manager_id) if call.manager_id else None
    workplace = (profile.workplace_name if profile and profile.workplace_name else None) or (doctor.hospital if doctor else None)
    out["specialty"] = doctor.specialty if doctor else None
    out["area"] = doctor.area if doctor else None
    out["doctor_class"] = (await classify(db, "doctor", [call.doctor_id], call.planned_date, 0)).get(call.doctor_id, {}).get("tier")
    out["workplace_type_label"] = rules.LABELS["workplace_type"].get(profile.workplace_type or "") if profile else None
    out["clinic_address"] = ", ".join(x for x in (workplace, doctor.area if doctor else None) if x) or None
    out["manager_name"] = manager.name if manager else None
    products, samples, objective = await rules.parts(db, call.id)
    names = dict((await db.execute(select(Products.id, Products.name).where(
        Products.id.in_({p.item_id for p in products} | {s.item_id for s in samples} | ({objective.item_id} if objective and objective.item_id else set()) or {-1})))).all())
    out["products"] = [{"item_id": p.item_id, "item_name": names.get(p.item_id), "sort_order": p.sort_order,
                        "reaction": p.reaction, "reaction_label": rules.LABELS["reaction"].get(p.reaction or ""),
                        "commitment": p.commitment, "commitment_label": rules.LABELS["commitment"].get(p.commitment or "")}
                       for p in products]
    codes = dict((await db.execute(select(ObjectionCodes.id, ObjectionCodes.name))).all())
    objections = (await db.execute(select(CallObjections).where(CallObjections.call_id == call.id))).scalars().all()
    shown = (await db.execute(select(CallKeyMessages).where(CallKeyMessages.call_id == call.id).order_by(CallKeyMessages.sort))).scalars().all()
    slide_rows = {r.id: r for r in (await db.execute(select(MaterialSlides).where(MaterialSlides.id.in_(
        {k.slide_id for k in shown} | {o.slide_id for o in objections if o.slide_id} or {-1})))).scalars().all()}
    mats = {r.id: r for r in (await db.execute(select(DetailingMaterials).where(DetailingMaterials.id.in_(
        {s.material_id for s in slide_rows.values()} or {-1})))).scalars().all()}
    more = {m.item_id for m in mats.values()} - set(names)
    if more:
        names.update(dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_(more)))).all()))

    def slide_info(sid):
        sl = slide_rows.get(sid)
        m = mats.get(sl.material_id) if sl else None
        return {"slide_no": sl.sort_order if sl else None, "key_message": sl.key_message if sl else None,
                "material_title": m.title if m else None, "material_type": m.type if m else None}
    out["objections"] = [{"item_id": o.item_id, "item_name": names.get(o.item_id) if o.item_id else None,
                          "objection_code_id": o.objection_code_id, "objection": codes.get(o.objection_code_id), "note": o.note,
                          "slide_id": o.slide_id, "slide_no": slide_info(o.slide_id)["slide_no"] if o.slide_id else None}
                         for o in objections]
    out["key_messages"] = [{"slide_id": k.slide_id, "item_id": k.item_id, "item_name": names.get(k.item_id), "version": k.version,
                            "started_at": k.started_at, "duration_sec": k.duration_sec, "reaction": k.reaction,
                            "reaction_label": rules.LABELS["reaction"].get(k.reaction or ""), **slide_info(k.slide_id)}
                           for k in shown]
    lot_rows = await stock_rules.lots(db, {s.lot_id for s in samples if s.lot_id})
    out["samples"] = [{"item_id": s.item_id, "item_name": names.get(s.item_id), "lot_id": s.lot_id, "lot_no": s.lot_no,
                       "expiry_date": lot_rows[s.lot_id].expiry_date if s.lot_id in lot_rows else None, "quantity": s.quantity}
                      for s in samples]
    sig = (await db.execute(select(CallSignatures.signed_at, CallSignatures.lat, CallSignatures.lng).where(
        CallSignatures.call_id == call.id))).first()
    out["signature"] = None if sig is None else {"signed_at": sig[0], "lat": sig[1], "lng": sig[2]}
    out["coached_by"] = await _coached_by(db, call)
    previous = (await db.execute(select(CallObjectives).where(CallObjectives.completed_in_call_id == call.id).order_by(
        CallObjectives.id.desc()).limit(1))).scalars().first()
    out["previous_objective"] = None if previous is None else {
        "text": previous.text, "due_date": previous.due_date, "status": previous.status,
        "status_label": rules.LABELS["objective_status"].get(previous.status)}
    out["objective"] = None if objective is None else {
        "id": objective.id, "text": objective.text, "due_date": objective.due_date, "item_id": objective.item_id,
        "item_name": names.get(objective.item_id) if objective.item_id else None, "status": objective.status,
        "status_label": rules.LABELS["objective_status"].get(objective.status)}
    out["audit"] = [{"action": a.action, "action_label": rules.LABELS["audit_action"].get(a.action), "user_name": a.user_name or a.user_id,
                     "at": a.at, "reason": a.reason}
                    for a in (await db.execute(select(CallAuditLog).where(CallAuditLog.call_id == call.id).order_by(CallAuditLog.id))).scalars().all()]
    return out


async def _coached_by(db: AsyncSession, call: DoctorCalls) -> Optional[dict]:
    """The manager's Double Visit at this doctor on the call's day, if he joined (scanned the QR)."""
    from models.coaching import Coaching_sessions, Coaching_visits

    row = (await db.execute(select(Coaching_sessions.id, Coaching_sessions.manager_user_id, Coaching_visits.rated_at).join(
        Coaching_visits, Coaching_visits.session_id == Coaching_sessions.id).where(
        Coaching_sessions.rep_user_id == call.user_id, Coaching_sessions.session_date == call.planned_date.isoformat(),
        Coaching_visits.doctor_id == call.doctor_id, Coaching_visits.scanned_at.isnot(None)).order_by(
        Coaching_visits.id.desc()).limit(1))).first()
    if row is None:
        return None
    from routers.coaching import _display_name

    return {"session_id": row[0], "manager_name": await _display_name(db, row[1]) or None, "rated": row[2] is not None}


@router.get("/options")
async def options(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Every choice with its English label, the objection list and the settings."""
    await require_view_any(db, current_user, (PAGE,))
    settings = await rules.get_settings(db)
    codes = (await db.execute(select(ObjectionCodes).order_by(ObjectionCodes.sort, ObjectionCodes.id))).scalars().all()
    return {"labels": rules.LABELS, "settings": settings,
            "objections": [{"id": c.id, "code": c.code, "name": c.name, "item_id": c.item_id, "active": c.active} for c in codes]}


class _Filters(BaseModel):
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    doctor_id: Optional[int] = None
    rep_id: Optional[int] = None
    area_id: Optional[int] = None
    item_id: Optional[int] = None
    status: Optional[str] = None  # a status, or "unlocked" (sent once, opened again by a manager)
    visit_purpose: Optional[str] = None
    review: bool = False  # only submitted calls with a review flag


def _filters(date_from: Optional[date] = None, date_to: Optional[date] = None, doctor_id: Optional[int] = None,
             rep_id: Optional[int] = None, area_id: Optional[int] = None, item_id: Optional[int] = None,
             status: Optional[str] = None, visit_purpose: Optional[str] = None, review: bool = False) -> _Filters:
    return _Filters(date_from=date_from, date_to=date_to, doctor_id=doctor_id, rep_id=rep_id, area_id=area_id,
                    item_id=item_id, status=status, visit_purpose=visit_purpose, review=review)


async def _area_doctor_ids(db: AsyncSession, area_id: int):
    """Doctors of an area: by its id, or by its name for doctors saved before area ids (the old page's rule)."""
    name = (await db.execute(select(Areas.name).where(Areas.id == area_id))).scalar()
    cond = Doctors.area_id == area_id
    if name:
        cond = cond | (func.lower(func.trim(Doctors.area)) == name.strip().lower())
    return select(Doctors.id).where(cond)


async def _query(db: AsyncSession, user: UserResponse, f: _Filters):
    _, allowed = await _scope(db, user)
    q = select(DoctorCalls)
    if allowed is not None:
        q = q.where(DoctorCalls.user_id.in_(allowed))
    if f.date_from:
        q = q.where(DoctorCalls.planned_date >= f.date_from)
    if f.date_to:
        q = q.where(DoctorCalls.planned_date <= f.date_to)
    if f.doctor_id:
        q = q.where(DoctorCalls.doctor_id == f.doctor_id)
    if f.rep_id:
        q = q.where(DoctorCalls.rep_id == f.rep_id)
    if f.area_id:
        q = q.where(DoctorCalls.doctor_id.in_(await _area_doctor_ids(db, f.area_id)))
    if f.item_id:
        q = q.where(DoctorCalls.id.in_(select(CallProducts.call_id).where(CallProducts.item_id == f.item_id)))
    if f.status == "unlocked":
        q = q.where(DoctorCalls.status == "saved", DoctorCalls.first_submitted_at.isnot(None))
    elif f.status:
        q = q.where(DoctorCalls.status == f.status)
    if f.visit_purpose:
        q = q.where(DoctorCalls.visit_purpose == f.visit_purpose)
    if f.review:
        q = q.where(DoctorCalls.status == "submitted", DoctorCalls.flags.isnot(None), DoctorCalls.flags != "")
    return q.order_by(DoctorCalls.planned_date.desc(), DoctorCalls.id.desc())


async def _rows(db: AsyncSession, calls: List[DoctorCalls], settings: dict) -> List[dict]:
    """The table's rows, with every name looked up once for the whole page."""
    if not calls:
        return []
    ids = [c.id for c in calls]
    doctors = {d.id: d for d in (await db.execute(select(Doctors).where(Doctors.id.in_({c.doctor_id for c in calls})))).scalars().all()}
    reps = dict((await db.execute(select(Representatives.id, Representatives.name).where(
        Representatives.id.in_({c.rep_id for c in calls} | {c.manager_id for c in calls if c.manager_id})))).all())
    prods = (await db.execute(select(CallProducts.call_id, CallProducts.item_id, CallProducts.sort_order).where(
        CallProducts.call_id.in_(ids)).order_by(CallProducts.call_id, CallProducts.sort_order))).all()
    names = dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_({p[1] for p in prods} or {-1})))).all())
    by_call: dict = {}
    for cid, item, _ in prods:
        by_call.setdefault(cid, []).append(names.get(item) or str(item))
    out = []
    for c in calls:
        d = doctors.get(c.doctor_id)
        row = {col.name: getattr(c, col.name) for col in DoctorCalls.__table__.columns}
        row.update({
            "doctor_name": d.name if d else None, "area": d.area if d else None, "specialty": d.specialty if d else None,
            "rep_name": reps.get(c.rep_id), "manager_name": reps.get(c.manager_id) if c.manager_id else None,
            "status_label": rules.status_label(c), "unlocked": rules.is_unlocked(c),
            "call_type_label": rules.LABELS["call_type"].get(c.call_type or ""),
            "visit_purpose_label": rules.LABELS["visit_purpose"].get(c.visit_purpose or ""),
            "products": by_call.get(c.id, []), "products_count": len(by_call.get(c.id, [])),
            "flag_labels": rules.label_flags(c.flags, settings),
            "location_label": (rules.LABELS["location"]["no_gps"] if c.check_in_lat is None
                               else rules.location_label(c.distance_to_doctor_m, settings) if c.distance_to_doctor_m is not None else None),
        })
        out.append(row)
    return out


@router.get("")
async def list_calls(f: _Filters = Depends(_filters), skip: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                     db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The Visits tab: a medical rep sees his own calls; manager, admin and export rights see all."""
    q = await _query(db, current_user, f)
    rows = (await db.execute(q.offset(skip).limit(limit + 1))).scalars().all()
    settings = await rules.get_settings(db)
    total = (await db.execute(select(func.count()).select_from(q.order_by(None).subquery()))).scalar() or 0
    flagged = await _query(db, current_user, f.model_copy(update={"review": True, "status": None}))
    review_count = (await db.execute(select(func.count()).select_from(flagged.order_by(None).subquery()))).scalar() or 0
    return {"items": await _rows(db, list(rows[:limit]), settings), "has_more": len(rows) > limit,
            "total": total, "review_count": review_count}


@router.get("/export")
async def export_calls(f: _Filters = Depends(_filters), db: AsyncSession = Depends(get_db),
                       current_user: UserResponse = Depends(get_current_user)):
    """The Excel rows (the old page's columns, plus Visit Purpose and the product count). The two yes/no
    columns are read from the visit's pharmacy: an order for it, a collection date set on one of its visits."""
    await require_permission(db, current_user, PAGE, "export")
    q = await _query(db, current_user, f)
    calls = list((await db.execute(q.limit(EXPORT_MAX))).scalars().all())
    rows = await _rows(db, calls, await rules.get_settings(db))
    pids = {r["pharmacy_id"] for r in rows if r["pharmacy_id"]}
    with_order = set((await db.execute(select(Orders.pharmacy_id).where(Orders.pharmacy_id.in_(pids or {-1}), Orders.deleted_at.is_(None)).distinct())).scalars().all())
    with_date = set((await db.execute(select(Activity_logs.pharmacy_id).where(
        Activity_logs.pharmacy_id.in_(pids or {-1}), Activity_logs.type == "pharmacy_visit",
        Activity_logs.collection_date.isnot(None)).distinct())).scalars().all())
    for r in rows:
        r["has_order"] = "Yes" if r["pharmacy_id"] in with_order else "No"
        r["has_collection_date"] = "Yes" if r["pharmacy_id"] in with_date else "No"
    return {"items": rows, "truncated": len(calls) >= EXPORT_MAX}


# ---------------------------------------------------------------- the iPad's plan and doctor card

async def _open_objectives(db: AsyncSession, doctor_ids) -> dict:
    """doctor -> his open objective (the newest one set in a submitted call)."""
    rows = (await db.execute(select(CallObjectives).where(
        CallObjectives.doctor_id.in_(list(doctor_ids) or [-1]), CallObjectives.status == "open",
        CallObjectives.created_in_call_id.in_(select(DoctorCalls.id).where(DoctorCalls.status == "submitted")),
    ).order_by(CallObjectives.id))).scalars().all()
    out = {}
    for o in rows:
        out[o.doctor_id] = o
    return out


def _objective_out(o, names: dict) -> Optional[dict]:
    if o is None:
        return None
    return {"id": o.id, "text": o.text, "due_date": o.due_date, "item_id": o.item_id,
            "item_name": names.get(o.item_id) if o.item_id else None}


async def _last_visits(db: AsyncSession, doctor_ids) -> dict:
    return dict((await db.execute(select(DoctorCalls.doctor_id, func.max(DoctorCalls.planned_date)).where(
        DoctorCalls.doctor_id.in_(list(doctor_ids) or [-1]), DoctorCalls.status == "submitted").group_by(DoctorCalls.doctor_id))).all())


@router.get("/today")
async def today_plan(day: Optional[date] = None, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The medical rep's doctors for the day, from his daily plan (cycle_day_items), each with its class,
    last visit, open objective and the call he already has for it that day."""
    await require_view_any(db, current_user, (PAGE,))
    me = await _me(db, current_user)
    day = day or rules.today()
    if me is None:
        return {"day": day, "items": []}
    items = (await db.execute(select(Cycle_day_items).where(
        Cycle_day_items.representative_id == me.id, Cycle_day_items.plan_date == day.isoformat(),
        Cycle_day_items.kind == "doctor").order_by(Cycle_day_items.backup, case((Cycle_day_items.shift == "morning", 0), (Cycle_day_items.shift == "evening", 2), else_=1), Cycle_day_items.sort_order, Cycle_day_items.id))).scalars().all()
    dids = {i.customer_id for i in items}
    doctors = {d.id: d for d in (await db.execute(select(Doctors).where(Doctors.id.in_(dids or {-1})))).scalars().all()}
    classes = await classify(db, "doctor", dids, day, 0)
    objectives = await _open_objectives(db, dids)
    names = dict((await db.execute(select(Products.id, Products.name).where(
        Products.id.in_({o.item_id for o in objectives.values() if o.item_id} or {-1})))).all())
    last = await _last_visits(db, dids)
    calls = {}
    for c in (await db.execute(select(DoctorCalls).where(
            DoctorCalls.user_id == str(current_user.id), DoctorCalls.planned_date == day,
            DoctorCalls.doctor_id.in_(dids or {-1}), DoctorCalls.status != "cancelled").order_by(DoctorCalls.id))).scalars().all():
        calls[c.doctor_id] = c
    out = []
    for i in items:
        d = doctors.get(i.customer_id)
        c = calls.get(i.customer_id)
        out.append({
            "item_id": i.id, "doctor_id": i.customer_id, "doctor_name": d.name if d else None,
            "specialty": d.specialty if d else None, "area": d.area if d else None,
            "active": bool(d) and d.is_active is not False,
            "class": classes.get(i.customer_id, {}).get("tier"), "shift": i.shift, "backup": i.backup,
            "plan_status": i.status, "reason": i.reason, "note": i.note,
            "last_visit": last.get(i.customer_id), "objective": _objective_out(objectives.get(i.customer_id), names),
            "call": None if c is None else {"id": c.id, "client_uuid": c.client_uuid, "status": c.status,
                                            "status_label": rules.status_label(c)},
        })
    return {"day": day, "items": out}


@router.get("/doctor/{doctor_id:int}/card")
async def doctor_card(doctor_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Before the visit: who he is, his open objective, his last 3 visits, earlier objections, the samples
    he got in the last 90 days, how many visits this month against his class, and his pharmacies."""
    await require_view_any(db, current_user, (PAGE,))
    doctor = await db.get(Doctors, doctor_id)
    scope = await get_customer_scope(db, current_user)
    if doctor is None or not scope.covers(doctor.area_id, doctor.representative_id):
        raise HTTPException(status_code=404, detail="الطبيب غير موجود")
    day = rules.today()
    profile = (await db.execute(select(DoctorProfiles).where(DoctorProfiles.doctor_id == doctor_id))).scalars().first()
    tier = (await classify(db, "doctor", [doctor_id], day, 0)).get(doctor_id, {}).get("tier")
    spot = (await spots(db, [], [doctor_id])).get(("doctor", doctor_id))
    submitted = select(DoctorCalls.id).where(DoctorCalls.doctor_id == doctor_id, DoctorCalls.status == "submitted")
    last3 = (await db.execute(select(DoctorCalls).where(DoctorCalls.id.in_(submitted)).order_by(
        DoctorCalls.planned_date.desc(), DoctorCalls.id.desc()).limit(3))).scalars().all()
    prods = (await db.execute(select(CallProducts).where(CallProducts.call_id.in_([c.id for c in last3] or [-1])).order_by(CallProducts.sort_order))).scalars().all()
    objections = (await db.execute(select(CallObjections, DoctorCalls.planned_date).join(DoctorCalls, DoctorCalls.id == CallObjections.call_id).where(
        CallObjections.call_id.in_(submitted)).order_by(DoctorCalls.planned_date.desc()).limit(10))).all()
    since = day - timedelta(days=90)
    samples = (await db.execute(select(CallSamples.item_id, func.sum(CallSamples.quantity)).join(DoctorCalls, DoctorCalls.id == CallSamples.call_id).where(
        CallSamples.call_id.in_(submitted), DoctorCalls.planned_date >= since).group_by(CallSamples.item_id))).all()
    objective = (await _open_objectives(db, [doctor_id])).get(doctor_id)
    item_ids = {p.item_id for p in prods} | {o.item_id for o, _ in objections if o.item_id} | {i for i, _ in samples} | ({objective.item_id} if objective and objective.item_id else set())
    names = dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_(item_ids or {-1})))).all())
    codes = dict((await db.execute(select(ObjectionCodes.id, ObjectionCodes.name))).all())
    month_done = (await db.execute(select(func.count(DoctorCalls.id)).where(
        DoctorCalls.doctor_id == doctor_id, DoctorCalls.status == "submitted", DoctorCalls.planned_date >= day.replace(day=1)))).scalar() or 0
    plan_settings = await cycle_settings(db)
    return {
        "doctor_id": doctor.id, "name": doctor.name, "specialty": doctor.specialty, "area": doctor.area,
        "active": doctor.is_active is not False, "class": tier,
        "workplace_type": profile.workplace_type if profile else None,
        "workplace_type_label": rules.LABELS["workplace_type"].get(profile.workplace_type or "") if profile else None,
        "workplace_name": (profile.workplace_name if profile and profile.workplace_name else doctor.hospital),
        "availability": json.loads(profile.availability) if profile and profile.availability else [],
        "location": "none" if spot is None else ("confirmed" if spot[2] else "unconfirmed"),
        "month_done": month_done, "month_required": required_per_month(plan_settings, tier or "C"),
        "objective": _objective_out(objective, names),
        "last_visits": [{
            "id": c.id, "date": c.planned_date, "call_type_label": rules.LABELS["call_type"].get(c.call_type or ""),
            "visit_purpose_label": rules.LABELS["visit_purpose"].get(c.visit_purpose or ""),
            "products": [{"item_name": names.get(p.item_id), "reaction_label": rules.LABELS["reaction"].get(p.reaction or ""),
                          "commitment_label": rules.LABELS["commitment"].get(p.commitment or "")} for p in prods if p.call_id == c.id],
        } for c in last3],
        "objections": [{"objection": codes.get(o.objection_code_id), "item_name": names.get(o.item_id) if o.item_id else None,
                        "note": o.note, "date": d} for o, d in objections],
        "samples": [{"item_id": i, "item_name": names.get(i), "quantity": int(q or 0)} for i, q in samples],
        "pharmacies": (await doctor_links(db, [doctor_id])).get(doctor_id, []),
    }


# ---------------------------------------------------------------- History: visits from before doctor_calls

HISTORY_PURPOSE = {"new_visit": "New Visit", "follow_up": "Follow-up", "deal": "Deal", "needs_support": "Needs Support"}


@router.get("/history")
async def history(f: _Filters = Depends(_filters), skip: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                  db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The doctor visits logged with the old form: activity_logs rows (type doctor_visit) that no call
    wrote. They stay where they are, read-only; the reports keep reading them."""
    _, allowed = await _scope(db, current_user)
    mirrored = select(DoctorCalls.activity_log_id).where(DoctorCalls.activity_log_id.isnot(None))
    q = select(Activity_logs).where(Activity_logs.type == "doctor_visit", Activity_logs.id.notin_(mirrored))
    if allowed is not None:
        q = q.where(Activity_logs.user_id.in_(allowed))
    if f.date_from:
        q = q.where(Activity_logs.timestamp >= day_start_utc(f.date_from))
    if f.date_to:
        q = q.where(Activity_logs.timestamp < day_start_utc(f.date_to + timedelta(days=1)))
    if f.doctor_id:
        q = q.where(Activity_logs.doctor_id == f.doctor_id)
    if f.rep_id:
        q = q.where(Activity_logs.rep_id == f.rep_id)
    if f.item_id:
        q = q.where(Activity_logs.item_id == f.item_id)
    if f.area_id:
        q = q.where(Activity_logs.doctor_id.in_(await _area_doctor_ids(db, f.area_id)))
    rows = (await db.execute(q.order_by(Activity_logs.timestamp.desc(), Activity_logs.id.desc()).offset(skip).limit(limit + 1))).scalars().all()
    reps = dict((await db.execute(select(Representatives.id, Representatives.name).where(
        Representatives.id.in_({r.rep_id for r in rows if r.rep_id} or {-1})))).all())
    return {"items": [{
        "id": r.id, "timestamp": r.timestamp, "doctor_id": r.doctor_id, "doctor_name": r.doctor_name,
        "pharmacy_name": r.pharmacy_name, "item_name": r.item_name, "details": r.details,
        "visit_purpose": r.visit_type, "visit_purpose_label": HISTORY_PURPOSE.get(r.visit_type or "", r.visit_type),
        "latitude": r.latitude, "longitude": r.longitude, "rep_name": reps.get(r.rep_id),
    } for r in rows[:limit]], "has_more": len(rows) > limit}


@router.get("/{call_id:int}")
async def get_call(call_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    call = await _call(db, call_id)
    await _readable(db, current_user, call)
    return await _out(db, call, await rules.get_settings(db))


# ---------------------------------------------------------------- the rep's call

class StartRequest(BaseModel):
    client_uuid: str = Field(..., min_length=8, max_length=64)
    doctor_id: int
    planned_date: Optional[date] = None  # default today
    cycle_day_item_id: Optional[int] = None
    manager_id: Optional[int] = None  # a joint call


async def _check_manager(db: AsyncSession, manager_id: Optional[int]) -> None:
    if manager_id is None:
        return
    m = await db.get(Representatives, manager_id)
    if m is None or m.role not in ("manager", "admin"):
        raise HTTPException(status_code=422, detail="المرافق لازم يكون مدير")


@router.post("", status_code=201)
async def start_call(data: StartRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    me = await _rep_writer(db, current_user)
    settings = await rules.get_settings(db)
    old = (await db.execute(select(DoctorCalls).where(DoctorCalls.client_uuid == data.client_uuid))).scalars().first()
    if old is not None:  # the iPad sent it again (offline queue): the same call
        if old.user_id != str(current_user.id):
            raise HTTPException(status_code=409, detail="رقم الزيارة مستخدم")
        return await _out(db, old, settings)
    day = data.planned_date or rules.today()
    rules.require_not_future(day)
    rules.require_open_month(day, settings)
    from services.leave_days import require_not_on_leave

    await require_not_on_leave(db, str(current_user.id), day)
    if await db.get(Doctors, data.doctor_id) is None:
        raise HTTPException(status_code=404, detail="الطبيب غير موجود")
    await require_active(db, doctor_id=data.doctor_id, what="زيارة جديدة")
    await _check_manager(db, data.manager_id)
    call = DoctorCalls(client_uuid=data.client_uuid, rep_id=me.id, user_id=str(current_user.id), doctor_id=data.doctor_id,
                       status="planned", planned_date=day, cycle_day_item_id=data.cycle_day_item_id, manager_id=data.manager_id,
                       is_late=False, source="app", created_at=rules.now(), updated_at=rules.now())
    db.add(call)
    await db.commit()
    return await _out(db, call, settings)


class GpsFix(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    accuracy: Optional[float] = Field(None, ge=0)
    at: Optional[datetime] = None  # when Check In was pressed on the iPad (offline queue); default: now


@router.post("/{call_id:int}/check-in")
async def check_in(call_id: int, data: GpsFix, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Arrived: the place, the server time and the GPS accuracy, and the distance to the clinic."""
    call = await _own(db, current_user, call_id)
    rules.require_editable(call)
    settings = await rules.get_settings(db)
    rules.require_open_month(call.planned_date, settings)
    from services.leave_days import require_not_on_leave

    await require_not_on_leave(db, str(current_user.id), call.planned_date)
    spot = (await spots(db, [], [call.doctor_id])).get(("doctor", call.doctor_id))
    call.check_in_lat, call.check_in_lng, call.check_in_accuracy_m = data.lat, data.lng, data.accuracy
    call.check_in_at = rules.client_time(data.at, call.planned_date)
    call.call_started_at = call.call_started_at or call.check_in_at
    call.distance_to_doctor_m = round(distance_m((data.lat, data.lng), spot[:2]), 1) if spot and spot[2] else None
    call.status = "saved"
    call.updated_at = rules.now()
    await db.commit()
    return await _out(db, call, settings)


class ProductIn(BaseModel):
    item_id: int
    sort_order: int = Field(..., ge=1, le=3)
    reaction: Optional[str] = None
    commitment: Optional[str] = None


class ObjectionIn(BaseModel):
    objection_code_id: int
    item_id: Optional[int] = None
    note: Optional[str] = Field(None, max_length=500)
    slide_id: Optional[int] = None  # the slide on screen when the doctor objected (CLM)


class KeyMessageIn(BaseModel):
    """A slide shown in the call (the iPad keeps those seen 2 s or more, or with a reaction)."""
    slide_id: int
    started_at: Optional[datetime] = None
    duration_sec: int = Field(..., ge=0, le=7200)
    reaction: Optional[str] = None


class SampleIn(BaseModel):
    item_id: int
    lot_id: Optional[int] = None  # the lot out of the rep's stock (required to send)
    lot_no: Optional[str] = Field(None, max_length=60)
    quantity: int


class SignatureIn(BaseModel):
    """The doctor's signature for the samples: a PNG data URL drawn on the iPad."""
    image: str = Field(..., max_length=300_000)
    signed_at: Optional[datetime] = None
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)


class ObjectiveIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)
    due_date: date
    item_id: Optional[int] = None


class SaveRequest(BaseModel):
    notes: Optional[str] = Field(None, max_length=2000)
    manager_id: Optional[int] = None
    products: Optional[List[ProductIn]] = None  # None = unchanged; [] = none
    objections: Optional[List[ObjectionIn]] = None
    samples: Optional[List[SampleIn]] = None
    objective: Optional[ObjectiveIn] = None
    key_messages: Optional[List[KeyMessageIn]] = Field(None, max_length=400)
    signature: Optional[SignatureIn] = None  # sent = replaced; null = removed; left out = unchanged
    # set when sent (null clears): the purpose the rep picked, and an optional pharmacy
    visit_purpose: Optional[str] = None
    pharmacy_id: Optional[int] = None
    pharmacy_name: Optional[str] = Field(None, max_length=200)


async def _save_key_messages(db: AsyncSession, call: DoctorCalls, shown: List[KeyMessageIn]) -> None:
    """The slides shown (replaces the list). A product shown counts as discussed: it joins the call's
    products when there is room (the iPad adds it too, so the rep sees it before sending)."""
    for k in shown:
        if k.reaction is not None and k.reaction not in REACTIONS:
            raise HTTPException(status_code=422, detail="رد فعل غير معروف")
    shown = [k for k in shown if k.duration_sec >= rules.MIN_SLIDE_SEC or k.reaction]
    ids = {k.slide_id for k in shown}
    slides = {sid: (mid, item, ver) for sid, mid, item, ver in (await db.execute(
        select(MaterialSlides.id, DetailingMaterials.id, DetailingMaterials.item_id, DetailingMaterials.version)
        .join(DetailingMaterials, DetailingMaterials.id == MaterialSlides.material_id)
        .where(MaterialSlides.id.in_(ids or {-1})))).all()}
    if ids - slides.keys():
        raise HTTPException(status_code=422, detail="شريحة غير معروفة")
    for row in (await db.execute(select(CallKeyMessages).where(CallKeyMessages.call_id == call.id))).scalars().all():
        await db.delete(row)
    await db.flush()
    for n, k in enumerate(shown, start=1):
        mid, item, ver = slides[k.slide_id]
        db.add(CallKeyMessages(call_id=call.id, slide_id=k.slide_id, material_id=mid, item_id=item, version=ver,
                               started_at=k.started_at, duration_sec=k.duration_sec, reaction=k.reaction, sort=n))
    await db.flush()
    have = (await db.execute(select(CallProducts).where(CallProducts.call_id == call.id).order_by(CallProducts.sort_order))).scalars().all()
    items = [p.item_id for p in have]
    top = max((p.sort_order for p in have), default=0)
    for k in shown:
        item = slides[k.slide_id][1]
        if item not in items and len(items) < rules.MAX_PRODUCTS:
            items.append(item)
            top += 1
            db.add(CallProducts(call_id=call.id, item_id=item, sort_order=top))


def _png(data_url: str) -> bytes:
    head, _, body = data_url.partition(",")
    if head not in ("data:image/png;base64", ""):
        raise HTTPException(status_code=422, detail="التوقيع لازم صورة PNG")
    try:
        raw = base64.b64decode(body if head else data_url, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=422, detail="التوقيع غير صالح")
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(status_code=422, detail="التوقيع لازم صورة PNG")
    if len(raw) > stock_rules.MAX_SIGNATURE_BYTES:
        raise HTTPException(status_code=413, detail="صورة التوقيع كبيرة")
    return raw


async def _save_signature(db: AsyncSession, call: DoctorCalls, sig: Optional[SignatureIn]) -> None:
    row = (await db.execute(select(CallSignatures).where(CallSignatures.call_id == call.id))).scalars().first()
    if sig is None:
        if row is not None:
            await db.delete(row)
            await db.flush()
        return
    raw = _png(sig.image)
    if row is None:
        row = CallSignatures(call_id=call.id, created_at=rules.now())
        db.add(row)
    row.image, row.mime = raw, "image/png"
    row.signed_at = rules.client_time(sig.signed_at, call.planned_date) if sig.signed_at else rules.now()
    row.lat, row.lng = sig.lat, sig.lng


async def _save_parts(db: AsyncSession, call: DoctorCalls, data: SaveRequest) -> None:
    items = {p.item_id for p in data.products or []} | {s.item_id for s in data.samples or []} \
        | {o.item_id for o in data.objections or [] if o.item_id} | ({data.objective.item_id} if data.objective and data.objective.item_id else set())
    if items:
        known = set((await db.execute(select(Products.id).where(Products.id.in_(items)))).scalars().all())
        if items - known:
            raise HTTPException(status_code=422, detail="صنف غير معروف")
    if data.products is not None:
        if len(data.products) > rules.MAX_PRODUCTS:
            raise HTTPException(status_code=422, detail="لحد 3 أصناف بالزيارة")
        if len({p.item_id for p in data.products}) != len(data.products) or len({p.sort_order for p in data.products}) != len(data.products):
            raise HTTPException(status_code=422, detail="كل صنف مرة وحدة، وكل ترتيب مرة وحدة")
        for p in data.products:
            if p.reaction is not None and p.reaction not in REACTIONS:
                raise HTTPException(status_code=422, detail="رد فعل غير معروف")
            if p.commitment is not None and p.commitment not in COMMITMENTS:
                raise HTTPException(status_code=422, detail="التزام غير معروف")
        for row in (await db.execute(select(CallProducts).where(CallProducts.call_id == call.id))).scalars().all():
            await db.delete(row)
        await db.flush()
        for p in data.products:
            db.add(CallProducts(call_id=call.id, item_id=p.item_id, sort_order=p.sort_order, reaction=p.reaction, commitment=p.commitment))
    if data.objections is not None:
        codes = {o.objection_code_id for o in data.objections}
        active = set((await db.execute(select(ObjectionCodes.id).where(ObjectionCodes.id.in_(codes or {-1}), ObjectionCodes.active.is_(True)))).scalars().all())
        if codes - active:
            raise HTTPException(status_code=422, detail="اعتراض غير معروف")
        for row in (await db.execute(select(CallObjections).where(CallObjections.call_id == call.id))).scalars().all():
            await db.delete(row)
        await db.flush()
        slide_ids = {o.slide_id for o in data.objections if o.slide_id}
        if slide_ids and len(set((await db.execute(select(MaterialSlides.id).where(MaterialSlides.id.in_(slide_ids)))).scalars().all())) != len(slide_ids):
            raise HTTPException(status_code=422, detail="شريحة غير معروفة")
        for o in data.objections:
            db.add(CallObjections(call_id=call.id, item_id=o.item_id, objection_code_id=o.objection_code_id, note=o.note, slide_id=o.slide_id))
    if data.key_messages is not None:
        await _save_key_messages(db, call, data.key_messages)
    if data.samples is not None:
        if any(s.quantity <= 0 for s in data.samples):
            raise HTTPException(status_code=422, detail="كمية كل عينة لازم عدد صحيح أكبر من صفر")
        for row in (await db.execute(select(CallSamples).where(CallSamples.call_id == call.id))).scalars().all():
            await db.delete(row)
        await db.flush()
        found = await stock_rules.lots(db, {s.lot_id for s in data.samples if s.lot_id})
        for s in data.samples:
            lot = found.get(s.lot_id) if s.lot_id else None
            if s.lot_id and (lot is None or lot.item_id != s.item_id):
                raise HTTPException(status_code=422, detail="الوجبة مو لهذا الصنف")
            db.add(CallSamples(call_id=call.id, item_id=s.item_id, lot_id=s.lot_id,
                               lot_no=lot.lot_no if lot else s.lot_no, quantity=s.quantity))
    if "signature" in data.model_fields_set:
        await _save_signature(db, call, data.signature)
    if data.objective is not None:
        row = (await db.execute(select(CallObjectives).where(CallObjectives.created_in_call_id == call.id))).scalars().first()
        if row is None:
            row = CallObjectives(doctor_id=call.doctor_id, rep_id=call.rep_id, created_in_call_id=call.id, status="open")
            db.add(row)
        row.text, row.due_date, row.item_id = data.objective.text.strip(), data.objective.due_date, data.objective.item_id
    if data.notes is not None:
        call.notes = data.notes
    sent = data.model_fields_set
    if "visit_purpose" in sent:
        if data.visit_purpose is not None and data.visit_purpose not in PURPOSES:
            raise HTTPException(status_code=422, detail="غرض الزيارة غير معروف")
        call.visit_purpose = data.visit_purpose
    if "pharmacy_id" in sent or "pharmacy_name" in sent:
        name = (data.pharmacy_name or "").strip() or None
        if data.pharmacy_id is not None:
            pharmacy = await db.get(Pharmacies, data.pharmacy_id)
            if pharmacy is None:
                raise HTTPException(status_code=422, detail="الصيدلية غير موجودة")
            name = pharmacy.name
        call.pharmacy_id, call.pharmacy_name = data.pharmacy_id, name
    if data.manager_id is not None:
        await _check_manager(db, data.manager_id)
        call.manager_id = data.manager_id
    await db.flush()
    products, samples, _ = await rules.parts(db, call.id)
    call.call_type = rules.call_type(len(products), len(samples))
    if call.status == "planned":
        call.status = "saved"
    call.updated_at = rules.now()


@router.put("/{call_id:int}")
async def save_call(call_id: int, data: SaveRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Save Draft: replaces the lists that are sent."""
    call = await _own(db, current_user, call_id)
    rules.require_editable(call)
    settings = await rules.get_settings(db)
    rules.require_open_month(call.planned_date, settings)
    was_unlocked = call.first_submitted_at is not None
    await _save_parts(db, call, data)
    if was_unlocked:  # a change after the manager opened it
        await rules.audit(db, call.id, "edit", current_user.id, current_user.name,
                          details={k: v for k, v in data.model_dump(exclude_none=True).items() if k != "signature"})
    await db.commit()
    return await _out(db, call, settings)


class SubmitRequest(SaveRequest):
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    accuracy: Optional[float] = Field(None, ge=0)
    propose_location: bool = False  # the doctor has no location: this check-in may become it
    at: Optional[datetime] = None  # when Submit was pressed on the iPad (offline queue); default: now


@router.post("/{call_id:int}/submit")
async def submit_call(call_id: int, data: SubmitRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    call = await _own(db, current_user, call_id)
    rules.require_editable(call)
    settings = await rules.get_settings(db)
    rules.require_open_month(call.planned_date, settings)
    if call.check_in_at is None:
        raise HTTPException(status_code=422, detail="سجّل الوصول (Check In) أول")
    if data.lat is None or data.lng is None:
        raise HTTPException(status_code=422, detail="موقع الإرسال مطلوب، فعّل الموقع")
    await _save_parts(db, call, SaveRequest(**data.model_dump(include=set(SaveRequest.model_fields), exclude_unset=True)))
    products, samples, objective = await rules.parts(db, call.id)
    rules.require_submittable(products, samples, objective)
    if not call.visit_purpose:
        raise HTTPException(status_code=422, detail="اختر غرض الزيارة (Visit Purpose)")
    rows = [(s.item_id, s.lot_id, s.quantity) for s in samples]
    if rows:
        if (await db.execute(select(CallSignatures.id).where(CallSignatures.call_id == call.id))).first() is None:
            raise HTTPException(status_code=422, detail="توقيع الطبيب مطلوب لاستلام العينات")
        await stock_rules.check_call_samples(db, call.rep_id, call.id, call.planned_date, rows)
    # the stock follows the call (also after an unlock: only the difference moves)
    await stock_rules.settle_call(db, rep_id=call.rep_id, call_id=call.id, samples=rows,
                                  by_user_id=str(current_user.id), by_name=current_user.name)
    stamp = rules.client_time(data.at, call.planned_date, not_before=call.check_in_at)
    if call.first_submitted_at is not None:
        # a resubmit after a manager's unlock: the unlock is the approval, and the call stays as late
        # (or on time) as it was when first sent (the user's rule, 2026-12-18)
        is_late = bool(call.is_late)
    else:
        is_late = rules.late_state(call.planned_date, settings, approved=call.late_approved_at is not None,
                                   on=rules.local_date(stamp) if data.at else None)

    doctor = await db.get(Doctors, call.doctor_id)
    first = products[0] if products else None
    first_name = (await db.execute(select(Products.name).where(Products.id == first.item_id))).scalar() if first else None
    log = await rules.mirror_log(db, call, doctor.name if doctor else "", (first.item_id, first_name) if first else None)

    call.is_late = is_late
    call.flags = ",".join(await rules.compute_flags(db, call, settings)) or None
    call.submit_lat, call.submit_lng, call.submit_at = data.lat, data.lng, stamp
    call.submitted_at = stamp
    call.first_submitted_at = call.first_submitted_at or stamp
    call.activity_log_id = log.id
    resubmit = call.first_submitted_at != stamp
    if not resubmit:  # a resend after an unlock leaves the objectives of later visits alone
        await rules.close_open_objectives(db, call, objective.id)
    await db.flush()
    call.status = "submitted"
    call.updated_at = rules.now()
    await db.flush()
    await rules.plan_objective(db, call, objective, str(current_user.id))
    await rules.audit(db, call.id, "submit", current_user.id, current_user.name, details={"resubmit": True} if resubmit else None)
    # the visit check (distance, location proposal) on the reports row, measured with the call radius;
    # a resubmit after an unlock refreshes the same check
    row = (await db.execute(select(VisitChecks).where(VisitChecks.log_id == log.id))).scalars().first()
    check = {}
    if row is None:
        check = await record_visit(db, log, call.check_in_accuracy_m, propose=data.propose_location)
        row = (await db.execute(select(VisitChecks).where(VisitChecks.log_id == log.id))).scalars().first()
    else:
        row.accuracy_m, row.distance_m = call.check_in_accuracy_m, call.distance_to_doctor_m
    if row is not None:
        row.radius_m = settings["call_radius_m"]
    await db.commit()
    out = await _out(db, call, settings)
    out["location_saved"] = check.get("location_saved", False)
    return out


class ReasonRequest(BaseModel):
    reason: str = Field(..., min_length=2, max_length=500)


@router.post("/{call_id:int}/cancel")
async def cancel_call(call_id: int, data: ReasonRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """No delete: the call is cancelled with a reason (a submitted one after a manager unlocks it)."""
    call = await _call(db, call_id)
    role = await _readable(db, current_user, call)
    if role == REP_ROLE:
        await _own(db, current_user, call_id)
    elif role not in LEADS:
        raise HTTPException(status_code=403, detail="الإلغاء للمندوب أو المدير")
    rules.require_editable(call)
    settings = await rules.get_settings(db)
    rules.require_open_month(call.planned_date, settings)
    await rules.hide_mirror(db, call)
    # samples it gave go back to the rep's stock (a reversing row)
    await stock_rules.settle_call(db, rep_id=call.rep_id, call_id=call.id, samples=[],
                                  by_user_id=str(current_user.id), by_name=current_user.name)
    objective = (await db.execute(select(CallObjectives).where(CallObjectives.created_in_call_id == call.id))).scalars().first()
    if objective is not None and objective.status == "open":
        objective.status = "dropped"
    call.status, call.cancel_reason, call.updated_at = "cancelled", data.reason.strip(), rules.now()
    await rules.audit(db, call.id, "cancel", current_user.id, current_user.name, reason=data.reason.strip())
    await db.commit()
    return await _out(db, call, settings)


# ---------------------------------------------------------------- manager

async def _lead_call(db: AsyncSession, user: UserResponse, call_id: int) -> DoctorCalls:
    await _lead(db, user)
    call = await _call(db, call_id)
    await _readable(db, user, call)
    return call


@router.post("/{call_id:int}/unlock")
async def unlock_call(call_id: int, data: ReasonRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    call = await _lead_call(db, current_user, call_id)
    if call.status != "submitted":
        raise HTTPException(status_code=409, detail="الزيارة مو مرسلة")
    settings = await rules.get_settings(db)
    rules.require_open_month(call.planned_date, settings)
    call.status, call.updated_at = "saved", rules.now()
    if call.late_approved_at is None:  # the unlock lets the rep send it again, however old it is
        call.late_approved_by, call.late_approved_at = current_user.name or str(current_user.id), rules.now()
    await rules.audit(db, call.id, "unlock", current_user.id, current_user.name, reason=data.reason.strip())
    await db.commit()
    return await _out(db, call, settings)


@router.get("/{call_id:int}/signature")
async def call_signature(call_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    call = await _call(db, call_id)
    await _readable(db, current_user, call)
    row = (await db.execute(select(CallSignatures).where(CallSignatures.call_id == call.id))).scalars().first()
    if row is None:
        raise HTTPException(status_code=404, detail="لا يوجد توقيع")
    return Response(content=row.image, media_type=row.mime, headers={"Cache-Control": "private, max-age=300"})


@router.post("/{call_id:int}/approve-late")
async def approve_late(call_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    call = await _lead_call(db, current_user, call_id)
    rules.require_editable(call)
    settings = await rules.get_settings(db)
    rules.require_open_month(call.planned_date, settings)
    call.late_approved_by, call.late_approved_at, call.updated_at = current_user.name or str(current_user.id), rules.now(), rules.now()
    await db.commit()
    return await _out(db, call, settings)


class ObjectionCodeIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    code: Optional[str] = Field(None, pattern=r"^[a-z][a-z0-9_]{1,40}$")
    item_id: Optional[int] = None
    active: bool = True


@router.post("/objection-codes", status_code=201)
async def add_objection_code(data: ObjectionCodeIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _lead(db, current_user)
    code = data.code or "_".join(data.name.lower().split())[:40]
    if (await db.execute(select(ObjectionCodes.id).where(ObjectionCodes.code == code))).first():
        raise HTTPException(status_code=409, detail="الرمز موجود")
    last = (await db.execute(select(ObjectionCodes.sort).order_by(ObjectionCodes.sort.desc()).limit(1))).scalar() or 0
    row = ObjectionCodes(code=code, name=data.name.strip(), item_id=data.item_id, active=data.active, sort=last + 1)
    db.add(row)
    await db.commit()
    return {"id": row.id, "code": row.code, "name": row.name, "item_id": row.item_id, "active": row.active}


@router.put("/objection-codes/{code_id}")
async def edit_objection_code(code_id: int, data: ObjectionCodeIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The name, product and active flag change; the code stays (old calls keep pointing at it)."""
    await _lead(db, current_user)
    row = await db.get(ObjectionCodes, code_id)
    if row is None:
        raise HTTPException(status_code=404, detail="غير موجود")
    row.name, row.item_id, row.active = data.name.strip(), data.item_id, data.active
    await db.commit()
    return {"id": row.id, "code": row.code, "name": row.name, "item_id": row.item_id, "active": row.active}


@router.put("/settings")
async def save_settings(data: dict, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _lead(db, current_user)
    for key, value in data.items():
        if key not in rules.SETTINGS_RANGES:
            raise HTTPException(status_code=422, detail=f"إعداد غير معروف: {key}")
        lo, hi = rules.SETTINGS_RANGES[key]
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail=f"قيمة غير صحيحة: {key}")
        if not lo <= v <= hi:
            raise HTTPException(status_code=422, detail=f"{key} لازم بين {lo} و {hi}")
        row = await db.get(Cycle_settings, key)
        if row is None:
            db.add(Cycle_settings(key=key, value=v))
        else:
            row.value = v
    await db.commit()
    return await rules.get_settings(db)
