"""Smart reports engine: settings, storing the alerts, the periodic job, and the per-pharmacy refresh.

- ``run_all`` computes the signals (services/report_signals.py) and upserts them by key. An open alert
  that no longer holds is closed ("resolved"). A tasked one stays tasked until its task date has
  passed, then it closes if the cause cleared, or reopens with "the task was not done".
- ``refresh_pharmacy_alerts`` does the same for one pharmacy after a payment or a printed order, so
  a paid customer is not flagged until the next run.
- ``pharmacy_flags`` computes the order-screen warnings live, without storing them.
- ``loop`` runs the job every ``job_hours`` from the app's lifespan; report_job_runs is the lock."""
import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.smart_alerts import OrderAppointments, ReportJobRuns, ReportSettings, SmartAlerts
from services import report_signals as sig
from services.coaching_brief import BAGHDAD

logger = logging.getLogger(__name__)

DEFAULTS: Dict[str, float] = {
    "job_hours": 4, "reorder_min_orders": 4, "reorder_history_days": 180, "reorder_slack": 1.0, "reorder_regular_cv": 0.5, "lead_days": 5,
    "gap_visits": 2, "gap_window_days": 60, "gap_wait_days": 30, "gap_deal_weight": 2,
    "postpone_count": 2, "bnp_window_days": 60, "bnp_pay_drop": 0.5,
    "area_window_days": 90, "area_gap_ratio": 0.6, "area_min_pharmacies": 5, "area_growth_pct": 20,
    "credit_warn_pct": 80, "no_result_days": 3, "returns_window_days": 90, "returns_ratio": 2, "returns_min_value": 50000,
    "bonus_share": 0.8, "new_customer_days": 30,
    # doctor-visit alerts (instruction 8)
    "doctor_behind_after_day": 10, "doctor_integrity_days": 14, "doctor_integrity_pct": 70, "doctor_integrity_min_calls": 5,
}
PHARMACY_KINDS = ("reorder", "other_source", "order_promise", "postponing", "buying_not_paying", "credit_limit",
                  "bonus_only", "bonus_not_needed", "new_customer_lost")
ALL_KINDS = PHARMACY_KINDS + ("doctor_gap", "area_gap", "area_growth", "returns_high", "visit_review",
                                   "doctor_behind", "doctor_integrity")

_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    global _ready
    if _ready:
        return
    conn = await db.connection()
    for t in (SmartAlerts, ReportSettings, ReportJobRuns, OrderAppointments):
        await conn.run_sync(lambda c, t=t: t.__table__.create(c, checkfirst=True))
    await db.commit()
    _ready = True


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def today_baghdad() -> date:
    return now_utc().astimezone(BAGHDAD).date()


async def settings(db: AsyncSession) -> Dict[str, float]:
    await ensure_tables(db)
    out = dict(DEFAULTS)
    for k, v in (await db.execute(select(ReportSettings.key, ReportSettings.value))).all():
        if k in out and v is not None:
            out[k] = v
    return out


async def credit_days(db: AsyncSession) -> int:
    from services.cycle_plan import get_settings

    return int((await get_settings(db))["credit_days"])


def history_days(s: dict) -> int:
    return int(max(s["reorder_history_days"], 2 * s["bnp_window_days"], 2 * s["area_window_days"], s["gap_window_days"])) + 5


async def compute(db: AsyncSession, today: date, s: dict, pharmacy_ids: Optional[set] = None, kinds: Iterable[str] = ALL_KINDS) -> List[dict]:
    kinds = set(kinds)
    base = await sig.Snapshot.load(db, today, history_days(s), pharmacy_ids)
    out: List[dict] = []
    if kinds & {"reorder", "other_source", "order_promise"}:
        out += [d for d in await sig.order_rhythm(db, base, today, s) if d["kind"] in kinds]
    if "credit_limit" in kinds:
        out += await sig.credit_limit(db, base, today, s)
    if kinds & {"bonus_only", "bonus_not_needed"}:
        out += [d for d in await sig.bonus_signals(db, base, today, s) if d["kind"] in kinds]
    if "new_customer_lost" in kinds:
        out += await sig.new_customer_lost(db, base, today, s)
    if "returns_high" in kinds and pharmacy_ids is None:
        out += await sig.returns_signals(db, base, today, s)
    if "doctor_gap" in kinds:
        out += await sig.doctor_gap(db, base, today, s, pharmacy_ids)
    if "postponing" in kinds:
        out += await sig.postponing(db, base, today, s)
    if "buying_not_paying" in kinds:
        out += await sig.buying_not_paying(db, base, today, s, await credit_days(db))
    if "visit_review" in kinds and pharmacy_ids is None:
        out += await sig.visit_review(db, today, s)
    if "doctor_behind" in kinds and pharmacy_ids is None:
        out += await sig.doctor_behind(db, today, s)
    if "doctor_integrity" in kinds and pharmacy_ids is None:
        out += await sig.doctor_integrity(db, today, s)
    if kinds & {"area_gap", "area_growth"} and pharmacy_ids is None:
        out += [d for d in await sig.area_signals(db, base, today, s) if d["kind"] in kinds]
    return out


def _in_scope(a: SmartAlerts, kinds: set, pharmacy_ids: Optional[set]) -> bool:
    if a.kind not in kinds:
        return False
    if pharmacy_ids is None:
        return True
    if a.kind == "doctor_gap":
        return int(a.key.rsplit(":", 1)[1]) in pharmacy_ids
    return a.subject_type == "pharmacy" and a.subject_id in pharmacy_ids


async def store(db: AsyncSession, drafts: List[dict], today: date, kinds: Iterable[str], pharmacy_ids: Optional[set] = None) -> dict:
    """Upsert the drafts by key; close / reopen the alerts of the evaluated scope that changed."""
    kinds = set(kinds)
    now = now_utc()
    by_key = {d["key"]: d for d in drafts}
    existing = {a.key: a for a in (await db.execute(select(SmartAlerts).where(SmartAlerts.kind.in_(kinds)))).scalars().all()}
    counts = {"new": 0, "updated": 0, "closed": 0, "reopened": 0}
    for key, d in by_key.items():
        a = existing.get(key)
        fields = {k: d[k] for k in ("kind", "severity", "subject_type", "subject_id", "product_id", "area_id", "rep_id",
                                    "reading", "suggestion", "data", "amount")}
        if a is None:
            db.add(SmartAlerts(key=key, status="open", first_seen=now, last_seen=now, **fields))
            counts["new"] += 1
            continue
        task_missed = a.status == "tasked" and a.task_date and a.task_date < today.isoformat()
        for k, v in fields.items():
            if k == "rep_id" and a.status == "tasked":
                continue
            setattr(a, k, v)
        a.last_seen = now
        if a.status == "closed":
            a.status, a.closed_at, a.closed_reason, a.task_item_id, a.task_date = "open", None, None, None, None
            a.first_seen = now
            counts["reopened"] += 1
        elif task_missed:
            data = json.loads(a.data or "{}")
            data["task_missed"] = a.task_date
            a.data = json.dumps(data, ensure_ascii=False, default=str)
            a.status = "open"
            counts["reopened"] += 1
        else:
            counts["updated"] += 1
    for key, a in existing.items():
        if key in by_key or a.status == "closed" or not _in_scope(a, kinds, pharmacy_ids):
            continue
        a.status, a.closed_at = "closed", now
        a.closed_reason = "task_done" if a.task_item_id else "resolved"
        counts["closed"] += 1
    await db.commit()
    return counts


async def run_all(db: AsyncSession, today: Optional[date] = None) -> dict:
    today = today or today_baghdad()
    s = await settings(db)
    drafts = await compute(db, today, s)
    return await store(db, drafts, today, ALL_KINDS)


async def refresh_pharmacy_alerts(db: AsyncSession, pharmacy_id: Optional[int]) -> None:
    """Best effort: re-evaluate one pharmacy's alerts after a payment or a printed order."""
    if not pharmacy_id:
        return
    try:
        today = today_baghdad()
        s = await settings(db)
        ids = {pharmacy_id}
        kinds = PHARMACY_KINDS + ("doctor_gap",)
        drafts = await compute(db, today, s, ids, kinds)
        await store(db, drafts, today, kinds, ids)
    except Exception:  # never fail the payment / the order
        logger.exception("refresh_pharmacy_alerts failed for %s", pharmacy_id)
        try:
            await db.rollback()
        except Exception:
            pass


async def refresh_customer_alerts(db: AsyncSession, customer_name: Optional[str]) -> None:
    """A payment names its customer: refresh the pharmacy that carries that name (or name + area)."""
    from models.pharmacies import Pharmacies
    from services.customer_classification import pharmacy_name_keys
    from services.customer_names import normalize_name

    if not customer_name:
        return
    key = normalize_name(customer_name)
    try:
        for pid, name, area in (await db.execute(select(Pharmacies.id, Pharmacies.name, Pharmacies.area))).all():
            if key in pharmacy_name_keys(name, area):
                await refresh_pharmacy_alerts(db, pid)
                return
    except Exception:
        logger.exception("refresh_customer_alerts failed for %s", customer_name)


async def pharmacy_flags(db: AsyncSession, pharmacy_id: int) -> List[dict]:
    """The order-screen warnings for one pharmacy, computed now (nothing stored)."""
    today = today_baghdad()
    s = await settings(db)
    drafts = await compute(db, today, s, {pharmacy_id}, ("buying_not_paying", "postponing", "credit_limit"))
    return [{"kind": d["kind"], "severity": d["severity"], "reading": d["reading"], "suggestion": d["suggestion"],
             "data": json.loads(d["data"])} for d in drafts]


# ---------------------------------------------------------------- the job

async def run_job(session_maker, force: bool = False) -> Optional[dict]:
    """One run if it is due (and nobody else is running): records it in report_job_runs."""
    async with session_maker() as db:
        return await run_job_db(db, force)


async def run_job_db(db: AsyncSession, force: bool = False) -> Optional[dict]:
    """One run if it is due (and nobody else is running): records it in report_job_runs."""
    await ensure_tables(db)
    s = await settings(db)
    last = (await db.execute(select(ReportJobRuns).order_by(ReportJobRuns.id.desc()).limit(1))).scalar()
    now = now_utc()
    if last is not None and not force:
        started = last.started_at if last.started_at.tzinfo else last.started_at.replace(tzinfo=timezone.utc)
        if last.finished_at is None and now - started < timedelta(minutes=30):
            return None  # another run is going
        if last.finished_at is not None and now - started < timedelta(hours=float(s["job_hours"])):
            return None
    run = ReportJobRuns(started_at=now)
    db.add(run)
    await db.commit()
    try:
        counts = await run_all(db)
        counts["digest"] = await send_weekly_digest(db)
        run.counts = json.dumps(counts)
    except Exception as e:
        logger.exception("smart reports job failed")
        await db.rollback()
        run.error = str(e)[:1000]
        counts = {"error": str(e)[:200]}
    run.finished_at = now_utc()
    db.add(run)
    await db.commit()
    return counts


DIGEST_MARK = "digest_week"


async def send_weekly_digest(db: AsyncSession, force: bool = False) -> int:
    """On Saturday (Baghdad), once a week: a bell notification to each user whose role can view the
    reports page, with the counts and the top critical readings of their scope."""
    from types import SimpleNamespace

    from sqlalchemy import text

    from models.app_users import App_users
    from models.order_deliveries import OrderEvents
    from models.representatives import Representatives
    from services.area_scope import get_customer_scope

    today = today_baghdad()
    week = today.isocalendar()[0] * 100 + today.isocalendar()[1]
    if not force and today.weekday() != 5:
        return 0
    mark = await db.get(ReportSettings, DIGEST_MARK)
    if not force and mark is not None and int(mark.value or 0) == week:
        return 0
    roles = {r for (r,) in (await db.execute(text("SELECT role FROM permissions WHERE page = 'reports' AND can_view"))).all()} | {"admin"}
    users: Dict[str, str] = {}
    for uid, role in (await db.execute(select(App_users.user_id, App_users.role))).all():
        users[uid] = role
    for uid, role in (await db.execute(select(Representatives.user_id, Representatives.role))).all():
        users[uid] = role  # a rep row decides the role, as in permission_check
    alerts = (await db.execute(select(SmartAlerts).where(SmartAlerts.status.in_(("open", "tasked"))))).scalars().all()
    from routers.order_deliveries import ensure_tables as ensure_event_tables

    await ensure_event_tables(db)
    sent = 0
    for uid, role in users.items():
        if role not in roles or not uid:
            continue
        scope = await get_customer_scope(db, SimpleNamespace(id=uid, role=role))
        mine = [a for a in alerts if scope.unrestricted or scope.covers(a.area_id, a.rep_id)]
        if not mine:
            continue
        crit = sorted([a for a in mine if a.severity == "critical"], key=lambda a: -(a.amount or 0))
        warn = sum(1 for a in mine if a.severity == "warning")
        good = sum(1 for a in mine if a.severity == "positive")
        lines = [f"ملخص الأسبوع: {len(crit)} حرجة، {warn} تحذير، {good} إيجابية"]
        lines += [f"• {a.reading[:140]}" for a in crit[:3]]
        db.add(OrderEvents(target_user_id=uid, kind="weekly_digest", order_id=0, message=chr(10).join(lines)))
        sent += 1
    if mark is None:
        db.add(ReportSettings(key=DIGEST_MARK, value=week))
    else:
        mark.value = week
    await db.commit()
    return sent


async def loop(session_maker, first_delay: int = 60, every: int = 600) -> None:
    await asyncio.sleep(first_delay)
    while True:
        try:
            await run_job(session_maker)
        except Exception:
            logger.exception("smart reports loop")
        await asyncio.sleep(every)
