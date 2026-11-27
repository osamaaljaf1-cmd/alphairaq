"""Rep evaluation page (permission page "rep_evaluation"): each rep against the peers, the effect of
the last signed double visit with its 30/60-day warnings, and the supervisors' coaching scorecard.
Reps never see it. A manager sees his own team and his own supervisor row; other roles with the
page see everyone. See services/coaching_insights.py for the measures."""
import logging
from datetime import date, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.coaching import Coaching_sessions, Coaching_settings
from models.representatives import Representatives
from models.user_assignments import User_assignments
from routers.coaching import _display_name, _load_options, _session, _team_ids
from schemas.auth import UserResponse
from services.access import require_admin, require_view_any
from services.coaching_brief import month_bounds
from services.coaching_insights import (
    DONE_STATUSES, FIRST_WARNING_DAYS, REPORTED_STATUSES, SETTINGS_DEFAULTS, SETTINGS_RANGES,
    balanced_score, coaching_quality, early_indicators, expected_pct, get_settings, latest_reported, mean,
    below_peers, month_achievement, peer_median, plan_adherence, session_effect, today_baghdad,
)
from services.permission_check import resolve_user_role

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/coaching", tags=["coaching-insights"])

PAGE = "rep_evaluation"
LEVEL_ORDER = {"final": 0, "first": 1, "excused": 2, "measuring": 3, "none": 4}


async def _viewer(db: AsyncSession, user: UserResponse) -> tuple[Optional[str], Optional[List[int]]]:
    """(role, team): team is None for everyone, else the manager's reps."""
    role = await require_view_any(db, user, (PAGE,))
    if role == "rep":
        raise HTTPException(status_code=403, detail="تقييم المندوبين للإدارة فقط")
    return role, (await _team_ids(db, user) if role == "manager" else None)


def _month(value: Optional[str]) -> tuple[int, int]:
    if not value:
        t = today_baghdad()
        return t.year, t.month
    try:
        y, m = (int(x) for x in value.split("-"))
        date(y, m, 1)
        return y, m
    except ValueError:
        raise HTTPException(status_code=422, detail="الشهر بصيغة YYYY-MM")


def _prev_month(y: int, m: int) -> tuple[int, int]:
    return (y - 1, 12) if m == 1 else (y, m - 1)


async def _ratios(db: AsyncSession, y: int, m: int, today: date) -> tuple[dict, Dict[int, Optional[float]], float]:
    ach = await month_achievement(db, y, m)
    exp = expected_pct(y, m, today)
    ratios = {r: (round(v["target_pct"] / exp * 100, 1) if v["target_pct"] is not None and exp else None)
              for r, v in ach["reps"].items()}
    return ach, ratios, exp


async def _managers_of(db: AsyncSession) -> Dict[int, str]:
    rows = (await db.execute(
        select(User_assignments.assigned_rep_id, Representatives.name)
        .join(Representatives, Representatives.id == User_assignments.manager_rep_id)
        .where(User_assignments.assignment_type == "manager")
    )).all()
    return {rid: name for rid, name in rows}


async def _external_labels(db: AsyncSession) -> dict:
    return {o["key"]: o["label"] for o in (await _load_options(db, include_inactive=True))["external"]}


async def _warnings_for(db: AsyncSession, rep_ids: List[int], today: date) -> Dict[int, dict]:
    _, ratios, _ = await _ratios(db, today.year, today.month, today)
    labels = await _external_labels(db)
    out = {}
    for rid, s in (await latest_reported(db, rep_ids)).items():
        mine, peers = ratios.get(rid), peer_median(ratios, rid)
        gap = below_peers(mine, peers)
        out[rid] = await session_effect(db, s, today, gap, labels)
    return out


@router.get("/insights/reps")
async def insights_reps(month: Optional[str] = Query(None), db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    _, team = await _viewer(db, current_user)
    y, m = _month(month)
    today = today_baghdad()
    q = select(Representatives).where(Representatives.role == "rep")
    if team is not None:
        q = q.where(Representatives.id.in_(team or [-1]))
    reps = (await db.execute(q.order_by(Representatives.name))).scalars().all()
    ids = [r.id for r in reps]
    ach, ratios, exp = await _ratios(db, y, m, today)
    managers = await _managers_of(db)

    start, end = month_bounds(y, m)
    py, pm = _prev_month(y, m)
    pstart, pend = month_bounds(py, pm)
    tp = {r: set(t) for r, t in ach["qty_targets"].items()}
    early_now = await early_indicators(db, ids, start, end, tp)
    early_prev = await early_indicators(db, ids, pstart, pend, tp)

    first_day, last_day = f"{y}-{m:02d}-01", f"{y}-{m:02d}-31"
    sessions = (await db.execute(select(Coaching_sessions).where(
        Coaching_sessions.representative_id.in_(ids or [-1]), Coaching_sessions.status.in_(DONE_STATUSES),
        Coaching_sessions.session_date >= first_day, Coaching_sessions.session_date <= last_day,
    ))).scalars().all()
    warnings = await _warnings_for(db, ids, today)

    out = []
    for r in reps:
        mine = [s for s in sessions if s.representative_id == r.id]
        a = ach["reps"].get(r.id, {})
        out.append({
            "representative_id": r.id, "rep_name": r.name, "manager_name": managers.get(r.id),
            "sessions": len(mine), "avg_score": mean(s.overall_pct for s in mine),
            "target_pct": a.get("target_pct"), "net_sales": a.get("net_sales"), "expected_pct": exp,
            "target_ratio": ratios.get(r.id), "peers_ratio": peer_median(ratios, r.id),
            "below_peers": below_peers(ratios.get(r.id), peer_median(ratios, r.id)),
            "early": {k: {"now": early_now[r.id][k], "prev": early_prev[r.id][k]} for k in early_now[r.id]},
            "warning": warnings.get(r.id),
        })
    out.sort(key=lambda x: (LEVEL_ORDER.get((x["warning"] or {}).get("level"), 9), x["rep_name"] or ""))
    return out


@router.get("/insights/warnings")
async def insights_warnings(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Open first/final warnings for the dashboard (the manager's team, or everyone)."""
    _, team = await _viewer(db, current_user)
    q = select(Representatives.id, Representatives.name).where(Representatives.role == "rep")
    if team is not None:
        q = q.where(Representatives.id.in_(team or [-1]))
    names = dict((await db.execute(q)).all())
    managers = await _managers_of(db)
    out = []
    for rid, w in (await _warnings_for(db, list(names), today_baghdad())).items():
        if w["level"] in ("first", "final"):
            out.append({"representative_id": rid, "rep_name": names[rid], "manager_name": managers.get(rid), **w})
    out.sort(key=lambda x: (LEVEL_ORDER[x["level"]], -(x["days"] or 0)))
    return out


@router.get("/insights/managers")
async def insights_managers(month: Optional[str] = Query(None), db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    role, _ = await _viewer(db, current_user)
    y, m = _month(month)
    today = today_baghdad()
    settings = await get_settings(db)
    first_day, last_day = f"{y}-{m:02d}-01", f"{y}-{m:02d}-31"

    teams: Dict[str, List[int]] = {}
    names: Dict[str, str] = {}
    for mgr in (await db.execute(select(Representatives).where(Representatives.role == "manager", Representatives.user_id.isnot(None)))).scalars().all():
        teams[mgr.user_id] = list((await db.execute(select(User_assignments.assigned_rep_id).where(
            User_assignments.manager_rep_id == mgr.id, User_assignments.assignment_type == "manager"))).scalars().all())
        names[mgr.user_id] = mgr.name
    month_sessions = (await db.execute(select(Coaching_sessions).where(
        Coaching_sessions.status.in_(DONE_STATUSES),
        Coaching_sessions.session_date >= first_day, Coaching_sessions.session_date <= last_day,
    ))).scalars().all()
    for s in month_sessions:  # anyone else who coached this month (an admin, say): his team = reps he coached
        if s.manager_user_id not in teams:
            teams[s.manager_user_id] = []
        if s.manager_user_id not in names and s.representative_id not in teams[s.manager_user_id]:
            teams[s.manager_user_id].append(s.representative_id)
    if role == "manager":
        teams = {k: v for k, v in teams.items() if k == current_user.id}

    _, ratios, _ = await _ratios(db, y, m, today)
    _, now_ratios, _ = await _ratios(db, today.year, today.month, today)
    labels = await _external_labels(db)
    rep_names = dict((await db.execute(select(Representatives.id, Representatives.name))).all())

    out = []
    for uid, team in teams.items():
        mine = [s for s in month_sessions if s.manager_user_id == uid]
        done_days = len({(s.session_date, s.representative_id) for s in mine})
        required = round(len(team) * settings["days_per_rep"], 1)
        compliance = round(done_days / required * 100, 1) if required else None
        avg_score = mean(s.overall_pct for s in mine)
        team_ratio = mean(ratios.get(r) for r in team)
        inflation_reps = []
        for r in team:
            rep_avg = mean(s.overall_pct for s in mine if s.representative_id == r)
            if rep_avg is not None and rep_avg >= settings["inflation_score"] and ratios.get(r) is not None and ratios[r] < settings["inflation_target"]:
                inflation_reps.append({"representative_id": r, "rep_name": rep_names.get(r), "avg_score": rep_avg, "target_ratio": ratios[r]})
        inflation = (avg_score is not None and team_ratio is not None
                     and avg_score >= settings["inflation_score"] and team_ratio < settings["inflation_target"])

        # results: this manager's signed days old enough to measure (last 6 months)
        measured = (await db.execute(select(Coaching_sessions).where(
            Coaching_sessions.manager_user_id == uid, Coaching_sessions.status.in_(REPORTED_STATUSES),
            Coaching_sessions.session_date >= (today - timedelta(days=180)).isoformat(),
            Coaching_sessions.session_date <= (today - timedelta(days=FIRST_WARNING_DAYS)).isoformat(),
        ))).scalars().all()
        effects = []
        for s in measured:
            mine_r, peers = now_ratios.get(s.representative_id), peer_median(now_ratios, s.representative_id)
            effects.append(await session_effect(db, s, today, below_peers(mine_r, peers), labels))
        results = mean(100 if (e["net"] or 0) > 0 or e["level"] == "excused" else 0 for e in effects) if effects else None
        roi = mean(e["net"] for e in effects if e["level"] != "excused")

        quality = await coaching_quality(db, mine)
        behavior = mean([quality["skill_improved_rate"], quality["training_improved_rate"], quality["prev_plan_rate"]])
        out.append({
            "manager_user_id": uid, "manager_name": names.get(uid) or await _display_name(db, uid),
            "team_size": len(team), "required_days": required, "done_days": done_days, "compliance_pct": compliance,
            "plan": await plan_adherence(db, uid, first_day, last_day, today),
            "avg_score": avg_score, "team_ratio": team_ratio,
            "inflation": inflation, "inflation_reps": inflation_reps,
            "roi_net": roi, "measured_days": len(effects), **quality,
            "score": balanced_score(settings, min(compliance, 100.0) if compliance is not None else None,
                                    quality["goal_rate"], behavior, results),
        })
    out.sort(key=lambda x: (x["score"]["overall"] is None, -(x["score"]["overall"] or 0)))
    return out


@router.get("/insights/settings")
async def insights_settings(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _viewer(db, current_user)
    return await get_settings(db)


@router.put("/insights/settings")
async def set_insights_settings(data: Dict[str, float], db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await require_admin(db, current_user, strict=True)
    for key, value in data.items():
        if key not in SETTINGS_DEFAULTS:
            raise HTTPException(status_code=422, detail=f"إعداد غير معروف: {key}")
        lo, hi = SETTINGS_RANGES.get(key, (0, 100))
        if not lo <= value <= hi:
            raise HTTPException(status_code=422, detail=f"القيمة خارج المدى {lo}-{hi}")
        row = await db.get(Coaching_settings, key)
        if row is None:
            db.add(Coaching_settings(key=key, value=value))
        else:
            row.value = value
    await db.commit()
    return await get_settings(db)


class ExternalFactorRequest(BaseModel):
    factor: Optional[str] = None  # None clears it
    note: Optional[str] = Field(None, max_length=500)


@router.put("/sessions/{session_id}/external")
async def set_external_factor(session_id: int, data: ExternalFactorRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The manager records what outside the rep's hands hit the weeks after a double visit. It lifts
    a warning only when the data backs it."""
    s = await _session(db, session_id)
    if s.manager_user_id != current_user.id and await resolve_user_role(db, current_user) != "admin":
        raise HTTPException(status_code=403, detail="هذه الجولة ليست لك")
    if s.status not in REPORTED_STATUSES:
        raise HTTPException(status_code=409, detail="يُسجَّل العامل الخارجي بعد إرسال التقرير")
    if data.factor is not None and data.factor not in await _external_labels(db):
        raise HTTPException(status_code=422, detail="اختر العامل من القائمة")
    s.external_factor = data.factor
    s.external_note = ((data.note or "").strip() or None) if data.factor else None
    await db.commit()
    return {"session_id": s.id, "external_factor": s.external_factor, "external_note": s.external_note}
