"""Rep scorecard API (permission page "rep_evaluation", never reps): settings with per-rep
overrides and their log, area difficulty. A manager works on his own team; other roles with the page
see everyone. Spec: docs/superpowers/specs/2026-12-02-rep-scorecard-design.md."""
import json
import logging
from datetime import timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.areas import Areas
from models.rep_scorecard import AreaDifficulty, RepPipCheckpoints, RepPips, RepScorecardOverrides, RepScorecardSettingLog, RepScorecardSettings
from models.representatives import Representatives
from routers.coaching import _display_name
from routers.coaching_insights import _managers_of, _month, _viewer
from services.coaching_insights import today_baghdad
from schemas.auth import UserResponse
from services import rep_pip, rep_scorecard as svc
from services.access import require_admin
from services.area_scope import _areas_for_reps
from services.permission_check import has_permission
from services.scorecard_math import DEFAULTS, LEVELS, OVERRIDABLE, closeable, coerce, effective, pip_result, validate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/rep-scorecard", tags=["rep-scorecard"])
PAGE = "rep_evaluation"


async def _editor(db: AsyncSession, user: UserResponse) -> tuple[Optional[str], Optional[List[int]]]:
    """(role, team) of a caller who may change a rep's settings or an area's difficulty."""
    role, team = await _viewer(db, user)
    if role not in (None, "admin") and not await has_permission(db, role, PAGE, "edit"):
        raise HTTPException(status_code=403, detail="ما عندك صلاحية تعديل إعدادات التقييم")
    return role, team


def _in_team(team: Optional[List[int]], rep_id: int) -> None:
    if team is not None and rep_id not in team:
        raise HTTPException(status_code=403, detail="هذا المندوب ليس من فريقك")


def _plain(s: dict) -> dict:
    return {k: (svc.show(v) if k in ("reach_tiers",) else v) for k, v in s.items()}


async def _rep_or_404(db: AsyncSession, rep_id: int) -> Representatives:
    rep = (await db.execute(select(Representatives).where(Representatives.id == rep_id))).scalars().first()
    if rep is None:
        raise HTTPException(status_code=404, detail="المندوب غير موجود")
    return rep


@router.get("/settings")
async def get_settings(rep_id: Optional[int] = None, db: AsyncSession = Depends(get_db),
                       current_user: UserResponse = Depends(get_current_user)):
    _, team = await _viewer(db, current_user)
    company = await svc.company_settings(db)
    overrides: Dict[str, Any] = {}
    if rep_id is not None:
        _in_team(team, rep_id)
        overrides = (await svc.rep_overrides(db, [rep_id])).get(rep_id, {})
    return {"company": _plain(company), "overrides": overrides, "effective": _plain(effective(company, overrides)),
            "overridable": sorted(OVERRIDABLE)}


class SettingsIn(BaseModel):
    rep_id: Optional[int] = None
    values: Dict[str, Any]


async def _apply(db: AsyncSession, current_user: UserResponse, rep_id: Optional[int], values: Dict[str, Any]) -> dict:
    """Write company settings (rep_id None) or one rep's overrides; a null value removes the
    company value (back to the default) or the override (back to the company's)."""
    unknown = [k for k in values if k not in DEFAULTS]
    if unknown:
        raise HTTPException(status_code=422, detail="إعداد غير معروف: " + "، ".join(unknown))
    try:
        parsed = {k: (None if v is None or v == "" else coerce(k, v)) for k, v in values.items()}
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="قيمة غير صحيحة")
    company = await svc.company_settings(db)
    user_name = await _display_name(db, str(current_user.id))
    if rep_id is None:
        await require_admin(db, current_user)
        new_company = dict(company)
        for k, v in parsed.items():
            new_company[k] = DEFAULTS[k] if v is None else v
        errors = validate(new_company)
        if errors:
            raise HTTPException(status_code=422, detail=" — ".join(errors))
        rows = {r.key: r for r in (await db.execute(select(RepScorecardSettings))).scalars().all()}
        for k, v in parsed.items():
            if svc.show(company[k]) == svc.show(new_company[k]):
                continue
            svc.log_change(db, None, k, company[k], new_company[k], str(current_user.id), user_name)
            if v is None:
                if k in rows:
                    await db.delete(rows[k])
            elif k in rows:
                rows[k].value = svc.show(v)
            else:
                db.add(RepScorecardSettings(key=k, value=svc.show(v)))
        await db.commit()
        return {"ok": True}

    _, team = await _editor(db, current_user)
    await _rep_or_404(db, rep_id)
    _in_team(team, rep_id)
    company_only = [k for k in parsed if k not in OVERRIDABLE]
    if company_only:
        raise HTTPException(status_code=422, detail="هذي الإعدادات عامة لكل المندوبين وما تتغير لمندوب واحد: " + "، ".join(company_only))
    current = (await svc.rep_overrides(db, [rep_id])).get(rep_id, {})
    new = dict(current)
    for k, v in parsed.items():
        if v is None:
            new.pop(k, None)
        else:
            new[k] = v
    errors = validate(effective(company, new))
    if errors:
        raise HTTPException(status_code=422, detail=" — ".join(errors))
    rows = {r.key: r for r in (await db.execute(select(RepScorecardOverrides).where(
        RepScorecardOverrides.representative_id == rep_id))).scalars().all()}
    for k in parsed:
        old_v = current.get(k, company[k])
        new_v = new.get(k, company[k])
        if k in current and k not in new:
            await db.delete(rows[k])
        elif k in new:
            if k in rows:
                rows[k].value, rows[k].set_by, rows[k].set_at = svc.show(new[k]), str(current_user.id), svc.now_utc()
            else:
                db.add(RepScorecardOverrides(representative_id=rep_id, key=k, value=svc.show(new[k]),
                                             set_by=str(current_user.id), set_at=svc.now_utc()))
        if svc.show(old_v) != svc.show(new_v) or (k in current) != (k in new):
            svc.log_change(db, rep_id, k, old_v, new_v, str(current_user.id), user_name)
    await db.commit()
    return {"ok": True}


@router.put("/settings")
async def put_settings(data: SettingsIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    return await _apply(db, current_user, data.rep_id, data.values)


@router.delete("/settings/override")
async def delete_override(rep_id: int, key: str, db: AsyncSession = Depends(get_db),
                          current_user: UserResponse = Depends(get_current_user)):
    return await _apply(db, current_user, rep_id, {key: None})


@router.get("/settings/log")
async def settings_log(rep_id: Optional[int] = None, db: AsyncSession = Depends(get_db),
                       current_user: UserResponse = Depends(get_current_user)):
    _, team = await _viewer(db, current_user)
    await svc.ensure_tables(db)
    q = select(RepScorecardSettingLog)
    if rep_id is None:
        q = q.where(RepScorecardSettingLog.representative_id.is_(None))
    else:
        _in_team(team, rep_id)
        q = q.where(RepScorecardSettingLog.representative_id == rep_id)
    rows = (await db.execute(q.order_by(RepScorecardSettingLog.id.desc()).limit(100))).scalars().all()
    return [{"rep_id": r.representative_id, "key": r.key, "old": r.old, "new": r.new, "user_name": r.user_name,
             "at": r.at.isoformat() if r.at else None} for r in rows]


STATUS_ORDER = {"red": 0, "yellow": 1, "green": 2, "insufficient": 3, "excluded": 4}


async def _with_names(db: AsyncSession, cards: List[dict]) -> List[dict]:
    """Closed cards whose stored JSON lacks rep_name get it from representatives (one query)."""
    missing = {c["representative_id"] for c in cards if not c.get("rep_name")}
    if missing:
        names = dict((await db.execute(select(Representatives.id, Representatives.name)
                                       .where(Representatives.id.in_(list(missing))))).all())
        for c in cards:
            if not c.get("rep_name"):
                c["rep_name"] = names.get(c["representative_id"])
    return cards


def _sorted(cards: List[dict]) -> List[dict]:
    return sorted(cards, key=lambda c: (STATUS_ORDER.get(c["status"], 5) >= 3, c["total"] if c["total"] is not None else 999, c.get("rep_name") or ""))


@router.get("/month")
async def month_cards(month: Optional[str] = None, db: AsyncSession = Depends(get_db),
                      current_user: UserResponse = Depends(get_current_user)):
    """Every rep's card for the month: the frozen rows of a closed month, else computed live."""
    _, team = await _viewer(db, current_user)
    y, m = _month(month)
    key = svc.month_key(y, m)
    rows = await svc.closed_rows(db, key, team)
    if rows:
        return {"month": key, "closed": True, "reps": _sorted(await _with_names(db, [svc.row_card(r) for r in rows]))}
    cards = await svc.compute_month(db, y, m, team, today_baghdad())
    return {"month": key, "closed": False, "reps": _sorted(list(cards.values()))}


@router.post("/close")
async def close_month(month: str, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Freeze a past month now (normally the job does it on day 3 of the next month)."""
    await require_admin(db, current_user, strict=True)
    y, m = _month(month)
    today = today_baghdad()
    if not closeable(y, m, today, await svc.company_settings(db)):
        raise HTTPException(status_code=422, detail="الشهر لسه ما انقفل")
    return {"month": svc.month_key(y, m), "written": await svc.close_month(db, y, m, today)}


@router.get("/reps/{rep_id}")
async def rep_detail(rep_id: int, months: int = Query(6, ge=1, le=24), db: AsyncSession = Depends(get_db),
                     current_user: UserResponse = Depends(get_current_user)):
    """The rep's live card for this month and his frozen months, newest first."""
    _, team = await _viewer(db, current_user)
    _in_team(team, rep_id)
    await _rep_or_404(db, rep_id)
    today = today_baghdad()
    current = (await svc.compute_month(db, today.year, today.month, [rep_id], today)).get(rep_id)
    history = await _with_names(db, [svc.row_card(r) for r in (await svc.closed_rows(db, None, [rep_id]))[:months]])
    return {"current": current, "history": history}


@router.get("/advisor")
async def advisor(month: Optional[str] = None, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The manager advisor (skill vs will): each sales rep's cases with the numbers behind them."""
    _, team = await _viewer(db, current_user)
    y, m = _month(month)
    return await svc.advisor(db, y, m, team, today_baghdad())


@router.get("/warnings")
async def warnings(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The one warning list (dashboard + page): red and yellow reps of the latest closed month,
    and the reps red so far this month (marked live). Replaces the coaching-effect warnings."""
    _, team = await _viewer(db, current_user)
    managers = await _managers_of(db)
    out = []
    rows = await svc.closed_rows(db, None, team)
    if rows:
        latest = rows[0].month
        for r in rows:
            if r.month == latest and r.status in ("red", "yellow"):
                name = svc.parse_card_json(r.card_json).get("rep_name")
                out.append({"representative_id": r.representative_id, "rep_name": name, "manager_name": managers.get(r.representative_id),
                            "status": r.status, "total": r.total, "month": r.month, "live": False})
        await _with_names(db, out)
    today = today_baghdad()
    live_cards = (await svc.compute_month(db, today.year, today.month, team, today)).values() if today.day > svc.LIVE_WARNING_AFTER_DAY else []
    for c in live_cards:
        if c["status"] == "red":
            out.append({"representative_id": c["representative_id"], "rep_name": c["rep_name"],
                        "manager_name": managers.get(c["representative_id"]), "status": "red", "total": c["total"],
                        "month": c["month"], "live": True})
    out.sort(key=lambda w: (STATUS_ORDER.get(w["status"], 5), w["live"], w["total"] if w["total"] is not None else 999))
    return out


async def _scope_areas(db: AsyncSession, team: Optional[List[int]]) -> Optional[set]:
    return None if team is None else await _areas_for_reps(db, team)


@router.get("/area-difficulty")
async def get_area_difficulty(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    _, team = await _viewer(db, current_user)
    allowed = await _scope_areas(db, team)
    q = select(Areas.id, Areas.name)
    if allowed is not None:
        q = q.where(Areas.id.in_(allowed or {-1}))
    levels = await svc.area_levels(db)
    return [{"id": aid, "name": name, "level": levels.get(aid, "mature")} for aid, name in (await db.execute(q.order_by(Areas.name))).all()]


class AreaLevelIn(BaseModel):
    area_id: int
    level: str


@router.put("/area-difficulty")
async def put_area_difficulty(data: AreaLevelIn, db: AsyncSession = Depends(get_db),
                              current_user: UserResponse = Depends(get_current_user)):
    if data.level not in LEVELS:
        raise HTTPException(status_code=422, detail="المستوى لازم يكون: مستقرة أو نامية أو صعبة")
    _, team = await _editor(db, current_user)
    allowed = await _scope_areas(db, team)
    if allowed is not None and data.area_id not in allowed:
        raise HTTPException(status_code=403, detail="هذي المنطقة مو ضمن فريقك")
    await svc.ensure_tables(db)
    row = (await db.execute(select(AreaDifficulty).where(AreaDifficulty.area_id == data.area_id))).scalars().first()
    if row is None:
        db.add(AreaDifficulty(area_id=data.area_id, level=data.level, set_by=str(current_user.id), set_at=svc.now_utc()))
    else:
        row.level, row.set_by, row.set_at = data.level, str(current_user.id), svc.now_utc()
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- PIP (phase 3)

async def _pip_or_404(db: AsyncSession, pip_id: int, team: Optional[List[int]]) -> RepPips:
    await rep_pip.ensure_tables(db)
    pip = (await db.execute(select(RepPips).where(RepPips.id == pip_id))).scalars().first()
    if pip is None or (team is not None and pip.representative_id not in team):
        raise HTTPException(status_code=404, detail="الخطة غير موجودة")
    return pip


@router.get("/pips")
async def list_pips(status: Optional[str] = None, db: AsyncSession = Depends(get_db),
                    current_user: UserResponse = Depends(get_current_user)):
    _, team = await _viewer(db, current_user)
    await rep_pip.ensure_tables(db)
    q = select(RepPips)
    if team is not None:
        q = q.where(RepPips.representative_id.in_(team or [-1]))
    if status:
        q = q.where(RepPips.status == status)
    rows = (await db.execute(q.order_by(RepPips.id.desc()))).scalars().all()
    return [await rep_pip.pip_out(db, p) for p in rows]


@router.get("/pips/{pip_id}")
async def get_pip(pip_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    _, team = await _viewer(db, current_user)
    return await rep_pip.pip_out(db, await _pip_or_404(db, pip_id, team))


@router.get("/pips/{pip_id}/report")
async def pip_report(pip_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Admin, or the rep's own manager only (other roles that may view the page do not get it)."""
    role, team = await _viewer(db, current_user)
    if role not in (None, "admin", "manager"):
        raise HTTPException(status_code=403, detail="تقرير الإيقاف للمسؤول ومدير المندوب فقط")
    pip = await _pip_or_404(db, pip_id, team)
    if pip.status != "failed":
        raise HTTPException(status_code=409, detail="التقرير لخطة لم تنجح فقط")
    return await rep_pip.termination_report(db, pip)


class PipGoalsIn(BaseModel):
    """Only the written notes are editable. The numeric goals are company-wide (pip_low_total,
    pip_target_pct, copied at draft time): no manager can soften or harden them for one rep."""
    model_config = ConfigDict(extra="forbid")
    notes: Optional[List[str]] = None
    min_total: Any = None  # declared only to refuse it with a clear message
    min_target: Any = None


@router.put("/pips/{pip_id}")
async def put_pip(pip_id: int, data: PipGoalsIn, db: AsyncSession = Depends(get_db),
                  current_user: UserResponse = Depends(get_current_user)):
    _, team = await _editor(db, current_user)
    pip = await _pip_or_404(db, pip_id, team)
    if {"min_total", "min_target"} & data.model_fields_set:
        raise HTTPException(status_code=422, detail="الأهداف الرقمية عامة للشركة (من الإعدادات) وما تتغير لمندوب واحد")
    if pip.status != "draft":
        raise HTTPException(status_code=409, detail="الخطة مو مسودة")
    goals = rep_pip.full_goals(pip.goals_json, await svc.company_settings(db))
    if data.notes is not None:
        notes = [n.strip() for n in data.notes if n and n.strip()]
        if len(notes) > 3 or any(len(n) > 300 for n in notes):
            raise HTTPException(status_code=422, detail="أقصى شي 3 ملاحظات وكل ملاحظة 300 حرف")
        goals["notes"] = notes
    pip.goals_json = json.dumps(goals, ensure_ascii=False)
    await db.commit()
    return await rep_pip.pip_out(db, pip)


@router.post("/pips/{pip_id}/activate")
async def activate_pip(pip_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    _, team = await _editor(db, current_user)
    pip = await _pip_or_404(db, pip_id, team)
    if pip.status != "draft":
        raise HTTPException(status_code=409, detail="الخطة مو مسودة")
    days = int((await svc.company_settings(db))["pip_days"])
    start = today_baghdad()
    pip.status, pip.started_on = "active", start.isoformat()
    pip.ends_on = (start + timedelta(days=days)).isoformat()
    pip.manager_signed_at, pip.manager_signed_by = svc.now_utc(), str(current_user.id)
    for week, due in rep_pip.week_dates(start, days):
        db.add(RepPipCheckpoints(pip_id=pip.id, week=week, due_on=due.isoformat()))
    await rep_pip.notify(db, [await rep_pip.rep_user_id(db, pip.representative_id)], "pip", pip.id,
                         f"بدأت خطة تحسين أداء لك وتنتهي بتاريخ {pip.ends_on}")
    await db.commit()
    return await rep_pip.pip_out(db, pip)


class PipNoteIn(BaseModel):
    note: str = ""


@router.put("/pips/{pip_id}/checkpoints/{week}")
async def put_checkpoint(pip_id: int, week: int, data: PipNoteIn, db: AsyncSession = Depends(get_db),
                         current_user: UserResponse = Depends(get_current_user)):
    _, team = await _editor(db, current_user)
    pip = await _pip_or_404(db, pip_id, team)
    if pip.status != "active":
        raise HTTPException(status_code=409, detail="الخطة مو فعّالة")
    cp = (await db.execute(select(RepPipCheckpoints).where(
        RepPipCheckpoints.pip_id == pip.id, RepPipCheckpoints.week == week))).scalars().first()
    if cp is None:
        raise HTTPException(status_code=404, detail="هذا الأسبوع مو موجود بالخطة")
    if cp.rep_ack_at is not None:  # what the rep acknowledged is evidence: it no longer changes
        raise HTTPException(status_code=409, detail="المندوب اطّلع على الملاحظة")
    note = data.note.strip()
    if not note:
        raise HTTPException(status_code=422, detail="اكتب الملاحظة")
    if len(note) > 1000:
        raise HTTPException(status_code=422, detail="الملاحظة طويلة")
    if cp.numbers_json is None:  # the numbers are frozen at the first save; later edits keep them
        numbers = await rep_pip.live_numbers(db, pip.representative_id, today_baghdad())
        cp.numbers_json = json.dumps(numbers, ensure_ascii=False, default=str)
        cp.checked_at = svc.now_utc()
    cp.note, cp.checked_by = note, str(current_user.id)
    await rep_pip.notify(db, [await rep_pip.rep_user_id(db, pip.representative_id)], "pip", pip.id,
                         f"مراجعة الأسبوع {week} من خطة تحسين الأداء")
    await db.commit()
    return await rep_pip.pip_out(db, pip)


@router.post("/pips/{pip_id}/cancel")
async def cancel_pip(pip_id: int, data: PipNoteIn, db: AsyncSession = Depends(get_db),
                     current_user: UserResponse = Depends(get_current_user)):
    _, team = await _editor(db, current_user)
    pip = await _pip_or_404(db, pip_id, team)
    if pip.status not in rep_pip.OPEN:
        raise HTTPException(status_code=409, detail="الخطة انتهت")
    pip.status, pip.result_note, pip.closed_at = "cancelled", data.note.strip() or None, svc.now_utc()
    pip.closed_by = str(current_user.id)
    await db.commit()
    return await rep_pip.pip_out(db, pip)


class PipCloseIn(BaseModel):
    result: str
    note: str = ""


@router.post("/pips/{pip_id}/close")
async def close_pip(pip_id: int, data: PipCloseIn, db: AsyncSession = Depends(get_db),
                    current_user: UserResponse = Depends(get_current_user)):
    _, team = await _editor(db, current_user)
    pip = await _pip_or_404(db, pip_id, team)
    if data.result not in ("passed", "failed"):
        raise HTTPException(status_code=422, detail="النتيجة لازم تكون نجح أو لم ينجح")
    if pip.status != "active":
        raise HTTPException(status_code=409, detail="الخطة مو فعّالة")
    today = today_baghdad()
    if not pip.ends_on or today.isoformat() < pip.ends_on:
        raise HTTPException(status_code=422, detail="الخطة بعدها ما خلصت")
    note = data.note.strip()
    if data.result == "failed" and not note:
        raise HTTPException(status_code=422, detail="اكتب سبب القرار")
    if len(note) > 1000:
        raise HTTPException(status_code=422, detail="الملاحظة طويلة")
    # the decision is evidence: the live numbers and the system's suggestion as they were when decided
    numbers = await rep_pip.live_numbers(db, pip.representative_id, today)
    goals = rep_pip.full_goals(pip.goals_json, await svc.company_settings(db))
    pip.result_json = json.dumps({"result": data.result, "numbers": numbers, "suggestion": pip_result(numbers, goals),
                                  "decided_on": today.isoformat(), "note": note or None}, ensure_ascii=False, default=str)
    pip.status, pip.result_note, pip.closed_at = data.result, note or None, svc.now_utc()
    pip.closed_by = str(current_user.id)
    await db.commit()
    return await rep_pip.pip_out(db, pip)


# ---------------------------------------------------------------- PIP: the rep's own side

async def _my_rep(db: AsyncSession, user: UserResponse) -> Optional[Representatives]:
    return (await db.execute(select(Representatives).where(
        Representatives.user_id == str(user.id)))).scalars().first()


_REP_FIELDS = ("id", "representative_id", "rep_name", "status", "trigger", "goals", "started_on", "ends_on",
               "manager_signed_at", "rep_signed_at", "result_note", "closed_at", "created_at", "checkpoints")
_REP_CHECKPOINT_FIELDS = ("week", "due_on", "note", "numbers", "checked_at", "rep_ack_at")


def _rep_view(d: dict) -> dict:
    """What the rep sees of his own plan: an allow-list, so a field added later never leaks
    (no suggestion, decision internals or user ids)."""
    out = {k: d.get(k) for k in _REP_FIELDS}
    out["checkpoints"] = [{k: c.get(k) for k in _REP_CHECKPOINT_FIELDS} for c in d.get("checkpoints") or []]
    return out


async def _my_pip_or_404(db: AsyncSession, user: UserResponse, pip_id: int) -> RepPips:
    await rep_pip.ensure_tables(db)
    rep = await _my_rep(db, user)
    pip = (await db.execute(select(RepPips).where(RepPips.id == pip_id))).scalars().first()
    if rep is None or pip is None or pip.representative_id != rep.id or pip.status == "draft":
        raise HTTPException(status_code=404, detail="الخطة غير موجودة")
    return pip


@router.get("/my-pips")
async def my_pips(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await rep_pip.ensure_tables(db)
    rep = await _my_rep(db, current_user)
    if rep is None:
        return []
    # a draft (or a plan cancelled before it ever started) was never shown to the rep
    rows = (await db.execute(select(RepPips).where(
        RepPips.representative_id == rep.id, RepPips.status != "draft", RepPips.started_on.isnot(None))
        .order_by(RepPips.id.desc()))).scalars().all()
    return [_rep_view(await rep_pip.pip_out(db, p)) for p in rows]


@router.post("/my-pips/{pip_id}/sign")
async def sign_my_pip(pip_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    pip = await _my_pip_or_404(db, current_user, pip_id)
    if pip.status != "active":
        raise HTTPException(status_code=409, detail="الخطة مو فعّالة")
    if pip.rep_signed_at is None:
        pip.rep_signed_at = svc.now_utc()
        await db.commit()
        await db.refresh(pip)
    return _rep_view(await rep_pip.pip_out(db, pip))


@router.post("/my-pips/{pip_id}/checkpoints/{week}/ack")
async def ack_my_checkpoint(pip_id: int, week: int, db: AsyncSession = Depends(get_db),
                            current_user: UserResponse = Depends(get_current_user)):
    pip = await _my_pip_or_404(db, current_user, pip_id)
    cp = (await db.execute(select(RepPipCheckpoints).where(
        RepPipCheckpoints.pip_id == pip.id, RepPipCheckpoints.week == week))).scalars().first()
    if cp is None:
        raise HTTPException(status_code=404, detail="هذا الأسبوع مو موجود بالخطة")
    if not cp.note:
        raise HTTPException(status_code=409, detail="ما بيها ملاحظة بعد")
    if cp.rep_ack_at is None:
        cp.rep_ack_at = svc.now_utc()
        await db.commit()
        await db.refresh(cp)
    return _rep_view(await rep_pip.pip_out(db, pip))
