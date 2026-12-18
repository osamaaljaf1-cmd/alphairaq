"""Smart reports (page "reports"): alerts, the pulse, the reps and the area x product reach, the
order-screen flags, turning an alert into a call of the rep's daily plan, and the settings.
See docs/superpowers/specs/2026-11-30-smart-reports-design.md."""
import json
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.activity_logs import Activity_logs
from models.areas import Areas
from models.coaching import Coaching_sessions
from models.collection_appointments import CollectionAppointments
from models.cycle import Cycle_day_items
from models.doctors import Doctors
from models.payments import Payments
from models.pharmacies import Pharmacies
from models.products import Products
from models.representatives import Representatives
from models.smart_alerts import ReportSettings, SmartAlerts
from schemas.auth import UserResponse
from services import report_engine as engine
from services import report_signals as sig
from services.access import require_admin, require_view_any
from services.area_scope import _areas_for_reps, get_customer_scope
from services.coaching_brief import month_bounds
from services.coaching_insights import DONE_STATUSES, month_achievement, net_sales_by_rep
from services.metrics import achievement_pct
from services.customer_classification import pharmacy_name_keys
from services.customer_names import normalize_name
from services.permission_check import has_permission, resolve_user_role

router = APIRouter(prefix="/api/v1/reports", tags=["reports"])
PAGE = "reports"
REP_ROLES = ("rep", "sales", "scientific")


async def _viewer(db: AsyncSession, user: UserResponse):
    await require_view_any(db, user, (PAGE,))
    await engine.ensure_tables(db)
    return await get_customer_scope(db, user)


def _month(month: Optional[str]) -> tuple:
    if month:
        try:
            y, m = month.split("-")
            return int(y), int(m)
        except ValueError:
            raise HTTPException(status_code=400, detail="الشهر بصيغة YYYY-MM")
    t = engine.today_baghdad()
    return t.year, t.month


class Focus:
    """The page's optional filter: one rep and/or one area (on top of the caller's scope). A rep
    filter keeps his pharmacies' alerts and the area alerts of his areas; an area filter keeps that
    area's alerts, pharmacies and reps."""

    def __init__(self, rep_id: Optional[int], area_id: Optional[int], rep_areas: set):
        self.rep_id, self.area_id, self.rep_areas = rep_id, area_id, rep_areas

    def area(self, aid: Optional[int]) -> bool:
        return (not self.area_id or aid == self.area_id) and (not self.rep_id or aid in self.rep_areas)

    def pharmacy(self, area_id: Optional[int], rep_id: Optional[int]) -> bool:
        return (not self.area_id or area_id == self.area_id) and (not self.rep_id or rep_id == self.rep_id)

    def rep(self, rid: int, areas: set) -> bool:
        return (not self.rep_id or rid == self.rep_id) and (not self.area_id or self.area_id in areas)

    def alert(self, a: SmartAlerts) -> bool:
        area = a.subject_id if a.subject_type == "area" else a.area_id
        if self.area_id and area != self.area_id:
            return False
        if self.rep_id and not (a.rep_id == self.rep_id or (a.rep_id is None and area in self.rep_areas)):
            return False
        return True


async def _focus(db: AsyncSession, rep_id: Optional[int], area_id: Optional[int]) -> Focus:
    return Focus(rep_id, area_id, await _areas_for_reps(db, [rep_id]) if rep_id else set())


def _alert_out(a: SmartAlerts, names: dict) -> dict:
    return {
        "id": a.id, "kind": a.kind, "severity": a.severity, "subject_type": a.subject_type, "subject_id": a.subject_id,
        "subject_name": names["subject"].get((a.subject_type, a.subject_id)), "product_id": a.product_id,
        "product_name": names["product"].get(a.product_id), "area_id": a.area_id, "area_name": names["area"].get(a.area_id),
        "rep_id": a.rep_id, "rep_name": names["rep"].get(a.rep_id), "reading": a.reading, "suggestion": a.suggestion,
        "data": json.loads(a.data or "{}"), "amount": a.amount, "status": a.status, "task_date": a.task_date,
        "first_seen": a.first_seen, "last_seen": a.last_seen,
    }


async def _names(db: AsyncSession, alerts: List[SmartAlerts]) -> dict:
    ph = {a.subject_id for a in alerts if a.subject_type == "pharmacy"}
    dr = {a.subject_id for a in alerts if a.subject_type == "doctor"}
    ar = {a.area_id for a in alerts if a.area_id} | {a.subject_id for a in alerts if a.subject_type == "area"}
    subject = {}
    for i, n in (await db.execute(select(Pharmacies.id, Pharmacies.name).where(Pharmacies.id.in_(ph or {-1})))).all():
        subject[("pharmacy", i)] = n
    for i, n in (await db.execute(select(Doctors.id, Doctors.name).where(Doctors.id.in_(dr or {-1})))).all():
        subject[("doctor", i)] = n
    rp = {a.subject_id for a in alerts if a.subject_type == "rep"}
    for i, n in (await db.execute(select(Representatives.id, Representatives.name).where(Representatives.id.in_(rp or {-1})))).all():
        subject[("rep", i)] = n
    area = dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_(ar or {-1})))).all())
    for i in ar:
        subject[("area", i)] = area.get(i)
    product = dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_({a.product_id for a in alerts if a.product_id} or {-1})))).all())
    rep = dict((await db.execute(select(Representatives.id, Representatives.name).where(Representatives.id.in_({a.rep_id for a in alerts if a.rep_id} or {-1})))).all())
    return {"subject": subject, "area": area, "product": product, "rep": rep}


SEVERITY_ORDER = {"critical": 0, "warning": 1, "positive": 2}


@router.get("/alerts")
async def list_alerts(
    kind: Optional[str] = None, severity: Optional[str] = None, status: str = Query("active"),
    rep_id: Optional[int] = None, area_id: Optional[int] = None,
    limit: int = Query(200, ge=1, le=2000), db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user),
):
    """The alerts in the caller's scope (and the optional rep / area filter), the most serious first.
    status: active (open + tasked) | open | tasked | closed."""
    scope = await _viewer(db, current_user)
    focus = await _focus(db, rep_id, area_id)
    q = select(SmartAlerts)
    q = q.where(SmartAlerts.status.in_(("open", "tasked"))) if status == "active" else q.where(SmartAlerts.status == status)
    if kind:
        q = q.where(SmartAlerts.kind.in_(kind.split(",")))
    if severity:
        q = q.where(SmartAlerts.severity.in_(severity.split(",")))
    rows = [a for a in (await db.execute(q)).scalars().all()
            if (scope.unrestricted or scope.covers(a.area_id, a.rep_id)) and focus.alert(a)]
    rows.sort(key=lambda a: (SEVERITY_ORDER.get(a.severity, 9), a.status == "tasked", -(a.amount or 0), a.id))
    total, critical = len(rows), sum(1 for a in rows if a.severity == "critical")  # before the list is cut
    rows = rows[:limit]
    names = await _names(db, rows)
    last_run = (await db.execute(select(func.max(engine.ReportJobRuns.finished_at)))).scalar()
    return {"items": [_alert_out(a, names) for a in rows], "last_run": last_run, "total": total, "critical": critical}


# ---------------------------------------------------------------- reps

async def _reps_in_scope(db: AsyncSession, scope, user: UserResponse) -> List[Representatives]:
    q = select(Representatives).where(Representatives.role.in_(REP_ROLES))
    if not scope.unrestricted:
        own = (await db.execute(select(Representatives.id).where(Representatives.user_id == str(user.id)))).scalars().all()
        q = q.where(Representatives.id.in_(set(scope.rep_ids) | set(own) or {-1}))
    return (await db.execute(q.order_by(Representatives.name))).scalars().all()


async def _appointments_kept(db: AsyncSession, rep: Representatives, first: date, last: date) -> dict:
    """Of the rep's collection appointments dated within [first, last] (passed only), how many a
    payment of that customer met by the date."""
    from routers.collections import ensure_appointments_table

    await ensure_appointments_table(db)
    last = min(last, engine.today_baghdad() - timedelta(days=1))
    if last < first:
        return {"due": 0, "kept": 0, "pct": None}
    logs = (await db.execute(select(Activity_logs).where(
        Activity_logs.user_id == rep.user_id, Activity_logs.visit_type == "debt_follow_up",
        Activity_logs.timestamp >= sig.day_start_utc(first - timedelta(days=120))))).scalars().all()
    if not logs:
        return {"due": 0, "kept": 0, "pct": None}
    dates: Dict[int, list] = {}
    for lid, d in (await db.execute(select(CollectionAppointments.log_id, CollectionAppointments.collection_date).where(
            CollectionAppointments.log_id.in_([l.id for l in logs])))).all():
        dates.setdefault(lid, []).append(d)
    ph = {p: (n, a) for p, n, a in (await db.execute(select(Pharmacies.id, Pharmacies.name, Pharmacies.area).where(
        Pharmacies.id.in_({l.pharmacy_id for l in logs if l.pharmacy_id} or {-1})))).all()}
    pays: Dict[str, list] = {}
    for name, at in (await db.execute(select(Payments.customer_name, Payments.created_at).where(
            (Payments.status.is_(None)) | (Payments.status != "canceled"),
            Payments.created_at >= sig.day_start_utc(first - timedelta(days=120))))).all():
        if at is not None:
            pays.setdefault(normalize_name(name), []).append(sig._as_utc(at))
    due = kept = 0
    for l in logs:
        ds = dates.get(l.id) or ([l.collection_date] if l.collection_date else [])
        name, area = ph.get(l.pharmacy_id, (l.pharmacy_name, None))
        keys = pharmacy_name_keys(name, area)
        times = [t for k in keys for t in pays.get(k, [])]
        for d in ds:
            if d is None or not (first <= d <= last):
                continue
            due += 1
            if any(sig._as_utc(l.timestamp) < t < sig.day_start_utc(d + timedelta(days=1)) for t in times):
                kept += 1
    return {"due": due, "kept": kept, "pct": round(kept / due * 100, 1) if due else None}


async def _no_result(db: AsyncSession, rep: Representatives, start: datetime, end: datetime, days: int) -> dict:
    """A sales rep's pharmacy visits that no order (any status but rejected) and no payment of that
    pharmacy followed within ``days`` days, and the pharmacies he visited 3+ times without a result."""
    from models.orders import Orders

    visits = (await db.execute(select(Activity_logs.pharmacy_id, Activity_logs.timestamp).where(
        Activity_logs.user_id == rep.user_id, Activity_logs.type == "pharmacy_visit", Activity_logs.pharmacy_id.isnot(None),
        Activity_logs.timestamp >= start, Activity_logs.timestamp < end))).all()
    if not visits:
        return {"visits": 0, "without_result": 0, "pct": None, "pharmacies": []}
    pids = {p for p, _ in visits}
    orders: Dict[int, list] = {}
    for pid, at in (await db.execute(select(Orders.pharmacy_id, Orders.created_at).where(
            Orders.pharmacy_id.in_(pids), Orders.status.notin_(("rejected", "refused", "canceled", "cancelled")),
            Orders.created_at >= start))).all():
        if at is not None:
            orders.setdefault(pid, []).append(sig.local_day(at))
    ph = {p: (n, a) for p, n, a in (await db.execute(select(Pharmacies.id, Pharmacies.name, Pharmacies.area).where(Pharmacies.id.in_(pids)))).all()}
    keys = {p: pharmacy_name_keys(n, a) for p, (n, a) in ph.items()}
    pays: Dict[str, list] = {}
    for name, at in (await db.execute(select(Payments.customer_name, Payments.created_at).where(
            (Payments.status.is_(None)) | (Payments.status != "canceled"), Payments.created_at >= start))).all():
        if at is not None:
            pays.setdefault(normalize_name(name), []).append(sig.local_day(at))
    none = 0
    per: Dict[int, list] = {}
    for pid, at in visits:
        d = sig.local_day(at)
        hit = any(d <= o <= d + timedelta(days=days) for o in orders.get(pid, [])) or any(
            d <= t <= d + timedelta(days=days) for k in keys.get(pid, []) for t in pays.get(k, []))
        per.setdefault(pid, []).append(hit)
        none += 0 if hit else 1
    stuck = [{"id": p, "name": ph.get(p, ("",))[0], "visits": len(h)} for p, h in per.items() if len(h) >= 3 and not any(h)]
    return {"visits": len(visits), "without_result": none, "pct": round(none / len(visits) * 100, 1),
            "pharmacies": sorted(stuck, key=lambda x: -x["visits"])}


async def _medical(db: AsyncSession, rep: Representatives, start: datetime, end: datetime, today: date) -> dict:
    vs = (await db.execute(select(Activity_logs).where(
        Activity_logs.user_id == rep.user_id, Activity_logs.type == "doctor_visit",
        Activity_logs.timestamp >= start, Activity_logs.timestamp < end))).scalars().all()
    with_ph = [v for v in vs if v.pharmacy_id]
    ripe = [v for v in with_ph if v.item_id and (today - sig.local_day(v.timestamp)).days >= 30]
    converted = 0
    if ripe:
        base = await sig.Snapshot.load(db, today, 400, {v.pharmacy_id for v in ripe})
        for v in ripe:
            d0 = sig.local_day(v.timestamp)
            if any(p == v.pharmacy_id and pr == v.item_id and d0 <= d <= d0 + timedelta(days=30) for p, pr, d, *_ in base.lines):
                converted += 1
    return {"doctor_visits": len(vs), "with_pharmacy_pct": round(len(with_ph) / len(vs) * 100, 1) if vs else None,
            "conversion_pct": round(converted / len(ripe) * 100, 1) if ripe else None, "ripe_visits": len(ripe),
            "without_result": len(ripe) - converted, "unmeasurable": sum(1 for v in vs if not v.pharmacy_id or not v.item_id)}


@router.get("/rep-options")
async def rep_options(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The reps an alert can be given to (the caller's scope): [{id, name, role}]."""
    scope = await _viewer(db, current_user)
    return [{"id": r.id, "name": r.name, "role": r.role} for r in await _reps_in_scope(db, scope, current_user)]


@router.get("/area-options")
async def area_options(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The areas the page can be filtered by (the caller's scope): [{id, name}]."""
    scope = await _viewer(db, current_user)
    q = select(Areas.id, Areas.name)
    if not scope.unrestricted:
        q = q.where(Areas.id.in_(scope.area_ids or {-1}))
    return [{"id": i, "name": n} for i, n in (await db.execute(q.order_by(Areas.name))).all()]


@router.get("/reps")
async def reps_report(month: Optional[str] = None, rep_id: Optional[int] = None, area_id: Optional[int] = None,
                      db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Per rep: plan adherence, coverage, sales vs target, collected, appointments kept, Double Visit
    score, automatic badges; for medical reps the doctor visits and their conversion."""
    from services.cycle_day import month_adherence

    scope = await _viewer(db, current_user)
    y, m = _month(month)
    start, end = month_bounds(y, m)
    first = date(y, m, 1)
    last = (end - timedelta(seconds=1)).astimezone(sig.BAGHDAD).date()
    today = engine.today_baghdad()
    reps = await _reps_in_scope(db, scope, current_user)
    focus = await _focus(db, rep_id, area_id)
    if rep_id:
        reps = [r for r in reps if r.id == rep_id]
    ach = await month_achievement(db, y, m)
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
    pstart, pend = month_bounds(py, pm)
    net_prev = await net_sales_by_rep(db, pstart, pend)
    s = await engine.settings(db)
    rbase = await sig.Snapshot.load(db, today, int(s["returns_window_days"]) + 5)
    rrates = await sig.returns_rates(db, rbase, today, s)
    out = []
    for r in reps:
        areas = await _areas_for_reps(db, [r.id])
        if not focus.rep(r.id, areas):
            continue
        row = {"representative_id": r.id, "rep_name": r.name, "role": r.role}
        row["adherence"] = (await month_adherence(db, r.id, r.user_id, first, min(last, today)))
        kind = Doctors if r.role == "scientific" else Pharmacies
        accounts = {i for (i,) in (await db.execute(select(kind.id).where(kind.area_id.in_(areas or {-1})))).all()}
        typ = "doctor_visit" if r.role == "scientific" else "pharmacy_visit"
        col = Activity_logs.doctor_id if r.role == "scientific" else Activity_logs.pharmacy_id
        visited = {i for (i,) in (await db.execute(select(col).where(
            Activity_logs.user_id == r.user_id, Activity_logs.type == typ, Activity_logs.timestamp >= start, Activity_logs.timestamp < end))).all() if i}
        visits = (await db.execute(select(func.count(Activity_logs.id)).where(
            Activity_logs.user_id == r.user_id, Activity_logs.type == typ, Activity_logs.timestamp >= start, Activity_logs.timestamp < end))).scalar() or 0
        row["coverage"] = {"accounts": len(accounts), "visited": len(visited & accounts),
                           "pct": round(len(visited & accounts) / len(accounts) * 100, 1) if accounts else None}
        row["visits"] = visits
        a = ach["reps"].get(r.id, {})
        row["net_sales"] = round(a.get("net_sales") or 0)
        row["target_pct"] = a.get("target_pct")
        prev = net_prev.get(r.id, 0.0)
        row["sales_change_pct"] = round((row["net_sales"] - prev) / prev * 100, 1) if prev > 0 else None
        row["collected"] = round((await db.execute(select(func.coalesce(func.sum(Payments.net_received), 0)).where(
            Payments.user_id == r.user_id, (Payments.status.is_(None)) | (Payments.status != "canceled"),
            Payments.created_at >= start, Payments.created_at < end))).scalar() or 0)
        row["appointments"] = await _appointments_kept(db, r, first, last)
        scores = [s for (s,) in (await db.execute(select(Coaching_sessions.overall_pct).where(
            Coaching_sessions.representative_id == r.id, Coaching_sessions.status.in_(DONE_STATUSES),
            Coaching_sessions.session_date >= first.isoformat(), Coaching_sessions.session_date <= last.isoformat()))).all() if s is not None]
        row["dv_score"] = round(sum(scores) / len(scores), 1) if scores else None
        if r.role == "scientific":
            row["medical"] = await _medical(db, r, start, end, today)
        else:
            row["no_result"] = await _no_result(db, r, start, end, int(s["no_result_days"]))
        rr = rrates["reps"].get(r.id)
        row["returns"] = {**rr, "company_rate": rrates["company_rate"]} if rr else None
        out.append(row)
    visit_median = median([x["visits"] for x in out]) if out else 0
    for x in out:
        badges = []
        cov, ch = x["coverage"]["pct"], x["sales_change_pct"]
        if cov is not None and cov >= 80 and ch is not None and ch <= -20:
            badges.append({"tone": "warning", "text": "تغطية عالية بس سحب زبائنه نازل"})
        if x["visits"] > 0 and x["visits"] >= visit_median and x["target_pct"] is not None and x["target_pct"] < 60 and x["role"] != "scientific":
            badges.append({"tone": "warning", "text": "زيارات كثيرة بأثر بيعي قليل"})
        ap = x["appointments"]
        if ap["due"] >= 3 and ap["pct"] is not None and ap["pct"] < 50:
            badges.append({"tone": "critical", "text": "تحصيل متأخر"})
        med = x.get("medical")
        if med and med["with_pharmacy_pct"] is not None and med["with_pharmacy_pct"] < 50:
            badges.append({"tone": "warning", "text": "تقارير بدون صيدلية"})
        nr = x.get("no_result")
        if nr and nr["visits"] >= 5 and nr["pct"] is not None and nr["pct"] >= 60:
            badges.append({"tone": "warning", "text": "زيارات بدون نتيجة"})
        if med and med["ripe_visits"] >= 3 and med["conversion_pct"] is not None and med["conversion_pct"] < 40:
            badges.append({"tone": "warning", "text": "زيارات أطباء بدون سحب"})
        rt = x.get("returns")
        if rt and rt.get("rate") is not None and rt.get("company_rate") and rt["rate"] >= 2 * rt["company_rate"]:
            badges.append({"tone": "warning", "text": "مرتجع عالي"})
        if cov is not None and cov >= 80 and (x["target_pct"] or 0) >= 100:
            badges.append({"tone": "positive", "text": "تغطية وتحقيق ممتازين"})
        x["badges"] = badges
    return {"month": f"{y}-{m:02d}", "reps": out}


@router.get("/summary")
async def summary(month: Optional[str] = None, rep_id: Optional[int] = None, area_id: Optional[int] = None,
                  db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The four pulse cards: plan adherence, net sales vs target, collected, open critical alerts."""
    scope = await _viewer(db, current_user)
    focus = await _focus(db, rep_id, area_id)
    data = await reps_report(month, rep_id, area_id, db, current_user)
    reps = data["reps"]
    planned = sum(r["adherence"].get("planned") or 0 for r in reps)
    kept = sum(min(r["adherence"].get("planned") or 0, (r["adherence"].get("planned_done") or 0) + (r["adherence"].get("backup_done") or 0)) for r in reps)
    y, m = _month(month)
    ach = await month_achievement(db, y, m)
    ids = {r["representative_id"] for r in reps}
    target = sum((v.get("target_amount") or 0) for k, v in ach["reps"].items() if k in ids)
    net = sum(r["net_sales"] for r in reps)
    open_alerts = [a for a in (await db.execute(select(SmartAlerts).where(SmartAlerts.status == "open"))).scalars().all()
                   if (scope.unrestricted or scope.covers(a.area_id, a.rep_id)) and focus.alert(a)]
    crit = [a for a in open_alerts if a.severity == "critical"]
    return {"month": data["month"],
            "adherence_pct": round(kept / planned * 100, 1) if planned else None,
            "net_sales": net, "target": round(target), "target_pct": achievement_pct(net, target),
            "collected": sum(r["collected"] for r in reps), "critical_alerts": len(crit), "open_alerts": len(open_alerts)}


# ---------------------------------------------------------------- doctor-visit KPIs (instruction 8)

@router.get("/doctor-kpis")
async def doctor_kpis_report(month: Optional[str] = None, rep_id: Optional[int] = None, area_id: Optional[int] = None,
                             db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The medical reps' doctor-visit KPIs for the month (services/doctor_kpis.py), within the caller's
    scope and the page's rep / area filter: per rep, the total, objections and presentation."""
    from services import doctor_kpis

    scope = await _viewer(db, current_user)
    y, m = _month(month)
    reps = [r for r in await _reps_in_scope(db, scope, current_user) if r.role in doctor_kpis.MEDICAL_ROLES]
    me = (await db.execute(select(Representatives).where(Representatives.user_id == str(current_user.id)))).scalars().first()
    if me is not None and me.role in doctor_kpis.MEDICAL_ROLES:  # a medical rep compares himself only with his own numbers
        reps = [r for r in reps if r.id == me.id]
    if rep_id:
        reps = [r for r in reps if r.id == rep_id]
    if area_id:
        if not scope.unrestricted and area_id not in (scope.area_ids or set()):
            reps = []
        else:
            from services.area_scope import expand_area_ids

            wanted = await expand_area_ids(db, {area_id})
            reps = [r for r in reps if (await _areas_for_reps(db, [r.id]) or set()) & wanted]
    return await doctor_kpis.compute(db, reps, y, m, engine.today_baghdad(), area_id)


# ---------------------------------------------------------------- returns ranking

@router.get("/returns")
async def returns_ranking(rep_id: Optional[int] = None, area_id: Optional[int] = None,
                          db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The most returning areas, pharmacies and reps (approved returns / sales, last N days)."""
    scope = await _viewer(db, current_user)
    focus = await _focus(db, rep_id, area_id)
    today = engine.today_baghdad()
    s = await engine.settings(db)
    base = await sig.Snapshot.load(db, today, int(s["returns_window_days"]) + 5)
    r = await sig.returns_rates(db, base, today, s)
    names_a = dict((await db.execute(select(Areas.id, Areas.name))).all())
    names_r = dict((await db.execute(select(Representatives.id, Representatives.name))).all())

    def rows(table, name, visible):
        out = [{"id": k, "name": name(k), **v} for k, v in table.items() if visible(k)]
        return sorted(out, key=lambda x: -(x["returns"] or 0))[:10]

    def ph_ok(p):
        ph = base.pharmacies[p]
        return (scope.unrestricted or scope.covers(ph["area_id"], ph["rep_id"])) and focus.pharmacy(ph["area_id"], ph["rep_id"])

    rep_areas = {i: await _areas_for_reps(db, [i]) for i in r["reps"]} if area_id else {}
    return {"window_days": r["window_days"], "company_rate": r["company_rate"],
            "areas": rows(r["areas"], lambda a: names_a.get(a),
                          lambda a: (scope.unrestricted or a in (scope.area_ids or set())) and focus.area(a)),
            "pharmacies": rows(r["pharmacies"], lambda p: base.pharmacies[p]["name"], ph_ok),
            "reps": rows(r["reps"], lambda i: names_r.get(i),
                         lambda i: (scope.unrestricted or i in (scope.rep_ids or [])) and focus.rep(i, rep_areas.get(i, set())))}


# ---------------------------------------------------------------- area x product

@router.get("/area-products")
async def area_products(rep_id: Optional[int] = None, area_id: Optional[int] = None,
                        db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    scope = await _viewer(db, current_user)
    focus = await _focus(db, rep_id, area_id)
    today = engine.today_baghdad()
    s = await engine.settings(db)
    base = await sig.Snapshot.load(db, today, int(2 * s["area_window_days"]) + 5)
    mat = await sig.area_products(db, base, today, s)
    ratio, min_ph, growth = float(s["area_gap_ratio"]), int(s["area_min_pharmacies"]), float(s["area_growth_pct"])
    areas = {a: v for a, v in mat["areas"].items() if (scope.unrestricted or a in (scope.area_ids or set())) and focus.area(a)}
    cells = []
    for (a, p), c in mat["cells"].items():
        if a not in areas:
            continue
        gap = (c["pharmacies"] >= min_ph and mat["products"][p]["reach"] >= 0.10 and c["others_reach"]
               and c["reach"] < ratio * c["others_reach"])
        grew = c["sales_before"] > 0 and c["sales_now"] >= c["sales_before"] * (1 + growth / 100)
        cells.append({"area_id": a, "product_id": p, "buyers": c["buyers"], "pharmacies": c["pharmacies"],
                      "reach_pct": round(c["reach"] * 100, 1),
                      "others_pct": round(c["others_reach"] * 100, 1) if c["others_reach"] is not None else None,
                      "sales_now": c["sales_now"], "sales_before": c["sales_before"], "gap": bool(gap), "growth": bool(grew)})
    return {"window_days": int(s["area_window_days"]),
            "areas": [{"id": a, **v} for a, v in sorted(areas.items(), key=lambda x: x[1]["name"])],
            "products": [{"id": p, "name": v["name"], "reach_pct": round(v["reach"] * 100, 1)}
                         for p, v in sorted(mat["products"].items(), key=lambda x: -x[1]["reach"])],
            "cells": cells}


# ---------------------------------------------------------------- order-screen flags

@router.get("/pharmacy/{pharmacy_id}/flags")
async def flags(pharmacy_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Live warnings for one pharmacy (buys without paying, postpones): the order screens show them."""
    await require_view_any(db, current_user, ("orders", "pharmacy_visits", PAGE))
    ph = await db.get(Pharmacies, pharmacy_id)
    if ph is None:
        raise HTTPException(status_code=404, detail="الصيدلية غير موجودة")
    if not (await get_customer_scope(db, current_user)).covers(ph.area_id, ph.representative_id):
        raise HTTPException(status_code=403, detail="هذا الزبون ليس ضمن زبائنك")
    return {"pharmacy_id": pharmacy_id, "flags": await engine.pharmacy_flags(db, pharmacy_id)}


# ---------------------------------------------------------------- alert -> daily plan

class TaskIn(BaseModel):
    rep_id: Optional[int] = None
    day: Optional[date] = Field(None, alias="date")
    note: Optional[str] = Field(None, max_length=300)  # the sender's optional note to the rep

    model_config = {"populate_by_name": True}


def _next_working_day(d: date) -> date:
    n = d + timedelta(days=1)
    return n + timedelta(days=1) if n.weekday() == 4 else n  # Friday off


@router.post("/alerts/{alert_id}/task")
async def make_task(alert_id: int, data: TaskIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Put the alert into a rep's daily plan as a required call (reason "alert"); it closes by itself
    when the call is done, and comes back if the day passes and the cause still holds."""
    from services.cycle_day import day_started

    scope = await _viewer(db, current_user)
    role = await resolve_user_role(db, current_user)
    if role not in (None, "admin") and not await has_permission(db, role, PAGE, "add"):
        raise HTTPException(status_code=403, detail="ما عندك صلاحية تحويل التنبيه لمهمة")
    a = await db.get(SmartAlerts, alert_id)
    if a is None or not (scope.unrestricted or scope.covers(a.area_id, a.rep_id)):
        raise HTTPException(status_code=404, detail="التنبيه غير موجود")
    if a.status == "closed":
        raise HTTPException(status_code=400, detail="التنبيه مسكّر")
    if a.subject_type == "rep":
        raise HTTPException(status_code=400, detail="هذا تنبيه مراجعة زيارات، افتح الزيارات من صفحة زيارات الأطباء")
    if a.subject_type == "area":
        raise HTTPException(status_code=400, detail="تنبيه المنطقة ما يصير مهمة — حوّل صيدلياته وحدة وحدة من القائمة")
    if a.severity == "positive":
        raise HTTPException(status_code=400, detail="هذا تنبيه إيجابي، ما يحتاج مهمة")
    rep = await db.get(Representatives, data.rep_id or a.rep_id or -1)
    if rep is None:
        raise HTTPException(status_code=400, detail="اختار المندوب")
    day = data.day or _next_working_day(engine.today_baghdad())
    if day < engine.today_baghdad():
        raise HTTPException(status_code=400, detail="التاريخ فات")
    d = json.loads(a.data or "{}")
    memo = (data.note or "").strip()
    text = (f"ملاحظة: {memo} — " if memo else "") + a.reading
    if rep.role == "scientific" and a.kind == "doctor_gap":
        kind, customer, shift = "doctor", a.subject_id, "morning"
    elif a.kind == "doctor_gap":
        kind, customer, shift = "pharmacy", int(d.get("pharmacy_id")), "day"
    elif a.subject_type == "pharmacy":
        kind, customer, shift = "pharmacy", a.subject_id, "day"
    else:
        kind, customer, shift = "doctor", a.subject_id, "morning"
    existing = (await db.execute(select(Cycle_day_items).where(
        Cycle_day_items.representative_id == rep.id, Cycle_day_items.plan_date == day.isoformat(),
        Cycle_day_items.kind == kind, Cycle_day_items.customer_id == customer))).scalar()
    if existing is not None:
        tags = [t for t in (existing.tags or "").split(",") if t]
        if "alert" not in tags:
            existing.tags = ",".join(tags + ["alert"])
        existing.note = ((existing.note + " — " if existing.note else "") + text)[:800]
        item = existing
    else:
        started = await day_started(db, rep.id, rep.user_id, day)
        order = (await db.execute(select(func.max(Cycle_day_items.sort_order)).where(
            Cycle_day_items.representative_id == rep.id, Cycle_day_items.plan_date == day.isoformat()))).scalar() or 0
        item = Cycle_day_items(
            representative_id=rep.id, plan_date=day.isoformat(), kind=kind, customer_id=customer, shift=shift,
            reason="alert", tags="alert", note=text[:800], planned=started is None, backup=False, status="open",
            amount=d.get("remaining") if a.kind in ("postponing", "buying_not_paying") else None,
            need_by=d.get("need_by"), sort_order=order + 1, added_by=str(current_user.id), added_at=datetime.now(timezone.utc))
        db.add(item)
    await db.flush()
    a.status, a.task_item_id, a.task_date, a.rep_id = "tasked", item.id, day.isoformat(), rep.id
    if rep.user_id:  # the rep hears of it in the bell; order_id carries the plan day as YYYYMMDD
        from models.order_deliveries import OrderEvents

        model = Doctors if kind == "doctor" else Pharmacies
        who = (await db.execute(select(model.name).where(model.id == customer))).scalar() or ""
        lines = [f"Task جديد{' من ' + current_user.name if current_user.name else ''}: زيارة {who} يوم {day.isoformat()}",
                 a.reading[:200]]
        if memo:
            lines.append(f"ملاحظة: {memo}")
        db.add(OrderEvents(target_user_id=str(rep.user_id), kind="alert_task", order_id=int(day.strftime("%Y%m%d")),
                           pharmacy_id=customer if kind == "pharmacy" else None, pharmacy_name=who, message=chr(10).join(lines)))
    await db.commit()
    return {"alert_id": a.id, "task_item_id": item.id, "date": day.isoformat(), "rep_id": rep.id, "rep_name": rep.name,
            "planned": bool(item.planned)}


# ---------------------------------------------------------------- job & settings

@router.post("/refresh")
async def refresh(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await require_admin(db, current_user)
    counts = await engine.run_job_db(db, force=True)
    return {"counts": counts}


@router.post("/digest")
async def digest_now(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """(admin) Send the weekly digest now, whatever the day."""
    await require_admin(db, current_user)
    await engine.ensure_tables(db)
    return {"sent": await engine.send_weekly_digest(db, force=True)}


@router.get("/settings")
async def get_report_settings(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _viewer(db, current_user)
    return await engine.settings(db)


@router.put("/settings")
async def put_report_settings(values: Dict[str, float], db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The admin, or a role given «تعديل» (can_edit) on the reports page, changes the settings."""
    await _viewer(db, current_user)
    role = await resolve_user_role(db, current_user)
    if role not in (None, "admin") and not await has_permission(db, role, PAGE, "edit"):
        raise HTTPException(status_code=403, detail="ما عندك صلاحية تعديل إعدادات التقارير")
    for k, v in values.items():
        if k not in engine.DEFAULTS:
            raise HTTPException(status_code=400, detail=f"إعداد غير معروف: {k}")
        if v is None or v < 0:
            raise HTTPException(status_code=400, detail=f"قيمة غير صالحة: {k}")
        row = await db.get(ReportSettings, k)
        if row is None:
            db.add(ReportSettings(key=k, value=v))
        else:
            row.value = v
    await db.commit()
    return await engine.settings(db)
