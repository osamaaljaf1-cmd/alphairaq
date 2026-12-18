"""Double visit (field coaching) — see models/coaching.py for the life of a session.

Manager side: team, brief, start a session with a day plan, join a visit by scanning the rep's QR,
rate it, judge the previous plan and past training, end the day, send the report (with training
needs), close a training once done. Rep side: the active session (with the secret that signs the
QR), check-in, report sign-off, notifications. Admin: rename the option lists."""
import json
import logging
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.app_users import App_users
from models.coaching import (
    COMPLIANCE, DEFAULT_OPTIONS, GOAL_RESULTS, MANAGER_ROLES, TRAINING_RESULTS, Coaching_options, Coaching_plan_items,
    Coaching_sessions, Coaching_trainings, Coaching_visits,
)
from models.areas import Areas
from models.representative_areas import Representative_areas
from models.representatives import Representatives
from schemas.auth import UserResponse
from services.access import require_admin, require_view_any
from services.area_scope import expand_area_ids, get_customer_scope
from services.coaching_brief import BAGHDAD, build_brief, dumps, rep_pharmacies
from services.coaching_qr import haversine_m, parse_and_verify, verification_flag
from services.coaching_scoring import ROUTE_TIME_KEY, summarize
from models.coaching import ROUTE_TIME_LABEL
from services.feature_permissions import has_feature
from services.permission_check import resolve_user_role

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/coaching", tags=["coaching"])

# the reps a manager coaches: pharmacy reps, and the medical reps (their doctor visits, instruction 7)
REP_ROLES = ("rep", "scientific")
OPTION_KINDS = ("criterion", "strength", "development", "goal", "training", "reason", "external")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today() -> str:
    return _now().astimezone(BAGHDAD).date().isoformat()


def _loads(value, default):
    try:
        return json.loads(value) if value else default
    except ValueError:
        return default


async def _my_rep(db: AsyncSession, user: UserResponse) -> Optional[Representatives]:
    return (await db.execute(select(Representatives).where(Representatives.user_id == user.id))).scalars().first()


async def _display_name(db: AsyncSession, user_id: str) -> str:
    rep = (await db.execute(select(Representatives.name).where(Representatives.user_id == user_id))).scalars().first()
    if rep:
        return rep
    app = (await db.execute(select(App_users.name).where(App_users.user_id == user_id))).scalars().first()
    return app or ""


async def _team_ids(db: AsyncSession, user: UserResponse) -> Optional[List[int]]:
    """The reps this caller may coach; None = every rep (admin / unrestricted roles)."""
    scope = await get_customer_scope(db, user)
    return None if scope.unrestricted else list(scope.rep_ids)


async def _require_coach(db: AsyncSession, user: UserResponse, representative_id: Optional[int] = None) -> Optional[str]:
    role = await require_view_any(db, user, ("coaching",))
    if role not in ("manager", "admin", None):  # other roles only read the reports
        raise HTTPException(status_code=403, detail="الـ Double Visit يبدؤها المدير")
    if representative_id is not None:
        team = await _team_ids(db, user)
        if team is not None and representative_id not in team:
            raise HTTPException(status_code=403, detail="هذا المندوب ليس من فريقك")
    return role


async def _load_options(db: AsyncSession, include_inactive: bool = False) -> Dict[str, List[dict]]:
    rows = (await db.execute(select(Coaching_options))).scalars().all()
    have = {(r.kind, r.key) for r in rows}  # an inactive row counts: never revived, never duplicated
    # a list or a key added later gets its default (e.g. the opening / knowledge / objections criteria)
    missing = [(i, d) for i, d in enumerate(DEFAULT_OPTIONS) if (d[0], d[1]) not in have]
    if missing:
        for i, (kind, key, label) in missing:
            db.add(Coaching_options(kind=kind, key=key, label=label, sort=i, active=True))
        try:
            await db.commit()
        except IntegrityError:  # another request seeded them at the same moment
            await db.rollback()
        rows = (await db.execute(select(Coaching_options))).scalars().all()
    out: Dict[str, List[dict]] = {k: [] for k in OPTION_KINDS}
    for r in sorted(rows, key=lambda r: (r.sort, r.id)):
        if r.kind in out and (r.active or include_inactive):
            out[r.kind].append({"key": r.key, "label": r.label, "active": bool(r.active)})
    return out


def _keys(options: Dict[str, List[dict]], kind: str) -> List[str]:
    return [o["key"] for o in options[kind] if o["active"]]


async def _session_out(db: AsyncSession, s: Coaching_sessions) -> dict:
    return {
        "id": s.id,
        "status": s.status,
        "session_date": s.session_date,
        "representative_id": s.representative_id,
        "rep_user_id": s.rep_user_id,
        "rep_name": await _display_name(db, s.rep_user_id),
        "manager_user_id": s.manager_user_id,
        "manager_name": await _display_name(db, s.manager_user_id),
        "started_at": s.started_at,
        "ended_at": s.ended_at,
        "sent_at": s.sent_at,
        "signed_off_at": s.signed_off_at,
        "brief": _loads(s.brief_json, {}),
        "plan": _loads(s.plan_json, []),
        "route_time_score": s.route_time_score,
        "overall_pct": s.overall_pct,
        "strengths": _loads(s.strengths_json, []),
        "development_area": s.development_area,
        "development_note": s.development_note,
        "rep_comment": s.rep_comment,
        "visit_reason": s.visit_reason,
        "focus": _loads(s.focus_json, []),
        "success_measure": s.success_measure,
        "goal_result": s.goal_result,
        "goal_note": s.goal_note,
        "external_factor": s.external_factor,
        "external_note": s.external_note,
    }


async def _check_setup(db: AsyncSession, visit_reason: Optional[str], focus: Optional[List[str]], required: bool) -> None:
    """The pre-coaching setup: a known reason and one or two distinct skills to coach."""
    if not required and visit_reason is None and not focus:
        return
    options = await _load_options(db)
    if visit_reason not in _keys(options, "reason"):
        raise HTTPException(status_code=422, detail="اختر سبب النزول")
    skills = set(_keys(options, "criterion")) | {ROUTE_TIME_KEY}
    focus = focus or []
    if not 1 <= len(focus) <= 2 or len(set(focus)) != len(focus) or not set(focus) <= skills:
        raise HTTPException(status_code=422, detail="اختر محور تركيز واحد أو اثنين")


# ---------------------------------------------------------------- team, brief, options

@router.get("/team")
async def get_team(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _require_coach(db, current_user)
    team = await _team_ids(db, current_user)
    q = select(Representatives).where(Representatives.role.in_(REP_ROLES))
    if team is not None:
        q = q.where(Representatives.id.in_(team or [-1]))
    reps = (await db.execute(q.order_by(Representatives.name))).scalars().all()
    return [{"representative_id": r.id, "name": r.name, "user_id": r.user_id} for r in reps]


@router.get("/brief")
async def get_brief(
    representative_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await _require_coach(db, current_user, representative_id)
    return await build_brief(db, representative_id, _now())


@router.get("/options")
async def get_options(
    include_inactive: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    return await _load_options(db, include_inactive)


class OptionItem(BaseModel):
    key: str = Field(..., min_length=1, max_length=40)
    label: str = Field(..., min_length=1, max_length=120)
    active: bool = True


class SetOptionsRequest(BaseModel):
    kind: str
    items: List[OptionItem]


@router.put("/options")
async def set_options(data: SetOptionsRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await require_admin(db, current_user, strict=True)
    if data.kind not in OPTION_KINDS:
        raise HTTPException(status_code=422, detail="نوع قائمة غير معروف")
    await _load_options(db)  # make sure the defaults exist before editing them
    existing = {r.key: r for r in (await db.execute(select(Coaching_options).where(Coaching_options.kind == data.kind))).scalars().all()}
    sent = set()
    for i, item in enumerate(data.items):
        sent.add(item.key)
        row = existing.get(item.key)
        if row is None:
            db.add(Coaching_options(kind=data.kind, key=item.key, label=item.label.strip(), sort=i, active=item.active))
        else:
            row.label, row.sort, row.active = item.label.strip(), i, item.active
    for key, row in existing.items():  # never deleted: old reports still show their labels
        if key not in sent:
            row.active = False
    await db.commit()
    return await _load_options(db, include_inactive=True)


# ---------------------------------------------------------------- sessions

class PlanItem(BaseModel):
    pharmacy_id: int
    goal: str
    note: Optional[str] = Field(None, max_length=300)


class StartSessionRequest(BaseModel):
    representative_id: int
    plan: List[PlanItem] = []
    visit_reason: Optional[str] = None
    focus: List[str] = []
    success_measure: Optional[str] = Field(None, max_length=300)


@router.post("/sessions")
async def start_session(data: StartSessionRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _require_coach(db, current_user, data.representative_id)
    rep = (await db.execute(select(Representatives).where(Representatives.id == data.representative_id))).scalars().first()
    if not rep or not rep.user_id:
        raise HTTPException(status_code=404, detail="المندوب غير موجود")
    busy = (await db.execute(select(Coaching_sessions.id).where(
        Coaching_sessions.manager_user_id == current_user.id, Coaching_sessions.status == "active"
    ))).scalars().first()
    if busy:
        raise HTTPException(status_code=409, detail="لديك جولة نشطة، أنهِها قبل بدء جولة جديدة")
    await _check_setup(db, data.visit_reason, data.focus, required=True)

    options = await _load_options(db)
    goals = set(_keys(options, "goal"))
    names = dict(await rep_pharmacies(db, rep.id))
    plan = []
    for item in data.plan:
        if item.goal not in goals:
            raise HTTPException(status_code=422, detail="هدف غير معروف في خطة اليوم")
        if item.pharmacy_id not in names:
            raise HTTPException(status_code=422, detail="صيدلية خارج منطقة المندوب")
        plan.append({"pharmacy_id": item.pharmacy_id, "pharmacy_name": names[item.pharmacy_id], "goal": item.goal,
                     "note": (item.note or "").strip() or None})

    me = await _my_rep(db, current_user)
    brief = await build_brief(db, rep.id, _now())
    prev_id = (await db.execute(select(Coaching_sessions.id).where(
        Coaching_sessions.representative_id == rep.id, Coaching_sessions.status == "signed_off",
    ).order_by(Coaching_sessions.signed_off_at.desc()).limit(1))).scalars().first()
    s = Coaching_sessions(
        manager_user_id=current_user.id, manager_rep_id=me.id if me else None,
        representative_id=rep.id, rep_user_id=rep.user_id, session_date=_today(), status="active",
        started_at=_now(), brief_json=dumps(brief), plan_json=dumps(plan), session_secret=secrets.token_hex(16),
        prev_session_id=prev_id, visit_reason=data.visit_reason, focus_json=dumps(data.focus),
        success_measure=(data.success_measure or "").strip() or None,
    )
    db.add(s)
    await db.commit()
    await db.refresh(s)
    logger.info("Coaching session %s started by %s for rep %s", s.id, current_user.id, rep.id)
    return await _session_out(db, s)


# ---------------------------------------------------------------- joint visits

async def rep_doctors(db: AsyncSession, s: Coaching_sessions) -> Dict[int, str]:
    """The doctors a medical rep may visit with the manager that day: his own, and any doctor he has
    a call with that day."""
    from models.doctor_calls import DoctorCalls
    from models.doctors import Doctors

    rows = dict((await db.execute(select(Doctors.id, Doctors.name).where(
        Doctors.representative_id == s.representative_id, Doctors.is_active.isnot(False)))).all())
    called = set((await db.execute(select(DoctorCalls.doctor_id).where(
        DoctorCalls.user_id == s.rep_user_id, DoctorCalls.planned_date == date.fromisoformat(s.session_date),
        DoctorCalls.status != "cancelled"))).scalars().all()) - set(rows)
    if called:
        rows.update(dict((await db.execute(select(Doctors.id, Doctors.name).where(Doctors.id.in_(called)))).all()))
    return {i: n or "" for i, n in rows.items()}


async def _place(db: AsyncSession, s: Coaching_sessions, place_id: int) -> tuple:
    """(pharmacy_id, doctor_id, name) of a check-in / QR place: a pharmacy id, or -doctor_id."""
    if place_id < 0:
        doctors = await rep_doctors(db, s)
        if -place_id not in doctors:
            raise HTTPException(status_code=422, detail="طبيب مو من أطباء المندوب")
        return 0, -place_id, doctors[-place_id]
    names = dict(await rep_pharmacies(db, s.representative_id))
    if place_id not in names:
        raise HTTPException(status_code=422, detail="صيدلية خارج منطقة المندوب")
    return place_id, None, names[place_id]


def _place_id(v: Coaching_visits) -> int:
    return -v.doctor_id if v.doctor_id else v.pharmacy_id


def _visit_out(v: Coaching_visits) -> dict:
    return {
        "visit_uuid": v.visit_uuid,
        "session_id": v.session_id,
        "pharmacy_id": v.pharmacy_id,
        "doctor_id": v.doctor_id,
        "place_id": _place_id(v),
        "pharmacy_name": v.pharmacy_name,
        "checkin_at": v.checkin_at,
        "scanned_at": v.scanned_at,
        "joined": v.scanned_at is not None,
        "verification": v.verification,
        "distance_m": round(v.distance_m, 1) if v.distance_m is not None else None,
        "manager_role": v.manager_role,
        "scores": _loads(v.scores_json, {}),
        "note": v.note,
        "rated_at": v.rated_at,
        "rep_activity_log_id": v.rep_activity_log_id,
    }


def _verify_position(v: Coaching_visits) -> None:
    """Re-judge the joint check-in once both sides' positions are known (either may arrive first)."""
    rep, mgr = (v.rep_lat, v.rep_lng), (v.mgr_lat, v.mgr_lng)
    v.distance_m = None if None in rep or None in mgr else haversine_m(rep[0], rep[1], mgr[0], mgr[1])
    v.verification = verification_flag(rep, mgr) if v.scanned_at is not None else None


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _session(db: AsyncSession, session_id: int) -> Coaching_sessions:
    s = (await db.execute(select(Coaching_sessions).where(Coaching_sessions.id == session_id))).scalars().first()
    if not s:
        raise HTTPException(status_code=404, detail="الجولة غير موجودة")
    return s


async def _visit(db: AsyncSession, visit_uuid: str) -> Optional[Coaching_visits]:
    return (await db.execute(select(Coaching_visits).where(Coaching_visits.visit_uuid == visit_uuid))).scalars().first()


@router.get("/mine/active")
async def my_active_session(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The rep's coaching day running today, with the secret their phone signs the QR codes with."""
    s = (await db.execute(select(Coaching_sessions).where(
        Coaching_sessions.rep_user_id == current_user.id, Coaching_sessions.status == "active",
        Coaching_sessions.session_date == _today(),
    ).order_by(Coaching_sessions.id.desc()))).scalars().first()
    if not s:
        return None
    pharmacies = await rep_pharmacies(db, s.representative_id)
    options = await _load_options(db, include_inactive=True)
    skill_labels = {o["key"]: o["label"] for o in options["criterion"]} | {ROUTE_TIME_KEY: ROUTE_TIME_LABEL}
    return {
        "reason_label": next((o["label"] for o in options["reason"] if o["key"] == s.visit_reason), None),
        "focus_labels": [skill_labels.get(k, k) for k in _loads(s.focus_json, [])],
        "success_measure": s.success_measure,
        "session_id": s.id,
        "manager_name": await _display_name(db, s.manager_user_id),
        "session_secret": s.session_secret,
        "plan": _loads(s.plan_json, []),
        "pharmacies": [{"id": pid, "name": name} for pid, name in sorted(pharmacies, key=lambda p: p[1])],
        # a doctor visit: its QR / check-in carry -doctor_id in the place field
        "doctors": [{"id": did, "name": name} for did, name in sorted((await rep_doctors(db, s)).items(), key=lambda d: d[1])],
    }


class CheckinRequest(BaseModel):
    session_id: int
    visit_uuid: str = Field(..., min_length=8, max_length=64)
    pharmacy_id: int
    checkin_at: Optional[datetime] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    acc: Optional[float] = None


@router.post("/visits/checkin")
async def rep_checkin(data: CheckinRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    s = await _session(db, data.session_id)
    if s.rep_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")
    if s.status != "active":
        raise HTTPException(status_code=409, detail="الجولة ليست نشطة")
    pharmacy_id, doctor_id, name = await _place(db, s, data.pharmacy_id)
    v = await _visit(db, data.visit_uuid)
    if v is None:
        v = Coaching_visits(session_id=s.id, visit_uuid=data.visit_uuid, pharmacy_id=pharmacy_id, doctor_id=doctor_id, pharmacy_name=name)
        db.add(v)
    elif v.session_id != s.id or _place_id(v) != data.pharmacy_id:
        raise HTTPException(status_code=400, detail="رمز الزيارة لا يطابق هذه الجولة")
    v.checkin_at = _utc(data.checkin_at) or _now()
    v.rep_lat, v.rep_lng, v.rep_acc = data.lat, data.lng, data.acc
    _verify_position(v)
    await db.commit()
    return _visit_out(v)


class JoinRequest(BaseModel):
    qr: str = Field(..., max_length=300)
    scanned_at: datetime
    lat: Optional[float] = None
    lng: Optional[float] = None
    acc: Optional[float] = None


@router.post("/visits/join")
async def manager_join(data: JoinRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The manager scanned the rep's QR. May arrive hours later from an offline phone: the code is
    judged against the phone's scan time, which must fall on the session's day."""
    parts = data.qr.strip().split("|")
    try:
        session_id = int(parts[1])
    except (IndexError, ValueError):
        raise HTTPException(status_code=400, detail="هذا الرمز ليس رمز Double Visit")
    s = (await db.execute(select(Coaching_sessions).where(Coaching_sessions.id == session_id))).scalars().first()
    if not s:
        raise HTTPException(status_code=400, detail="الجولة غير موجودة أو انتهت")
    if s.manager_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")
    scanned_at = _utc(data.scanned_at)
    if scanned_at > _now() + timedelta(minutes=5) or scanned_at.astimezone(BAGHDAD).date().isoformat() != s.session_date:
        raise HTTPException(status_code=400, detail="وقت المسح خارج يوم الجولة")
    try:
        qr = parse_and_verify(data.qr, lambda sid: s.session_secret if sid == s.id else None, scanned_at)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    v = await _visit(db, qr.visit_uuid)
    if v is None:
        if s.status != "active":
            raise HTTPException(status_code=409, detail="الجولة ليست نشطة")
        pharmacy_id, doctor_id, name = await _place(db, s, qr.pharmacy_id)
        v = Coaching_visits(session_id=s.id, visit_uuid=qr.visit_uuid, pharmacy_id=pharmacy_id, doctor_id=doctor_id, pharmacy_name=name)
        db.add(v)
    elif v.session_id != s.id or _place_id(v) != qr.pharmacy_id:
        raise HTTPException(status_code=400, detail="رمز الزيارة لا يطابق هذه الجولة")
    elif s.status not in ("active", "ended"):  # a replayed scan must not touch a sent report
        raise HTTPException(status_code=409, detail="أُرسل التقرير، لا يمكن تعديل الزيارة")
    if v.scanned_at is None:
        v.scanned_at = scanned_at
    if data.lat is not None and data.lng is not None:
        v.mgr_lat, v.mgr_lng, v.mgr_acc = data.lat, data.lng, data.acc
    _verify_position(v)
    await db.commit()
    return _visit_out(v)


@router.get("/visits/{visit_uuid}/status")
async def visit_status(visit_uuid: str, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    v = await _visit(db, visit_uuid)
    if v is None:
        return {"joined": False}
    s = await _session(db, v.session_id)
    if current_user.id not in (s.rep_user_id, s.manager_user_id):
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")
    return {"joined": v.scanned_at is not None}


class RatingRequest(BaseModel):
    manager_role: str
    scores: Dict[str, int]
    note: Optional[str] = Field(None, max_length=1000)


@router.put("/visits/{visit_uuid}/rating")
async def rate_visit(visit_uuid: str, data: RatingRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    v = await _visit(db, visit_uuid)
    if v is None or v.scanned_at is None:
        raise HTTPException(status_code=404, detail="الزيارة لم تبدأ بمسح رمز المندوب")
    s = await _session(db, v.session_id)
    if s.manager_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")
    if s.status not in ("active", "ended"):
        raise HTTPException(status_code=409, detail="أُرسل التقرير، لا يمكن تعديل التقييم")
    if data.manager_role not in MANAGER_ROLES:
        raise HTTPException(status_code=422, detail="دور المدير غير معروف")
    criteria = set(_keys(await _load_options(db), "criterion"))
    if set(data.scores) != criteria or any(not 1 <= v <= 5 for v in data.scores.values()):
        raise HTTPException(status_code=422, detail="قيّم كل المحاور من 1 إلى 5")
    v.manager_role = data.manager_role
    v.scores_json = dumps(data.scores)
    v.note = (data.note or "").strip() or None
    v.rated_at = _now()
    await db.commit()
    return _visit_out(v)


# ---------------------------------------------------------------- report, sign-off, lists, notifications

SIGNOFF_GRACE = timedelta(days=3)


def _signoff_overdue(s: Coaching_sessions) -> bool:
    return s.status == "sent" and s.sent_at is not None and _utc(s.sent_at) < _now() - SIGNOFF_GRACE


def _day_bounds(session_date: str) -> tuple[datetime, datetime]:
    start = datetime.fromisoformat(session_date).replace(tzinfo=BAGHDAD)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


async def _can_view(db: AsyncSession, user: UserResponse, s: Coaching_sessions) -> None:
    if user.id in (s.manager_user_id, s.rep_user_id):
        return
    role = await require_view_any(db, user, ("coaching",))
    if role in REP_ROLES + ("manager",):
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")


async def _link_rep_visits(db: AsyncSession, s: Coaching_sessions, visits: List[Coaching_visits]) -> None:
    """Tie each joint visit to the rep's own pharmacy-visit log of that pharmacy on that day
    (the rep fills it as on any other day, before or after the manager rates)."""
    from models.activity_logs import Activity_logs

    start, end = _day_bounds(s.session_date)
    changed = False
    from models.doctor_calls import DoctorCalls

    for v in visits:
        if v.rep_activity_log_id is not None:
            continue
        if v.doctor_id:  # a doctor visit: the rep's submitted doctor call of that doctor that day
            log_id = (await db.execute(select(DoctorCalls.activity_log_id).where(
                DoctorCalls.user_id == s.rep_user_id, DoctorCalls.doctor_id == v.doctor_id,
                DoctorCalls.planned_date == date.fromisoformat(s.session_date), DoctorCalls.status == "submitted",
                DoctorCalls.activity_log_id.isnot(None)).order_by(DoctorCalls.id.desc()).limit(1))).scalars().first()
            if log_id is not None:
                v.rep_activity_log_id = log_id
                changed = True
            continue
        log_id = (await db.execute(
            select(Activity_logs.id).where(
                Activity_logs.type == "pharmacy_visit", Activity_logs.user_id == s.rep_user_id,
                Activity_logs.pharmacy_id == v.pharmacy_id,
                Activity_logs.timestamp >= start, Activity_logs.timestamp < end,
            ).order_by(Activity_logs.timestamp.desc()).limit(1)
        )).scalars().first()
        if log_id is not None:
            v.rep_activity_log_id = log_id
            changed = True
    if changed:
        await db.commit()


async def _criteria(db: AsyncSession, visits: List[Coaching_visits]) -> List[str]:
    keys = _keys(await _load_options(db), "criterion")
    for v in visits:  # a criterion the admin switched off later still shows on old reports
        for k in _loads(v.scores_json, {}):
            if k not in keys:
                keys.append(k)
    return keys


def _summary_input(visits: List[Coaching_visits]) -> List[dict]:
    return [{"manager_role": v.manager_role, "scores": _loads(v.scores_json, {})} for v in visits if v.scanned_at is not None]


def _area_pct(summary: dict, area: str) -> Optional[float]:
    """One skill as a percentage of the day: a criterion's mean, or the day-level route/time score."""
    if area == ROUTE_TIME_KEY:
        value = summary.get("route_time")
    else:
        value = summary.get("per_criterion", {}).get(area)
    return round(value / 5 * 100, 1) if value is not None else None


async def _prev_plan(db: AsyncSession, s: Coaching_sessions, summary: dict) -> Optional[dict]:
    """The development point agreed on the rep's last signed day, its score then and today, and the
    manager's verdict on whether the rep applied it."""
    if not s.prev_session_id:
        return None
    prev = await db.get(Coaching_sessions, s.prev_session_id)
    if not prev or not prev.development_area:
        return None
    prev_visits = (await db.execute(select(Coaching_visits).where(Coaching_visits.session_id == prev.id))).scalars().all()
    prev_summary = summarize(_summary_input(prev_visits), prev.route_time_score, await _criteria(db, prev_visits))
    return {
        "session_id": prev.id, "session_date": prev.session_date,
        "area": prev.development_area, "note": prev.development_note,
        "before_pct": _area_pct(prev_summary, prev.development_area),
        "today_pct": _area_pct(summary, prev.development_area),
        "compliance": s.prev_plan_compliance, "compliance_note": s.prev_plan_note,
    }


def _training_out(t: Coaching_trainings, rep_name: Optional[str] = None) -> dict:
    out = {
        "id": t.id, "session_id": t.session_id, "representative_id": t.representative_id,
        "topic": t.topic, "note": t.note, "status": t.status, "created_at": t.created_at,
        "trained_at": t.trained_at, "trained_note": t.trained_note,
        "check_session_id": t.check_session_id, "check_result": t.check_result,
        "check_note": t.check_note, "checked_at": t.checked_at,
    }
    if rep_name is not None:
        out["rep_name"] = rep_name
    return out


async def _followup_trainings(db: AsyncSession, s: Coaching_sessions) -> tuple[list, list]:
    """(to judge on this day, flagged but not trained yet). Once the report is sent, only what this
    day actually judged stays on it."""
    judged = (await db.execute(select(Coaching_trainings).where(
        Coaching_trainings.check_session_id == s.id).order_by(Coaching_trainings.id))).scalars().all()
    if s.status not in ("active", "ended"):
        return list(judged), []
    waiting = (await db.execute(select(Coaching_trainings).where(
        Coaching_trainings.representative_id == s.representative_id, Coaching_trainings.status == "trained",
        Coaching_trainings.check_session_id.is_(None), Coaching_trainings.session_id != s.id,
    ).order_by(Coaching_trainings.id))).scalars().all()
    still_open = (await db.execute(select(Coaching_trainings).where(
        Coaching_trainings.representative_id == s.representative_id, Coaching_trainings.status == "open",
        Coaching_trainings.session_id != s.id,
    ).order_by(Coaching_trainings.id))).scalars().all()
    return list(judged) + list(waiting), list(still_open)


async def _session_detail(db: AsyncSession, s: Coaching_sessions) -> dict:
    from models.orders import Orders

    visits = (await db.execute(select(Coaching_visits).where(Coaching_visits.session_id == s.id).order_by(Coaching_visits.id))).scalars().all()
    await _link_rep_visits(db, s, visits)
    start, end = _day_bounds(s.session_date)
    ordered = set()
    if visits:
        ordered = set((await db.execute(select(Orders.pharmacy_id).where(
            Orders.representative_id == s.representative_id,
            Orders.pharmacy_id.in_({v.pharmacy_id for v in visits}),
            Orders.created_at >= start, Orders.created_at < end,
        ))).scalars().all())

    y, m = (int(x) for x in s.session_date[:7].split("-"))
    prev = f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"
    prev_pcts = [p for p in (await db.execute(select(Coaching_sessions.overall_pct).where(
        Coaching_sessions.representative_id == s.representative_id,
        Coaching_sessions.status.in_(("sent", "signed_off")),
        Coaching_sessions.session_date.like(prev + "-%"),
    ))).scalars().all() if p is not None]

    out = await _session_out(db, s)
    from models.doctor_calls import DoctorCalls

    calls = {}
    if any(v.doctor_id for v in visits):  # the doctor call behind a doctor visit (its report opens from here)
        calls = dict((await db.execute(select(DoctorCalls.activity_log_id, DoctorCalls.id).where(
            DoctorCalls.activity_log_id.in_({v.rep_activity_log_id for v in visits if v.doctor_id and v.rep_activity_log_id} or {-1})))).all())
    out["visits"] = [dict(_visit_out(v), rep_visit_logged=v.rep_activity_log_id is not None,
                          had_order=bool(v.pharmacy_id) and v.pharmacy_id in ordered,
                          doctor_call_id=calls.get(v.rep_activity_log_id) if v.doctor_id else None) for v in visits]
    out["summary"] = summarize(_summary_input(visits), s.route_time_score, await _criteria(db, visits))
    out["last_month_pct"] = round(sum(prev_pcts) / len(prev_pcts), 1) if prev_pcts else None
    out["signoff_overdue"] = _signoff_overdue(s)
    out["prev_plan"] = await _prev_plan(db, s, out["summary"])
    to_check, still_open = await _followup_trainings(db, s)
    out["trainings_to_check"] = [_training_out(t) for t in to_check]
    out["trainings_open"] = [_training_out(t) for t in still_open]
    out["training_needs"] = [_training_out(t) for t in (await db.execute(
        select(Coaching_trainings).where(Coaching_trainings.session_id == s.id).order_by(Coaching_trainings.id)
    )).scalars().all()]
    return out


def _hide_scores(out: dict) -> dict:
    """A rep without the coaching_rep_scores permission reads what happened and what to work on —
    strengths, the development point, notes, goals and verdicts — but no number or ranking."""
    out.update(overall_pct=None, route_time_score=None, last_month_pct=None, scores_hidden=True)
    sm = out.get("summary")
    if sm:
        out["summary"] = dict(sm, overall_pct=None, route_time=None, top=None, lowest=None,
                              per_criterion={k: None for k in sm.get("per_criterion", {})})
    out["visits"] = [dict(v, scores={}) for v in out.get("visits", [])]
    if out.get("prev_plan"):
        out["prev_plan"] = dict(out["prev_plan"], before_pct=None, today_pct=None)
    return out


async def _rep_hidden(db: AsyncSession, user: UserResponse) -> bool:
    """True when this user is a rep whose role may not see coaching scores."""
    role = await resolve_user_role(db, user)
    return role in REP_ROLES and not await has_feature(db, role, "coaching_rep_scores")


async def _detail_for(db: AsyncSession, user: UserResponse, s: Coaching_sessions) -> dict:
    out = await _session_detail(db, s)
    if user.id == s.rep_user_id and user.id != s.manager_user_id and await _rep_hidden(db, user):
        return _hide_scores(out)
    out["scores_hidden"] = False
    return out


@router.get("/sessions")
async def list_sessions(
    status: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    role = await resolve_user_role(db, current_user)
    q = select(Coaching_sessions)
    if role in REP_ROLES:
        q = q.where(Coaching_sessions.rep_user_id == current_user.id)
    elif role == "manager":
        q = q.where(Coaching_sessions.manager_user_id == current_user.id)
    else:
        await require_view_any(db, current_user, ("coaching",))
    if status:
        q = q.where(Coaching_sessions.status == status)
    rows = (await db.execute(q.order_by(Coaching_sessions.id.desc()).limit(500))).scalars().all()
    names: Dict[str, str] = {}
    for uid in {r.rep_user_id for r in rows} | {r.manager_user_id for r in rows}:
        names[uid] = await _display_name(db, uid)  # once per person, not twice per row
    hidden = role in REP_ROLES and await _rep_hidden(db, current_user)
    return [{
        "id": s.id, "session_date": s.session_date, "status": s.status,
        "representative_id": s.representative_id, "rep_name": names.get(s.rep_user_id, ""),
        "manager_name": names.get(s.manager_user_id, ""),
        "overall_pct": None if hidden else s.overall_pct, "signoff_overdue": _signoff_overdue(s),
    } for s in rows]


@router.get("/sessions/{session_id}")
async def get_session(session_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    s = await _session(db, session_id)
    await _can_view(db, current_user, s)
    return await _detail_for(db, current_user, s)


class TrainingCheck(BaseModel):
    training_id: int
    result: str
    note: Optional[str] = Field(None, max_length=500)


class FollowupRequest(BaseModel):
    prev_plan_compliance: Optional[str] = None
    prev_plan_note: Optional[str] = Field(None, max_length=500)
    training_checks: List[TrainingCheck] = []
    goal_result: Optional[str] = None
    goal_note: Optional[str] = Field(None, max_length=500)


async def _apply_followup(db: AsyncSession, s: Coaching_sessions, data: FollowupRequest) -> None:
    """The manager's verdicts during the day: was the last development point applied, and did each
    finished training change anything. Can be answered again until the report is sent."""
    if data.prev_plan_compliance is not None:
        if data.prev_plan_compliance not in COMPLIANCE:
            raise HTTPException(status_code=422, detail="اختر: التزم أو التزم جزئياً أو لم يلتزم")
        s.prev_plan_compliance = data.prev_plan_compliance
        s.prev_plan_note = (data.prev_plan_note or "").strip() or None
    if data.goal_result is not None:
        if data.goal_result not in GOAL_RESULTS:
            raise HTTPException(status_code=422, detail="اختر: تحقق أو تحقق جزئياً أو لم يتحقق")
        s.goal_result = data.goal_result
        s.goal_note = (data.goal_note or "").strip() or None
    to_check = {t.id: t for t in (await _followup_trainings(db, s))[0]}
    for c in data.training_checks:
        t = to_check.get(c.training_id)
        if t is None:
            raise HTTPException(status_code=422, detail="هذا التدريب ليس للمتابعة في هذه الجولة")
        if c.result not in TRAINING_RESULTS:
            raise HTTPException(status_code=422, detail="اختر: تم التعديل أو لم يلتزم")
        t.status, t.check_session_id, t.check_result = "verified", s.id, c.result
        t.check_note, t.checked_at = (c.note or "").strip() or None, _now()


@router.put("/sessions/{session_id}/followup")
async def set_followup(session_id: int, data: FollowupRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    s = await _session(db, session_id)
    if s.manager_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")
    if s.status not in ("active", "ended"):
        raise HTTPException(status_code=409, detail="أُرسل التقرير، لا يمكن تعديل المتابعة")
    await _apply_followup(db, s, data)
    await db.commit()
    return await _session_detail(db, s)


class EndSessionRequest(FollowupRequest):
    route_time_score: int = Field(..., ge=1, le=5)


@router.post("/sessions/{session_id}/end")
async def end_session(session_id: int, data: EndSessionRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    s = await _session(db, session_id)
    if s.manager_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")
    if s.status != "active":
        raise HTTPException(status_code=409, detail="الجولة ليست نشطة")
    await _apply_followup(db, s, data)
    if s.prev_plan_compliance is None and await _prev_plan(db, s, {}) is not None:
        await db.rollback()
        raise HTTPException(status_code=422, detail="حدّد هل التزم المندوب بخطة التطوير السابقة")
    if any(t.check_result is None for t in (await _followup_trainings(db, s))[0]):
        await db.rollback()
        raise HTTPException(status_code=422, detail="حدّد هل طبّق المندوب ما تدرّب عليه")
    if _loads(s.focus_json, []) and s.goal_result is None:
        await db.rollback()
        raise HTTPException(status_code=422, detail="حدّد هل تحقق هدف اليوم")
    visits = (await db.execute(select(Coaching_visits).where(Coaching_visits.session_id == s.id))).scalars().all()
    s.route_time_score = data.route_time_score
    s.overall_pct = summarize(_summary_input(visits), s.route_time_score, await _criteria(db, visits))["overall_pct"]
    s.status, s.ended_at = "ended", _now()
    await db.commit()
    return await _session_detail(db, s)


class TrainingNeed(BaseModel):
    topic: str
    note: Optional[str] = Field(None, max_length=500)


class SendReportRequest(BaseModel):
    strengths: List[str]
    development_area: str
    development_note: str = Field(..., max_length=500)
    training_needs: List[TrainingNeed] = []


@router.post("/sessions/{session_id}/send")
async def send_report(session_id: int, data: SendReportRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    s = await _session(db, session_id)
    if s.manager_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")
    if s.status != "ended":
        raise HTTPException(status_code=409, detail="أنهِ الجولة أولاً" if s.status == "active" else "أُرسل التقرير مسبقاً")
    options = await _load_options(db)
    if len(data.strengths) != 2 or len(set(data.strengths)) != 2 or not set(data.strengths) <= set(_keys(options, "strength")):
        raise HTTPException(status_code=422, detail="اختر نقطتي قوة مختلفتين")
    if data.development_area not in _keys(options, "development"):
        raise HTTPException(status_code=422, detail="اختر نقطة تطوير واحدة من القائمة")
    if not data.development_note.strip():
        raise HTTPException(status_code=422, detail="اكتب توجيهاً قصيراً للمندوب")
    topics = [n.topic for n in data.training_needs]
    if len(set(topics)) != len(topics) or not set(topics) <= set(_keys(options, "training")):
        raise HTTPException(status_code=422, detail="اختر مواضيع التدريب من القائمة، كل موضوع مرة واحدة")
    for n in data.training_needs:
        db.add(Coaching_trainings(
            session_id=s.id, representative_id=s.representative_id, rep_user_id=s.rep_user_id,
            manager_user_id=s.manager_user_id, topic=n.topic, note=(n.note or "").strip() or None,
            status="open", created_at=_now(),
        ))
    visits = (await db.execute(select(Coaching_visits).where(Coaching_visits.session_id == s.id))).scalars().all()
    s.overall_pct = summarize(_summary_input(visits), s.route_time_score, await _criteria(db, visits))["overall_pct"]
    s.strengths_json = dumps(data.strengths)
    s.development_area = data.development_area
    s.development_note = data.development_note.strip()
    s.status, s.sent_at = "sent", _now()
    await db.commit()
    return await _session_detail(db, s)


class SignRequest(BaseModel):
    comment: Optional[str] = Field(None, max_length=500)


@router.post("/sessions/{session_id}/sign")
async def sign_report(session_id: int, data: SignRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    s = await _session(db, session_id)
    if s.rep_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="التوقيع للمندوب نفسه فقط")
    if s.status != "sent":
        raise HTTPException(status_code=409, detail="التقرير موقّع مسبقاً" if s.status == "signed_off" else "التقرير لم يُرسل بعد")
    s.rep_comment = (data.comment or "").strip() or None
    s.status, s.signed_off_at = "signed_off", _now()
    await db.commit()
    return await _detail_for(db, current_user, s)


@router.get("/notifications")
async def coaching_notifications(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    rows = (await db.execute(select(Coaching_sessions).where(
        Coaching_sessions.rep_user_id == current_user.id, Coaching_sessions.status.in_(("active", "sent")),
    ).order_by(Coaching_sessions.id.desc()))).scalars().all()
    out = []
    for s in rows:
        if s.status == "active" and s.session_date == _today():
            out.append({"kind": "session_started", "session_id": s.id, "at": s.started_at,
                        "text": f"بدأ المدير {await _display_name(db, s.manager_user_id)} جولة Double Visit معك اليوم"})
        elif s.status == "sent":
            out.append({"kind": "report_ready", "session_id": s.id, "at": s.sent_at,
                        "text": "تقرير Double Visit وخطة التطوير جاهزة للاطلاع"})
    # the manager's plan for today, until he runs that day (never shown to the rep)
    for p in await _plan_rows(db, current_user.id, _today(), _today()):
        if not p["done"]:
            where = f" — {p['area_name']}" if p["area_name"] else ""
            out.append({"kind": "plan_today", "session_id": None, "plan_id": p["id"],
                        "representative_id": p["representative_id"], "area_id": p["area_id"], "at": None,
                        "text": f"خطتك اليوم: Double Visit مع {p['rep_name']}{where}"})
    # the manager who flagged a training need sees it until he marks the training done
    due = (await db.execute(select(Coaching_trainings).where(
        Coaching_trainings.manager_user_id == current_user.id, Coaching_trainings.status == "open",
    ).order_by(Coaching_trainings.id))).scalars().all()
    if due:
        labels = {o["key"]: o["label"] for o in (await _load_options(db, include_inactive=True))["training"]}
        names: Dict[str, str] = {}
        for t in due:
            if t.rep_user_id not in names:
                names[t.rep_user_id] = await _display_name(db, t.rep_user_id)
            out.append({"kind": "training_due", "session_id": t.session_id, "training_id": t.id, "at": t.created_at,
                        "text": f"{names[t.rep_user_id]} يحتاج تدريب على {labels.get(t.topic, t.topic)}"})
    return out


# ---------------------------------------------------------------- training needs

@router.get("/trainings")
async def list_trainings(
    status: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    role = await require_view_any(db, current_user, ("coaching",))
    q = select(Coaching_trainings)
    if role in REP_ROLES:
        q = q.where(Coaching_trainings.rep_user_id == current_user.id)
    elif role == "manager":
        team = await _team_ids(db, current_user)
        if team is not None:
            q = q.where((Coaching_trainings.manager_user_id == current_user.id) | Coaching_trainings.representative_id.in_(team or [-1]))
    if status:
        q = q.where(Coaching_trainings.status == status)
    rows = (await db.execute(q.order_by(Coaching_trainings.id).limit(500))).scalars().all()
    names: Dict[str, str] = {}
    for uid in {t.rep_user_id for t in rows}:
        names[uid] = await _display_name(db, uid)
    return [_training_out(t, names[t.rep_user_id]) for t in rows]


class TrainingDoneRequest(BaseModel):
    note: Optional[str] = Field(None, max_length=500)


@router.post("/trainings/{training_id}/done")
async def training_done(training_id: int, data: TrainingDoneRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    t = await db.get(Coaching_trainings, training_id)
    if t is None:
        raise HTTPException(status_code=404, detail="التدريب غير موجود")
    await _require_coach(db, current_user, t.representative_id)
    if t.status != "open":
        raise HTTPException(status_code=409, detail="أُغلق هذا التدريب مسبقاً")
    t.status, t.trained_at, t.trained_by = "trained", _now(), current_user.id
    t.trained_note = (data.note or "").strip() or None
    await db.commit()
    return _training_out(t, await _display_name(db, t.rep_user_id))


# ---------------------------------------------------------------- rep areas, week plan (manager only)

async def _rep_area_groups(db: AsyncSession, representative_id: int) -> List[dict]:
    """The areas the rep works, each with the ids it covers (itself and every sub-area)."""
    direct = set((await db.execute(select(Representative_areas.area_id).where(
        Representative_areas.representative_id == representative_id))).scalars().all())
    names = dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_(direct or {-1})))).all())
    out = []
    for aid in sorted(direct, key=lambda a: names.get(a) or ""):
        out.append({"id": aid, "name": names.get(aid) or "", "area_ids": sorted(await expand_area_ids(db, {aid}))})
    return out


@router.get("/rep-areas")
async def rep_areas(representative_id: int = Query(...), db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _require_coach(db, current_user, representative_id)
    return await _rep_area_groups(db, representative_id)


async def _plan_rows(db: AsyncSession, manager_user_id: str, start: str, end: str) -> List[dict]:
    rows = (await db.execute(select(Coaching_plan_items).where(
        Coaching_plan_items.manager_user_id == manager_user_id,
        Coaching_plan_items.plan_date >= start, Coaching_plan_items.plan_date <= end,
    ).order_by(Coaching_plan_items.plan_date, Coaching_plan_items.id))).scalars().all()
    if not rows:
        return []
    reps = dict((await db.execute(select(Representatives.id, Representatives.name).where(
        Representatives.id.in_({r.representative_id for r in rows})))).all())
    area_ids = {r.area_id for r in rows if r.area_id}
    areas = dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_(area_ids or {-1})))).all())
    ran = set((await db.execute(select(Coaching_sessions.session_date, Coaching_sessions.representative_id).where(
        Coaching_sessions.manager_user_id == manager_user_id,
        Coaching_sessions.session_date >= start, Coaching_sessions.session_date <= end,
    ))).all())
    return [{
        "id": r.id, "plan_date": r.plan_date, "representative_id": r.representative_id,
        "rep_name": reps.get(r.representative_id) or "", "area_id": r.area_id,
        "area_name": areas.get(r.area_id) if r.area_id else None, "note": r.note,
        "visit_reason": r.visit_reason, "focus": _loads(r.focus_json, []), "success_measure": r.success_measure,
        "done": (r.plan_date, r.representative_id) in ran,
    } for r in rows]


def _iso_day(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise HTTPException(status_code=422, detail="تاريخ غير صحيح")


@router.get("/plan")
async def get_plan(
    start: str = Query(...),
    end: str = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await _require_coach(db, current_user)
    return await _plan_rows(db, current_user.id, _iso_day(start), _iso_day(end))


class PlanEntryRequest(BaseModel):
    plan_date: str
    representative_id: int
    area_id: Optional[int] = None
    note: Optional[str] = Field(None, max_length=300)
    visit_reason: Optional[str] = None
    focus: List[str] = []
    success_measure: Optional[str] = Field(None, max_length=300)


@router.post("/plan")
async def add_plan_entry(data: PlanEntryRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _require_coach(db, current_user, data.representative_id)
    day = _iso_day(data.plan_date)
    await _check_setup(db, data.visit_reason, data.focus, required=False)
    if not (await db.execute(select(Representatives.id).where(Representatives.id == data.representative_id))).scalars().first():
        raise HTTPException(status_code=404, detail="المندوب غير موجود")
    if data.area_id is not None:
        allowed = {a for g in await _rep_area_groups(db, data.representative_id) for a in g["area_ids"]}
        if data.area_id not in allowed:
            raise HTTPException(status_code=422, detail="المنطقة ليست من مناطق هذا المندوب")
    dup = (await db.execute(select(Coaching_plan_items.id).where(
        Coaching_plan_items.manager_user_id == current_user.id, Coaching_plan_items.plan_date == day,
        Coaching_plan_items.representative_id == data.representative_id,
    ))).scalars().first()
    if dup:
        raise HTTPException(status_code=409, detail="هذا المندوب موجود في خطة هذا اليوم")
    item = Coaching_plan_items(manager_user_id=current_user.id, plan_date=day, representative_id=data.representative_id,
                               area_id=data.area_id, note=(data.note or "").strip() or None, created_at=_now(),
                               visit_reason=data.visit_reason, focus_json=dumps(data.focus) if data.focus else None,
                               success_measure=(data.success_measure or "").strip() or None)
    db.add(item)
    await db.commit()
    return next(p for p in await _plan_rows(db, current_user.id, day, day) if p["id"] == item.id)


@router.delete("/plan/{plan_id}")
async def delete_plan_entry(plan_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    item = await db.get(Coaching_plan_items, plan_id)
    if item is None:
        raise HTTPException(status_code=404, detail="غير موجود في الخطة")
    if item.manager_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="هذه الخطة ليست لك")
    await db.delete(item)
    await db.commit()
    return {"ok": True}
