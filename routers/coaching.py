"""Double visit (field coaching) — see models/coaching.py for the life of a session.

Manager side: team, brief, start a session with a day plan, join a visit by scanning the rep's QR,
rate it, end the day, send the report. Rep side: the active session (with the secret that signs the
QR), check-in, report sign-off, notifications. Admin: rename the option lists."""
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.app_users import App_users
from models.coaching import DEFAULT_OPTIONS, Coaching_options, Coaching_sessions, Coaching_visits
from models.representatives import Representatives
from schemas.auth import UserResponse
from services.access import require_admin, require_view_any
from services.area_scope import get_customer_scope
from services.coaching_brief import BAGHDAD, build_brief, dumps, rep_pharmacies
from services.permission_check import resolve_user_role

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/coaching", tags=["coaching"])

OPTION_KINDS = ("criterion", "strength", "development", "goal")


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
    if role == "rep":
        raise HTTPException(status_code=403, detail="الزيارة المزدوجة يبدؤها المدير")
    if representative_id is not None:
        team = await _team_ids(db, user)
        if team is not None and representative_id not in team:
            raise HTTPException(status_code=403, detail="هذا المندوب ليس من فريقك")
    return role


async def _load_options(db: AsyncSession, include_inactive: bool = False) -> Dict[str, List[dict]]:
    rows = (await db.execute(select(Coaching_options))).scalars().all()
    if not rows:
        for i, (kind, key, label) in enumerate(DEFAULT_OPTIONS):
            db.add(Coaching_options(kind=kind, key=key, label=label, sort=i, active=True))
        await db.commit()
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
    }


# ---------------------------------------------------------------- team, brief, options

@router.get("/team")
async def get_team(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _require_coach(db, current_user)
    team = await _team_ids(db, current_user)
    q = select(Representatives).where(Representatives.role == "rep")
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
    s = Coaching_sessions(
        manager_user_id=current_user.id, manager_rep_id=me.id if me else None,
        representative_id=rep.id, rep_user_id=rep.user_id, session_date=_today(), status="active",
        started_at=_now(), brief_json=dumps(brief), plan_json=dumps(plan), session_secret=secrets.token_hex(16),
    )
    db.add(s)
    await db.commit()
    await db.refresh(s)
    logger.info("Coaching session %s started by %s for rep %s", s.id, current_user.id, rep.id)
    return await _session_out(db, s)
