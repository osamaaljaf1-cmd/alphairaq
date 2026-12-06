"""PIP lifecycle (rep scorecard phase 3): drafts made from closed months, activation by a manager,
weekly checkpoints with frozen numbers, closing. Nothing starts by itself: a trigger only makes a draft."""
from __future__ import annotations

import json
from datetime import date, timedelta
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
    rows = await db.execute(select(User_assignments.user_id).where(
        User_assignments.assignment_type == "manager", User_assignments.assigned_rep_id == rep_id))
    return [str(r[0]) for r in rows.all()]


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
    rows = [r for r in await sc.closed_rows(db) if r.month <= key]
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
            continue  # the run starts at the month just closed
        history = [{"month": r.month, "status": r.status, "total": r.total, "target": _target_raw(r.card_json)} for r in rrows]
        trig = pip_trigger(history, company)
        if trig is None:
            continue
        mine = [p for p in pips if p.representative_id == rep_id]
        if any(key in (json.loads(p.trigger_json).get("months") or []) for p in mine if p.status not in OPEN):
            continue  # this month already led to a plan that ended
        open_pip = next((p for p in mine if p.status in OPEN), None)
        if open_pip is not None:
            t = json.loads(open_pip.trigger_json)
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


async def pip_out(db: AsyncSession, pip: RepPips) -> dict:
    cps = (await db.execute(select(RepPipCheckpoints).where(RepPipCheckpoints.pip_id == pip.id)
                            .order_by(RepPipCheckpoints.week))).scalars().all()
    rep = (await db.execute(select(Representatives).where(Representatives.id == pip.representative_id))).scalars().first()
    goals = json.loads(pip.goals_json)
    out = {
        "id": pip.id, "representative_id": pip.representative_id, "rep_name": rep.name if rep else None,
        "status": pip.status, "trigger": json.loads(pip.trigger_json), "goals": goals,
        "started_on": pip.started_on, "ends_on": pip.ends_on,
        "manager_signed_at": _iso(pip.manager_signed_at), "manager_signed_by": pip.manager_signed_by,
        "rep_signed_at": _iso(pip.rep_signed_at), "result_note": pip.result_note,
        "closed_at": _iso(pip.closed_at), "created_at": _iso(pip.created_at),
        "checkpoints": [{"week": c.week, "due_on": c.due_on, "note": c.note,
                         "numbers": json.loads(c.numbers_json) if c.numbers_json else None,
                         "checked_at": _iso(c.checked_at), "checked_by": c.checked_by,
                         "rep_ack_at": _iso(c.rep_ack_at)} for c in cps],
        "suggestion": None,
    }
    today = today_baghdad()
    if pip.status == "active" and pip.ends_on and today.isoformat() >= pip.ends_on:
        live = (await sc.compute_month(db, today.year, today.month, [pip.representative_id], today)).get(pip.representative_id) or {}
        numbers = {"total": live.get("total"), "target": ((live.get("subs") or {}).get("target") or {}).get("raw")}
        out["suggestion"] = pip_result(numbers, goals)
        out["suggestion_numbers"] = numbers
    return out


async def live_numbers(db: AsyncSession, rep_id: int, today: date) -> dict:
    live = (await sc.compute_month(db, today.year, today.month, [rep_id], today)).get(rep_id) or {}
    return {"total": live.get("total"), "status": live.get("status"),
            "target": ((live.get("subs") or {}).get("target") or {}).get("raw")}


def week_dates(started_on: date, days: int) -> List[tuple]:
    ends = started_on + timedelta(days=days)
    out, w = [], 1
    while started_on + timedelta(days=7 * w) <= ends:
        out.append((w, started_on + timedelta(days=7 * w)))
        w += 1
    return out
