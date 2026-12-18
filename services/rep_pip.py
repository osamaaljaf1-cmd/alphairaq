"""PIP lifecycle (rep scorecard phase 3): drafts made from closed months, activation by a manager,
weekly checkpoints with frozen numbers, closing. Nothing starts by itself: a trigger only makes a draft."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.app_users import App_users
from models.order_deliveries import OrderEvents
from models.rep_scorecard import RepPipCheckpoints, RepPips
from models.representatives import Representatives
from models.user_assignments import User_assignments
from services import rep_scorecard as sc
from services.coaching_brief import BAGHDAD
from services.coaching_insights import today_baghdad
from services.scorecard_math import pip_result, pip_trigger

OPEN = ("draft", "active")
_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    global _ready
    if _ready:
        return
    await sc.ensure_tables(db)
    conn = await db.connection()
    for t in (RepPips, RepPipCheckpoints):
        await conn.run_sync(lambda c, t=t: t.__table__.create(c, checkfirst=True))
    # one open PIP per rep, enforced by the database (two workers closing at once cannot both draft)
    await db.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_rep_pips_one_open ON rep_pips (representative_id) "
                          "WHERE status IN ('draft', 'active')"))
    await db.commit()
    _ready = True


def default_goals(s: dict) -> dict:
    return {"min_total": s["pip_low_total"], "min_target": s["pip_target_pct"], "notes": []}


def read_dict(text_: Optional[str]) -> dict:
    """A stored JSON object, or {} when it is missing, malformed or not an object."""
    try:
        v = json.loads(text_ or "{}")
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def full_goals(text_: Optional[str], company: dict) -> dict:
    """Stored goals over the defaults: min_total, min_target and notes (a list of at most 3 strings) are always there."""
    out = {**default_goals(company), **{k: v for k, v in read_dict(text_).items() if v is not None}}
    for k in ("min_total", "min_target"):
        if isinstance(out[k], bool) or not isinstance(out[k], (int, float)):
            out[k] = default_goals(company)[k]
    notes = out.get("notes")
    out["notes"] = [n for n in notes if isinstance(n, str)][:3] if isinstance(notes, list) else []
    return out


def _target_raw(card_json: str) -> Optional[float]:
    try:
        return ((json.loads(card_json).get("subs") or {}).get("target") or {}).get("raw")
    except (ValueError, AttributeError):
        return None


async def notify(db: AsyncSession, user_ids, kind: str, pip_id: int, message: str) -> None:
    """Bell notices (added to the session; the caller commits)."""
    from routers.order_deliveries import ensure_tables as ensure_event_tables
    await ensure_event_tables(db)
    seen = set()
    for uid in user_ids:
        if uid and str(uid) not in seen:
            seen.add(str(uid))
            db.add(OrderEvents(target_user_id=str(uid), kind=kind, order_id=pip_id, message=message))


async def manager_user_ids(db: AsyncSession, rep_id: int) -> List[str]:
    """The responsible manager's own login: Representatives.user_id of the assignment's manager_rep_id.
    The assignment row's user_id is whoever saved it (the admin, from the Permissions page), so it is
    only a fallback when the manager rep has no user (same rule as routers/order_deliveries)."""
    rows = (await db.execute(select(User_assignments.user_id, User_assignments.manager_rep_id).where(
        User_assignments.assignment_type == "manager", User_assignments.assigned_rep_id == rep_id))).all()
    mgr_ids = [m for _, m in rows if m is not None]
    users = {}
    if mgr_ids:
        users = dict((await db.execute(select(Representatives.id, Representatives.user_id)
                                       .where(Representatives.id.in_(mgr_ids)))).all())
    out: List[str] = []
    for assign_uid, mgr_rep_id in rows:
        uid = users.get(mgr_rep_id) or assign_uid
        if uid and str(uid) not in out:
            out.append(str(uid))
    return out


async def admin_user_ids(db: AsyncSession) -> List[str]:
    ids = [r[0] for r in (await db.execute(select(App_users.user_id).where(App_users.role == "admin"))).all()]
    ids += [r[0] for r in (await db.execute(select(Representatives.user_id).where(Representatives.role == "admin"))).all()]
    return [str(i) for i in ids if i]


async def rep_user_id(db: AsyncSession, rep_id: int) -> Optional[str]:
    uid = (await db.execute(select(Representatives.user_id).where(Representatives.id == rep_id))).scalar()
    return str(uid) if uid else None


async def check_triggers(db: AsyncSession, year: int, month: int) -> int:
    """After a month is closed: a draft PIP for every rep whose closed months fire a rule. A rep with an
    open PIP only gets the new months added to it. Returns the drafts created."""
    await ensure_tables(db)
    key = sc.month_key(year, month)
    rows = await sc.closed_rows(db)  # every closed month: a rep acts only when ``key`` is his newest
    by_rep: dict = {}
    for r in rows:  # closed_rows is newest first
        by_rep.setdefault(r.representative_id, []).append(r)
    company = await sc.company_settings(db)
    created = 0
    pips = list((await db.execute(select(RepPips))).scalars().all())
    names = {r.id: r.name for r in (await db.execute(select(Representatives))).scalars().all()}
    admins = await admin_user_ids(db)
    from routers.order_deliveries import ensure_tables as ensure_event_tables
    await ensure_event_tables(db)  # it commits on first use: never inside the savepoint below
    for rep_id, rrows in by_rep.items():
        if not rrows or rrows[0].month != key:
            continue  # the run starts at the month just closed, and only when it is the rep's newest
        history = [{"month": r.month, "status": r.status, "total": r.total, "target": _target_raw(r.card_json)} for r in rrows]
        trig = pip_trigger(history, company)
        if trig is None:
            continue
        mine = [p for p in pips if p.representative_id == rep_id]
        if any(key in (read_dict(p.trigger_json).get("months") or []) for p in mine if p.status not in OPEN):
            continue  # this month already led to a plan that ended
        open_pip = next((p for p in mine if p.status in OPEN), None)
        if open_pip is not None:
            t = read_dict(open_pip.trigger_json)
            months = list(t.get("months") or [])
            add = [m for m in trig["months"] if m not in months]
            if add:
                t["months"] = sorted(set(months + add), reverse=True)
                open_pip.trigger_json = json.dumps(t, ensure_ascii=False)
            continue
        pip = RepPips(representative_id=rep_id, status="draft", trigger_json=json.dumps(trig, ensure_ascii=False),
                      goals_json=json.dumps(default_goals(company), ensure_ascii=False), created_at=sc.now_utc())
        sp = await db.begin_nested()  # a losing insert rolls back together with its bells
        try:
            db.add(pip)
            await db.flush()
            recipients = await manager_user_ids(db, rep_id) + admins
            await notify(db, recipients, "pip_draft", pip.id,
                         f"مسودة خطة تحسين أداء للمندوب {names.get(rep_id, '')} جاهزة للمراجعة")
            await db.flush()
            await sp.commit()
        except IntegrityError:  # another worker drafted it at the same moment
            await sp.rollback()
            continue
        created += 1
    await db.commit()
    return created


def _iso(d) -> Optional[str]:
    return d.isoformat() if d else None


def baghdad_day(dt) -> Optional[date]:
    """The Baghdad calendar day of a stored timestamp (naive values are UTC, as SQLite returns them)."""
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BAGHDAD).date()


async def pip_out(db: AsyncSession, pip: RepPips) -> dict:
    cps = (await db.execute(select(RepPipCheckpoints).where(RepPipCheckpoints.pip_id == pip.id)
                            .order_by(RepPipCheckpoints.week))).scalars().all()
    rep = (await db.execute(select(Representatives).where(Representatives.id == pip.representative_id))).scalars().first()
    goals = full_goals(pip.goals_json, await sc.company_settings(db))
    out = {
        "id": pip.id, "representative_id": pip.representative_id, "rep_name": rep.name if rep else None,
        "status": pip.status, "trigger": read_dict(pip.trigger_json), "goals": goals,
        "started_on": pip.started_on, "ends_on": pip.ends_on,
        "manager_signed_at": _iso(pip.manager_signed_at), "manager_signed_by": pip.manager_signed_by,
        "rep_signed_at": _iso(pip.rep_signed_at), "result_note": pip.result_note,
        "closed_at": _iso(pip.closed_at), "closed_by": pip.closed_by, "created_at": _iso(pip.created_at),
        "result": read_dict(pip.result_json) or None,
        "checkpoints": [{"week": c.week, "due_on": c.due_on, "note": c.note,
                         "numbers": json.loads(c.numbers_json) if c.numbers_json else None,
                         "checked_at": _iso(c.checked_at), "checked_by": c.checked_by,
                         "rep_ack_at": _iso(c.rep_ack_at)} for c in cps],
        "suggestion": None,
    }
    today = today_baghdad()
    if pip.status == "active" and pip.ends_on and today.isoformat() >= pip.ends_on:
        numbers = await live_numbers(db, pip.representative_id, today)
        out["suggestion"] = pip_result(numbers, goals)  # None = «بيانات غير كافية», never "failed" by default
        out["suggestion_numbers"] = numbers
    return out


async def live_numbers(db: AsyncSession, rep_id: int, today: date) -> dict:
    live = (await sc.compute_month(db, today.year, today.month, [rep_id], today)).get(rep_id) or {}
    return {"total": live.get("total"), "status": live.get("status"), "kind": live.get("kind"),
            "target": ((live.get("subs") or {}).get("target") or {}).get("raw")}


def week_dates(started_on: date, days: int) -> List[tuple]:
    ends = started_on + timedelta(days=days)
    out, w = [], 1
    while started_on + timedelta(days=7 * w) <= ends:
        out.append((w, started_on + timedelta(days=7 * w)))
        w += 1
    return out


# ---------------------------------------------------------------- termination report (evidence only)

NO_DATA = "لا توجد بيانات بالنظام"
DISCLAIMER = "هذا التقرير يعرض بيانات النظام فقط؛ قرار الإيقاف للإدارة"


def _g(d, *keys):
    """Read a nested key defensively: any missing step gives None."""
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _loads(s) -> dict:
    try:
        v = json.loads(s) if s else {}
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


async def termination_report(db: AsyncSession, pip: RepPips) -> dict:
    """What the system recorded about the rep, from the frozen monthly cards; nothing is recomputed."""
    from datetime import datetime, timezone
    from models.areas import Areas
    from models.coaching import Coaching_sessions, Coaching_trainings
    from models.rep_scorecard import RepScorecardSettingLog
    from models.smart_alerts import SmartAlerts
    from routers.coaching import _display_name
    from routers.coaching_insights import _managers_of, _warnings_for
    from services import report_engine
    from services.area_scope import _areas_for_reps
    from services.coaching_insights import DONE_STATUSES

    rid = pip.representative_id
    rep = (await db.execute(select(Representatives).where(Representatives.id == rid))).scalars().first()
    area_ids = set(await _areas_for_reps(db, [rid]) or [])
    areas = []
    if area_ids:
        areas = sorted(n for (n,) in (await db.execute(select(Areas.name).where(Areas.id.in_(list(area_ids))))).all() if n)
    managers = await _managers_of(db)

    rows = list(reversed(await sc.closed_rows(db, rep_ids=[rid])))  # oldest first
    target, field_m, gps, appts = [], [], [], []
    for r in rows:
        c = _loads(r.card_json)
        target.append({"month": r.month, "target": _g(c, "subs", "target", "raw"), "total": r.total, "status": r.status})
        field_m.append({"month": r.month, "reach": _g(c, "subs", "reach", "raw"),
                        "adherence": _g(c, "subs", "adherence", "raw"), "status": r.status})
        integ = _g(c, "inputs", "integrity") or {}
        gps.append({"month": r.month, "gps": _g(c, "subs", "gps", "raw"),
                    "gps_total": integ.get("gps_total"), "gps_matched": integ.get("gps_matched"),
                    "misses": integ.get("misses") or []})
        ap = _g(c, "inputs", "commercial", "appointments") or {}
        appts.append({"month": r.month, "due": ap.get("due"), "kept": ap.get("kept")})

    sessions = (await db.execute(
        select(Coaching_sessions).where(Coaching_sessions.representative_id == rid,
                                        Coaching_sessions.status.in_(DONE_STATUSES))
        .order_by(Coaching_sessions.session_date).limit(200))).scalars().all()
    trainings = (await db.execute(
        select(Coaching_trainings).where(Coaching_trainings.representative_id == rid)
        .order_by(Coaching_trainings.id).limit(200))).scalars().all()
    # the coaching effect as of the decision (closing day, else the plan's end), never the print day
    effect_on = baghdad_day(pip.closed_at)
    if effect_on is None and pip.ends_on:
        try:
            effect_on = date.fromisoformat(pip.ends_on[:10])
        except ValueError:
            effect_on = None
    effect_on = effect_on or today_baghdad()
    effect = ((await _warnings_for(db, [rid], effect_on)) or {}).get(rid)

    await report_engine.ensure_tables(db)
    alerts = (await db.execute(
        select(SmartAlerts).where(SmartAlerts.rep_id == rid, SmartAlerts.kind.in_(("buying_not_paying", "postponing")))
        .order_by(SmartAlerts.first_seen.desc()).limit(200))).scalars().all()
    logs = (await db.execute(
        select(RepScorecardSettingLog).where(RepScorecardSettingLog.representative_id == rid)
        .order_by(RepScorecardSettingLog.id.desc()).limit(200))).scalars().all()

    async def name_of(uid: Optional[str]) -> Optional[str]:
        return (await _display_name(db, uid)) or None if uid else None

    pip_d = await pip_out(db, pip)
    pip_d["manager_signed_by_name"] = await name_of(pip.manager_signed_by)
    if pip_d.get("result") is not None:  # who decided and when, next to what was decided
        pip_d["result"]["closed_by_name"] = await name_of(pip.closed_by)
        pip_d["result"]["closed_at"] = _iso(pip.closed_at)

    return {
        "rep": {"id": rid, "name": rep.name if rep else None, "manager_name": managers.get(rid), "areas": areas},
        "pip": pip_d,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sections": {
            "target": target,
            "field": {"months": field_m, "flagged": [{"month": m["month"], "status": m["status"]}
                                                     for m in field_m if m["status"] in ("yellow", "red")]},
            "coaching": {
                "sessions": [{"date": s.session_date, "overall_pct": s.overall_pct,
                              "development_area": s.development_area,
                              "prev_plan_compliance": s.prev_plan_compliance} for s in sessions],
                "trainings": [{"topic": t.topic, "status": t.status, "created_at": _iso(t.created_at),
                               "check_result": t.check_result, "checked_at": _iso(t.checked_at)} for t in trainings],
                "effect": effect,
                "effect_on": effect_on.isoformat(),
            },
            "integrity": {"gps": gps, "samples": NO_DATA, "bonus_promises": NO_DATA},
            "credit": {"appointments": appts,
                       "alerts": [{"kind": a.kind, "reading": a.reading, "first_seen": _iso(a.first_seen), "status": a.status}
                                  for a in alerts]},
        },
        "settings_log": [{"key": l.key, "old": l.old, "new": l.new, "user_name": l.user_name, "at": _iso(l.at)} for l in logs],
        "disclaimer": DISCLAIMER,
    }
