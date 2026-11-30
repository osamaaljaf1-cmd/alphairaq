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

from models.smart_alerts import ReportJobRuns, ReportSettings, SmartAlerts
from services import report_signals as sig
from services.coaching_brief import BAGHDAD

logger = logging.getLogger(__name__)

DEFAULTS: Dict[str, float] = {
    "job_hours": 4, "reorder_min_orders": 3, "reorder_history_days": 180, "reorder_slack": 1.5, "lead_days": 3,
    "gap_visits": 2, "gap_window_days": 60, "gap_wait_days": 30, "gap_deal_weight": 2,
    "postpone_count": 2, "bnp_window_days": 60, "bnp_pay_drop": 0.5,
    "area_window_days": 90, "area_gap_ratio": 0.6, "area_min_pharmacies": 5, "area_growth_pct": 20,
}
PHARMACY_KINDS = ("reorder", "other_source", "postponing", "buying_not_paying")
ALL_KINDS = PHARMACY_KINDS + ("doctor_gap", "area_gap", "area_growth")

_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    global _ready
    if _ready:
        return
    conn = await db.connection()
    for t in (SmartAlerts, ReportSettings, ReportJobRuns):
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
    if kinds & {"reorder", "other_source"}:
        out += [d for d in await sig.order_rhythm(db, base, today, s) if d["kind"] in kinds]
    if "doctor_gap" in kinds:
        out += await sig.doctor_gap(db, base, today, s, pharmacy_ids)
    if "postponing" in kinds:
        out += await sig.postponing(db, base, today, s)
    if "buying_not_paying" in kinds:
        out += await sig.buying_not_paying(db, base, today, s, await credit_days(db))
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
    drafts = await compute(db, today, s, {pharmacy_id}, ("buying_not_paying", "postponing"))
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


async def loop(session_maker, first_delay: int = 60, every: int = 600) -> None:
    await asyncio.sleep(first_delay)
    while True:
        try:
            await run_job(session_maker)
        except Exception:
            logger.exception("smart reports loop")
        await asyncio.sleep(every)
