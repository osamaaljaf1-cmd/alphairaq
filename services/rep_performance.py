"""The rep performance report («أداء المندوب», Smart Reports): one rep, one period, 11 sections.

Every figure is read through the function the existing screen uses, so the report and the screen agree:
  plan / days  -> services/cycle_day (item_state, adherence, month_adherence, fieldwork)
  attendance   -> services/leave_days
  integrity    -> services/visit_integrity.visit_flags (rules start RULES_FROM, radius & burst from settings)
  collection   -> payments + routers/reports._appointments_kept (the evaluation's figure)
  owed         -> the /debts rep filter scope (area_scope.get_rep_scope + get_scoped_pharmacy_names)
  sales        -> services/metrics.scope_figures + coaching_insights.month_achievement (the Target page)
  coverage     -> cycle_plan.territory_accounts + customer_classification.classify + required_per_month
  score        -> services/rep_scorecard.compute_month / closed_rows (untouched by the 4 proposed items)
Spec: docs/superpowers/specs/2026-12-29-rep-performance-report-design.md."""
from __future__ import annotations

from collections import Counter
from types import SimpleNamespace
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Set, Tuple

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.areas import Areas
from models.collection_appointment_dismissals import CollectionAppointmentDismissals
from models.collection_appointments import CollectionAppointments
from models.cycle import Cycle_day_items, Cycle_days, Cycle_week_days, Cycle_weeks
from models.debts import Debts
from models.orders import Orders
from models.payments import Payments
from models.pharmacies import Pharmacies
from models.products import Products
from models.representatives import Representatives
from models.shelf import Shelf_counts
from models.user_assignments import User_assignments
from schemas.auth import UserResponse

BAGHDAD = timezone(timedelta(hours=3))
FRIDAY = 4
MAX_DAYS = 62
REP_ROLES = ("rep", "sales", "scientific")
SECTIONS = ("plan", "attendance", "time", "integrity", "collection", "owed", "sales", "followup", "coverage", "score", "days")
SECTION_LABELS = {
    "plan": "السايكل بلان", "attendance": "الدوام والإجازات", "time": "مدة العمل", "integrity": "النزاهة",
    "collection": "الاستحصال", "owed": "الباقي عليه", "sales": "المبيعات", "followup": "المتابعة",
    "coverage": "التصنيف والتغطية", "score": "التقييم", "days": "يوم بيوم",
}
GAP_S = 180  # a visit 3 minutes or less after the previous one
LATE_HOUR = 22  # a visit at 10 at night or later
EARLY_START_S = 2 * 3600  # «بدأ اليوم» this long or more before the first visit


# ---------------------------------------------------------------- pure helpers (tests/test_rep_performance_*.py)

def today_baghdad() -> date:
    return datetime.now(BAGHDAD).date()


def day_start_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=BAGHDAD).astimezone(timezone.utc)


def local_dt(ts) -> Optional[datetime]:
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(BAGHDAD)


def parse_period(kind: str, from_: Optional[str], to: Optional[str], today: date) -> Tuple[date, date]:
    """day / week (Saturday..Friday) / month / range; a missing date means today."""
    def d(v: Optional[str]) -> date:
        if not v:
            return today
        try:
            return date.fromisoformat(v)
        except ValueError:
            raise HTTPException(status_code=422, detail="التاريخ بصيغة YYYY-MM-DD")

    anchor = d(from_)
    if kind == "day":
        return anchor, anchor
    if kind == "week":
        first = anchor - timedelta(days=(anchor.weekday() - 5) % 7)  # back to Saturday
        return first, first + timedelta(days=6)
    if kind == "month":
        first = anchor.replace(day=1)
        nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
        return first, nxt - timedelta(days=1)
    if kind == "range":
        first, last = anchor, d(to)
        if last < first:
            raise HTTPException(status_code=422, detail="تاريخ النهاية قبل البداية")
        if (last - first).days + 1 > MAX_DAYS:
            raise HTTPException(status_code=422, detail=f"الفترة أطول من {MAX_DAYS} يوم")
        return first, last
    raise HTTPException(status_code=422, detail="نوع الفترة: يوم أو أسبوع أو شهر أو من تاريخ لتاريخ")


def span(first: date, last: date) -> List[date]:
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def day_kinds(first: date, last: date, holidays: Dict[date, str], leave: Iterable[date]) -> Dict[date, str]:
    """work / friday / holiday / leave per day (leave wins over a holiday, as services/leave_days does)."""
    leave = set(leave)
    out = {}
    for d in span(first, last):
        if d in leave:
            out[d] = "leave"
        elif d.weekday() == FRIDAY:
            out[d] = "friday"
        elif d in holidays:
            out[d] = "holiday"
        else:
            out[d] = "work"
    return out


def due_once(rows: Iterable[Tuple[object, float]]) -> float:
    """A customer who did not pay is carried to the next day: count him once, at the largest amount."""
    best: Dict[object, float] = {}
    for key, amount in rows:
        best[key] = max(best.get(key, 0.0), float(amount or 0))
    return round(sum(best.values()), 2)


def pct(part: float, whole: float) -> Optional[float]:
    return round(part / whole * 100, 1) if whole else None


def status_of(value: Optional[float], green: float = 80.0, yellow: float = 65.0) -> str:
    if value is None:
        return "none"
    return "green" if value >= green else "yellow" if value >= yellow else "red"


def visit_time_flags(times: List[datetime]) -> List[Set[str]]:
    """Per visit (in time order): «gap» = 3 minutes or less after the previous one, «late» = 22:00 or later."""
    out = []
    prev = None
    for t in times:
        f = set()
        lt = local_dt(t)
        if prev is not None and (t - prev).total_seconds() <= GAP_S:
            f.add("gap")
        if lt is not None and lt.hour >= LATE_HOUR:
            f.add("late")
        out.append(f)
        prev = t
    return out


def weighted(items: Dict[str, Optional[float]], weights: Dict[str, float]) -> Optional[float]:
    present = [(v, weights[k]) for k, v in items.items() if v is not None and weights.get(k, 0) > 0]
    w = sum(x for _, x in present)
    return round(sum(min(100.0, v) * x for v, x in present) / w, 1) if w else None


# ---------------------------------------------------------------- who may see whom

async def caller_role(db: AsyncSession, user: UserResponse) -> Optional[str]:
    from services.permission_check import resolve_user_role

    return await resolve_user_role(db, user)


async def visible_rep_ids(db: AsyncSession, user: UserResponse) -> Optional[Set[int]]:
    """None = every rep. admin / «rep_performance_all» -> all; manager -> his assigned reps (none -> nobody);
    a rep -> himself; any other role -> nobody."""
    from services.feature_permissions import has_feature

    role = await caller_role(db, user)
    if role == "admin" or await has_feature(db, role or "", "rep_performance_all"):
        return None
    me = (await db.execute(select(Representatives).where(Representatives.user_id == user.id))).scalars().first()
    if role in REP_ROLES:
        return {me.id} if me else set()
    if role == "manager" and me is not None:
        return set((await db.execute(select(User_assignments.assigned_rep_id).where(
            User_assignments.manager_rep_id == me.id, User_assignments.assignment_type == "manager"))).scalars().all())
    return set()


async def require_view(db: AsyncSession, user: UserResponse) -> str:
    from services.feature_permissions import has_feature

    role = await caller_role(db, user) or ""
    if not await has_feature(db, role, "rep_performance_view"):
        raise HTTPException(status_code=403, detail="ما عندك صلاحية")
    return role


async def require_rep(db: AsyncSession, user: UserResponse, rep_id: int) -> Representatives:
    allowed = await visible_rep_ids(db, user)
    if allowed is not None and rep_id not in allowed:
        raise HTTPException(status_code=403, detail="هذا المندوب خارج صلاحياتك")
    rep = await db.get(Representatives, rep_id)
    if rep is None or rep.role not in REP_ROLES:
        raise HTTPException(status_code=404, detail="المندوب غير موجود")
    return rep


async def rep_list(db: AsyncSession, user: UserResponse) -> List[dict]:
    allowed = await visible_rep_ids(db, user)
    q = select(Representatives.id, Representatives.name, Representatives.role).where(Representatives.role.in_(REP_ROLES))
    if allowed is not None:
        q = q.where(Representatives.id.in_(list(allowed) or [-1]))
    return [{"id": i, "name": n, "role": r} for i, n, r in (await db.execute(q.order_by(Representatives.name))).all()]


# ---------------------------------------------------------------- reading the period once

def keep_loaded(db: AsyncSession) -> None:
    """The report only reads, but a shared function may commit once (a first-run table or default rows:
    rep_scorecard.ensure_tables, coaching options). A commit expires every row already read, and reading an
    expired attribute from async code fails (MissingGreenlet). This request's session keeps them."""
    db.sync_session.expire_on_commit = False


class Period:
    """Everything the sections share, read once."""

    def __init__(self, rep: Representatives, first: date, last: date, today: date):
        # a plain copy: a commit inside a shared function (settings, scorecard) expires the ORM row, and reading
        # an expired attribute from async code fails (MissingGreenlet)
        self.rep = SimpleNamespace(id=rep.id, name=rep.name, role=rep.role, user_id=rep.user_id)
        self.first, self.last, self.today = first, last, today
        self.upto = min(last, today)  # the part of the period that has happened
        self.start, self.end = day_start_utc(first), day_start_utc(last + timedelta(days=1))

    async def load(self, db: AsyncSession) -> "Period":
        from services.cycle_day import fieldwork, pharmacy_keys
        from services.cycle_plan import get_settings as cycle_settings
        from services.leave_days import holidays_between, leave_days_of
        from services.rep_scorecard import company_settings, settings_for

        rep = self.rep
        self.holidays = await holidays_between(db, self.first, self.last)
        self.leave = await leave_days_of(db, rep.id, self.first, self.last)
        self.kinds = day_kinds(self.first, self.last, self.holidays, self.leave)
        self.settings = (await settings_for(db, [rep.id])).get(rep.id) or await company_settings(db)
        self.cycle = await cycle_settings(db)
        self.items = list((await db.execute(select(Cycle_day_items).where(
            Cycle_day_items.representative_id == rep.id, Cycle_day_items.plan_date >= self.first.isoformat(),
            Cycle_day_items.plan_date <= self.last.isoformat()).order_by(Cycle_day_items.plan_date, Cycle_day_items.sort_order))).scalars().all())
        self.visits, self.paid = await fieldwork(db, rep.user_id, self.first, self.last)
        logs = (await db.execute(select(Activity_logs).where(
            Activity_logs.user_id == rep.user_id, Activity_logs.type.in_(("pharmacy_visit", "doctor_visit")),
            Activity_logs.timestamp >= self.start, Activity_logs.timestamp < self.end).order_by(Activity_logs.timestamp, Activity_logs.id))).scalars().all()
        self.logs = list(logs)
        ph_ids = {i.customer_id for i in self.items if i.kind == "pharmacy"} | {l.pharmacy_id for l in self.logs if l.pharmacy_id}
        self.keys = await pharmacy_keys(db, ph_ids)
        self.ph = {i: (n, a) for i, n, a in (await db.execute(select(Pharmacies.id, Pharmacies.name, Pharmacies.area_id).where(
            Pharmacies.id.in_(list(ph_ids) or [-1])))).all()}
        self.payments = list((await db.execute(select(Payments).where(
            Payments.user_id == rep.user_id, Payments.created_at >= self.start, Payments.created_at < self.end))).scalars().all())
        self.payments = [p for p in self.payments if p.status != "canceled"]
        self.started = {date.fromisoformat(d): local_dt(s) for d, s in (await db.execute(select(Cycle_days.plan_date, Cycle_days.started_at).where(
            Cycle_days.representative_id == rep.id, Cycle_days.plan_date >= self.first.isoformat(),
            Cycle_days.plan_date <= self.last.isoformat(), Cycle_days.started_at.isnot(None)))).all()}
        self.week_area = {date.fromisoformat(d): a for d, a in (await db.execute(select(Cycle_week_days.plan_date, Cycle_week_days.area_id).join(
            Cycle_weeks, Cycle_weeks.id == Cycle_week_days.week_id).where(
            Cycle_weeks.representative_id == rep.id, Cycle_week_days.plan_date >= self.first.isoformat(),
            Cycle_week_days.plan_date <= self.last.isoformat()))).all()}
        from routers.coaching import _rep_area_groups

        self.groups = await _rep_area_groups(db, rep.id)
        self.area_names = dict((await db.execute(select(Areas.id, Areas.name).where(
            Areas.id.in_({a for g in self.groups for a in g["area_ids"]} | set(self.week_area.values()) or {-1})))).all())
        return self

    # helpers over the loaded rows
    def logs_on(self, d: date) -> List[Activity_logs]:
        return [l for l in self.logs if local_dt(l.timestamp).date() == d]

    def paid_on(self, d: date, pid: Optional[int]) -> float:
        return sum(self.paid.get((d, k), 0.0) for k in self.keys.get(pid, [])) if pid else 0.0

    def group_of(self, area_id: Optional[int]) -> Optional[int]:
        for g in self.groups:
            if area_id in g["area_ids"]:
                return g["id"]
        return None

    def plan_group(self, d: date) -> Optional[int]:
        a = self.week_area.get(d)
        return self.group_of(a) if a is not None else None

    def worked_days(self) -> List[date]:
        return sorted({local_dt(l.timestamp).date() for l in self.logs})


def _day_plan_rows(p: Period, d: date) -> Tuple[List[dict], List[dict]]:
    """The day's plan rows and unplanned visits exactly as the day screen builds them (cycle_day._day_out)."""
    from services.cycle_day import item_state

    rows = []
    in_plan = set()
    for i in p.items:
        if i.plan_date != d.isoformat():
            continue
        in_plan.add((i.kind, i.customer_id))
        st = item_state(i, d, p.visits, p.paid, p.keys)
        rows.append({"planned": True, "backup": bool(i.backup), "status": "done" if st["done"] else i.status,
                     "reason": i.reason, "amount": i.amount, "kind": i.kind, "customer_id": i.customer_id,
                     "collected": st["collected"]})
    extra = [{"planned": False, "backup": False, "status": "done", "kind": k, "customer_id": cid}
             for (day, k, cid) in p.visits if day == d and (k, cid) not in in_plan]
    return rows, extra


# ---------------------------------------------------------------- sections

async def sec_plan(db: AsyncSession, p: Period) -> dict:
    from services.cycle_day import adherence, month_adherence

    adh = await month_adherence(db, p.rep.id, p.rep.user_id, p.first, p.upto) if p.first <= p.upto else adherence([])
    unplanned = 0
    out_of_plan_days = []
    for d in span(p.first, p.upto) if p.first <= p.upto else []:
        if p.kinds[d] != "work":  # Friday, holiday, leave: out of adherence (as month_adherence)
            continue
        rows, extra = _day_plan_rows(p, d)
        unplanned += len(extra)
        day_stats = adherence(rows + extra)
        if day_stats["adherence_pct"] is not None and day_stats["adherence_pct"] < 50:
            out_of_plan_days.append(d.isoformat())
    from services.cycle_plan import territory_accounts

    pharmacies, _ = await territory_accounts(db, {a for g in p.groups for a in g["area_ids"]})
    visited_ids = {l.pharmacy_id for l in p.logs if l.pharmacy_id}
    accounts = len(pharmacies)
    reached = sum(1 for pid, _, _ in pharmacies if pid in visited_ids)
    value = adh["adherence_pct"]
    return {"value": value, "unit": "%", "status": status_of(value, p.settings["green_min"], p.settings["yellow_min"]),
            "data": {"planned": adh["planned"], "kept": min(adh["planned"], adh["planned_done"] + adh["backup_done"]),
                     "planned_done": adh["planned_done"], "backup_done": adh["backup_done"], "unplanned": unplanned,
                     "accounts": accounts, "accounts_visited": reached, "low_days": out_of_plan_days,
                     "visits": len(p.logs)}}


async def sec_attendance(db: AsyncSession, p: Period) -> dict:
    worked = set(p.worked_days())
    past = [d for d in span(p.first, p.upto)] if p.first <= p.upto else []
    expected = [d for d in span(p.first, p.last) if p.kinds[d] == "work"]
    expected_past = [d for d in past if p.kinds[d] == "work"]
    absent = [d for d in expected_past if d not in worked and d < p.today]
    leave_days = sorted(d for d in p.leave)
    st = "green" if not absent else "yellow" if len(absent) == 1 else "red"
    return {"value": len(worked), "unit": "يوم", "status": st if expected_past else "none",
            "data": {"leave_days": len(leave_days), "leave_dates": [d.isoformat() for d in leave_days],
                     "holidays": [{"date": d.isoformat(), "name": n} for d, n in sorted(p.holidays.items())],
                     "expected_days": len(expected), "expected_so_far": len(expected_past), "worked_days": len(worked),
                     "absent_days": len(absent), "absent_dates": [d.isoformat() for d in absent]}}


def _day_times(p: Period) -> Dict[date, Tuple[datetime, datetime]]:
    out: Dict[date, list] = {}
    for l in p.logs:
        t = local_dt(l.timestamp)
        out.setdefault(t.date(), []).append(t)
    return {d: (min(ts), max(ts)) for d, ts in out.items()}


async def sec_time(db: AsyncSession, p: Period) -> dict:
    times = _day_times(p)
    hours = [(b - a).total_seconds() / 3600 for a, b in times.values()]
    starts = [p.started[d] for d in times if d in p.started]
    early = [d for d, (a, _) in times.items() if d in p.started and (a - p.started[d]).total_seconds() >= EARLY_START_S]
    mean_h = round(sum(hours) / len(hours), 2) if hours else None
    mean_start = None
    if starts:
        mins = sum(s.hour * 60 + s.minute for s in starts) / len(starts)
        mean_start = f"{int(mins // 60):02d}:{int(mins % 60):02d}"
    market = float(p.settings.get("market_hours") or 6)
    ratio = pct(mean_h, market) if mean_h is not None else None
    return {"value": mean_h, "unit": "ساعة", "status": status_of(ratio),
            "data": {"mean_hours": mean_h, "market_hours": market, "mean_start": mean_start, "started_days": len(starts),
                     "early_start_days": len(early), "early_start_dates": sorted(d.isoformat() for d in early)}}


async def _integrity_rows(db: AsyncSession, p: Period) -> Tuple[List[dict], int]:
    """visit_flags rows (from RULES_FROM on) + the count of the period's visits before the rules started."""
    from services import visit_integrity as vi

    if getattr(p, "_integrity", None) is None:
        rows = await vi.visit_flags(db, p.start, p.end, [p.rep.user_id])
        pre = sum(1 for l in p.logs if local_dt(l.timestamp) < vi.RULES_FROM)
        p._integrity = (rows, pre)
    return p._integrity


async def sec_integrity(db: AsyncSession, p: Period) -> dict:
    rows, pre = await _integrity_rows(db, p)
    flags = visit_time_flags([l.timestamp if l.timestamp.tzinfo else l.timestamp.replace(tzinfo=timezone.utc) for l in p.logs])
    counted = {i for (i,) in (await db.execute(select(Shelf_counts.activity_log_id).where(
        Shelf_counts.activity_log_id.in_([l.id for l in p.logs] or [-1])).distinct())).all()}
    collection_logs = [l for l in p.logs if l.type == "pharmacy_visit" and l.visit_type == "debt_follow_up"]
    no_money = [l for l in collection_logs if p.paid_on(local_dt(l.timestamp).date(), l.pharmacy_id) <= 0]
    trusted = sum(1 for r in rows if not r["flags"])
    value = pct(trusted, len(rows))
    ph_logs = [l for l in p.logs if l.type == "pharmacy_visit"]
    return {"value": value, "unit": "%", "status": status_of(value, p.settings["green_min"], p.settings["yellow_min"]),
            "data": {"checked": len(rows), "trusted": trusted, "pre_rules_visits": pre, "radius_m": float(p.settings["gps_radius_m"]),
                     "out_of_range": sum(1 for r in rows if "out_of_range" in r["flags"]),
                     "no_location": sum(1 for r in rows if "no_location" in r["flags"]),
                     "burst": sum(1 for r in rows if "burst" in r["flags"]),
                     "burst_rule": {"count": int(p.settings.get("burst_count") or 3), "window_s": float(p.settings.get("burst_window_s") or 300)},
                     "gap_3min": sum(1 for f in flags if "gap" in f), "after_10pm": sum(1 for f in flags if "late" in f),
                     "collection_visits": len(collection_logs), "collection_no_money": len(no_money),
                     "shelf_visits": sum(1 for l in ph_logs if l.id in counted), "pharmacy_visits": len(ph_logs),
                     "distances": [{"log_id": r["id"], "distance_m": r["distance_m"]} for r in rows if r["distance_m"] is not None][:400]}}


async def _appointments(db: AsyncSession, p: Period) -> dict:
    from routers.reports import _appointments_kept

    return await _appointments_kept(db, p.rep, p.first, p.last)


async def sec_collection(db: AsyncSession, p: Period) -> dict:
    due_rows = [(i.customer_id, i.amount or 0) for i in p.items
                if i.reason == "collection" and i.status != "postponed" and p.kinds.get(date.fromisoformat(i.plan_date)) != "leave"]
    due = due_once(due_rows)
    collected = round(sum(float(x.net_received or 0) for x in p.payments), 2)
    discount = round(sum(float(x.discount or 0) for x in p.payments), 2)
    returns = round(sum(float(x.returns_amount or 0) for x in p.payments), 2)
    appts = await _appointments(db, p)
    value = pct(collected, due) if due else None
    return {"value": collected, "unit": "د.ع", "status": status_of(value),
            "data": {"collected": collected, "due": due, "collected_pct": value, "discount": discount,
                     "returns_used": returns, "payments": len(p.payments),
                     "appointments_due": appts["due"], "appointments_kept": appts["kept"], "appointments_pct": appts["pct"]}}


async def sec_owed(db: AsyncSession, p: Period) -> dict:
    from services.area_scope import get_rep_scope, get_scoped_pharmacy_names
    from services.customer_names import normalize_name

    names = await get_scoped_pharmacy_names(db, await get_rep_scope(db, p.rep.id))
    credit = int(p.cycle.get("credit_days") or 30)
    cutoff = p.today - timedelta(days=credit)
    total = overdue = 0.0
    debtors: Dict[str, float] = {}
    unpaid = 0
    for name, rem, status, inv_date in (await db.execute(select(Debts.customer_name, Debts.remaining_amount, Debts.status, Debts.invoice_date))).all():
        if names is not None and normalize_name(name) not in names:
            continue
        r = float(rem or 0)
        total += r
        if status != "paid":
            unpaid += 1
        if r > 0.005:
            debtors[name] = debtors.get(name, 0.0) + r
            d = _as_date(inv_date)
            if d is not None and d < cutoff:
                overdue += r
    share = pct(overdue, total) if total > 0 else None
    st = "none" if share is None else "green" if share < 30 else "yellow" if share < 50 else "red"
    top = sorted(debtors.items(), key=lambda kv: -kv[1])[:5]
    return {"value": round(total, 2), "unit": "د.ع", "status": st,
            "data": {"total": round(total, 2), "overdue": round(overdue, 2), "overdue_pct": share, "credit_days": credit,
                     "debtors": sum(1 for v in debtors.values() if v > 0.005), "unpaid_invoices": unpaid,
                     "top": [{"name": n, "amount": round(v, 2)} for n, v in top]}}


def _as_date(v) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


async def sec_sales(db: AsyncSession, p: Period) -> dict:
    from services import metrics
    from services.coaching_insights import month_achievement
    from services.leave_days import rep_working_days

    fig = await metrics.scope_figures(db, p.start, p.end, [p.rep.id])
    # the target of each month the period touches, pro-rated by the rep's working days of that month in the
    # period (a week across 31-12 / 01-01 takes a share of both); focus products: the month of the last day so far
    ref = p.upto
    ach = await month_achievement(db, ref.year, ref.month)
    month_target = ach["reps"].get(p.rep.id, {}).get("target_amount")
    target, whole_month, m_first = None, False, p.first.replace(day=1)
    while m_first <= p.last:
        m_last = date(m_first.year + (m_first.month == 12), m_first.month % 12 + 1, 1) - timedelta(days=1)
        a = ach if (m_first.year, m_first.month) == (ref.year, ref.month) else await month_achievement(db, m_first.year, m_first.month)
        t = a["reps"].get(p.rep.id, {}).get("target_amount")
        if t:
            if p.first <= m_first and p.last >= m_last:
                share, whole_month = float(t), p.first == m_first and p.last == m_last
            else:
                month_days = await rep_working_days(db, p.rep.id, m_first, m_last)
                period_days = await rep_working_days(db, p.rep.id, max(p.first, m_first), min(p.last, m_last))
                share = float(t) * period_days / month_days if month_days else 0.0
            target = (target or 0.0) + share
        m_first = m_last + timedelta(days=1)
    target = round(target, 2) if target else None
    returns_by_product: Dict[int, float] = {}
    users = {p.rep.user_id}
    from models.returns import Returns

    for _rid, pid, _q, value in await metrics.returns_rows(db, p.start, p.end, [Returns.user_id.in_(list(users))]):
        if pid is not None:
            returns_by_product[pid] = returns_by_product.get(pid, 0.0) + value
    pids = set(returns_by_product) | set(ach["qty_targets"].get(p.rep.id, {}))
    names = dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_(pids or {-1})))).all())
    top_return = max(returns_by_product.items(), key=lambda kv: kv[1]) if returns_by_product else None
    ret_pct = pct(fig["returns_total"], fig["gross"]) if fig["gross"] else None
    value = pct(fig["net"], target) if target else None
    return {"value": round(fig["net"], 2), "unit": "د.ع", "status": status_of(value),
            "data": {"gross": round(fig["gross"], 2), "returns": round(fig["returns_total"], 2), "returns_pct": ret_pct,
                     "net": round(fig["net"], 2), "target": target, "month_target": month_target, "target_prorated": not whole_month,
                     "target_pct": value, "orders": fig["sales_count"], "orders_entered": fig["entered_count"],
                     "top_return_product": {"name": names.get(top_return[0]), "value": round(top_return[1], 2)} if top_return else None,
                     "focus": [{"name": names.get(pid), "target_qty": q, "pct": ach["products"].get(pid, {}).get(p.rep.id)}
                               for pid, q in ach["qty_targets"].get(p.rep.id, {}).items()]}}


async def sec_followup(db: AsyncSession, p: Period) -> dict:
    appts = await _appointments(db, p)
    collection_logs = [l for l in p.logs if l.type == "pharmacy_visit" and l.visit_type == "debt_follow_up"]
    with_date = {lid for (lid,) in (await db.execute(select(CollectionAppointments.log_id).where(
        CollectionAppointments.log_id.in_([l.id for l in collection_logs] or [-1])).distinct())).all()}
    with_date |= {l.id for l in collection_logs if l.collection_date}
    from models.visit_outcomes import VisitOutcomes
    from services.visit_outcomes import ensure_tables as ensure_outcomes

    await ensure_outcomes(db)  # the outcomes table appears on first use (never a rollback: it expires what's read)
    with_date |= {lid for (lid,) in (await db.execute(select(VisitOutcomes.log_id).where(
        VisitOutcomes.log_id.in_([l.id for l in collection_logs] or [-1]), VisitOutcomes.outcome == "payment_promise"))).all()}
    productive = [l for l in collection_logs if l.id in with_date or p.paid_on(local_dt(l.timestamp).date(), l.pharmacy_id) > 0]
    # planned customers not visited (past days only, leave days out)
    missed = []
    for i in p.items:
        d = date.fromisoformat(i.plan_date)
        if d > p.upto or d >= p.today or p.kinds.get(d) != "work" or i.backup or i.status in ("postponed", "skipped"):
            continue
        from services.cycle_day import item_state

        if not item_state(i, d, p.visits, p.paid, p.keys)["done"]:
            missed.append(i)
    missed_names = sorted({(p.ph.get(i.customer_id) or (None,))[0] or f"#{i.customer_id}" for i in missed if i.kind == "pharmacy"})
    caught = await _overdue_caught(db, p)
    # closing of payment appointments: kept, or closed by accounting (dismissed)
    dismissed = await _dismissed_in(db, p)
    return {"value": appts["pct"], "unit": "%", "status": status_of(appts["pct"]),
            "data": {"appointments_due": appts["due"], "appointments_kept": appts["kept"], "appointments_dismissed": dismissed,
                     "collection_visits": len(collection_logs), "collection_productive": len(productive),
                     "planned_not_visited": len(missed), "planned_not_visited_names": missed_names[:30],
                     "overdue_ab": caught["overdue"], "overdue_ab_caught": caught["caught"]}}


async def _dismissed_in(db: AsyncSession, p: Period) -> int:
    from routers.collections import ensure_appointments_table

    await ensure_appointments_table(db)
    logs = [lid for (lid,) in (await db.execute(select(Activity_logs.id).where(
        Activity_logs.user_id == p.rep.user_id, Activity_logs.visit_type == "debt_follow_up"))).all()]
    return int((await db.execute(select(func.count()).select_from(CollectionAppointmentDismissals).where(
        CollectionAppointmentDismissals.log_id.in_(logs or [-1]), CollectionAppointmentDismissals.collection_date >= p.first,
        CollectionAppointmentDismissals.collection_date <= p.last))).scalar() or 0)


async def _classes(db: AsyncSession, p: Period) -> Tuple[list, Dict[int, str]]:
    from services.customer_classification import classify, pharmacy_auto
    from services.cycle_plan import territory_accounts

    if getattr(p, "_classes", None) is None:
        pharmacies, _ = await territory_accounts(db, {a for g in p.groups for a in g["area_ids"]})
        credit = int(p.cycle["credit_days"])
        auto = await pharmacy_auto(db, p.today, credit)
        cls = await classify(db, "pharmacy", [x[0] for x in pharmacies], p.today, credit, auto) if pharmacies else {}
        p._classes = (pharmacies, {pid: c["tier"] for pid, c in cls.items()})
    return p._classes


async def _overdue_caught(db: AsyncSession, p: Period) -> dict:
    """A / B accounts overdue for a visit when the period began (cycle_plan's interval rule), and how many
    of them he then visited within the period."""
    from services.cycle_plan import required_per_month

    pharmacies, tiers = await _classes(db, p)
    ab = [pid for pid, _, _ in pharmacies if tiers.get(pid) in ("A", "B")]
    last_before = dict((await db.execute(select(Activity_logs.pharmacy_id, func.max(Activity_logs.timestamp)).where(
        Activity_logs.user_id == p.rep.user_id, Activity_logs.type == "pharmacy_visit",
        Activity_logs.pharmacy_id.in_(ab or [-1]), Activity_logs.timestamp < p.start).group_by(Activity_logs.pharmacy_id))).all())
    visited = {l.pharmacy_id for l in p.logs if l.pharmacy_id}
    overdue = []
    for pid in ab:
        gap = 30 / max(required_per_month(p.cycle, tiers[pid]), 1)
        lv = local_dt(last_before.get(pid))
        if lv is None or (p.first - lv.date()).days > gap:
            overdue.append(pid)
    return {"overdue": len(overdue), "caught": sum(1 for pid in overdue if pid in visited)}


async def sec_coverage(db: AsyncSession, p: Period) -> dict:
    from services.cycle_plan import required_per_month

    pharmacies, tiers = await _classes(db, p)
    counts = Counter(l.pharmacy_id for l in p.logs if l.pharmacy_id)
    by = {t: {"accounts": 0, "visited": 0, "visits": 0, "required_per_month": required_per_month(p.cycle, t)} for t in ("A", "B", "C")}
    a_missing = []
    for pid, name, _ in pharmacies:
        t = tiers.get(pid)
        if t not in by:
            continue
        by[t]["accounts"] += 1
        by[t]["visits"] += counts.get(pid, 0)
        if counts.get(pid):
            by[t]["visited"] += 1
        elif t == "A":
            a_missing.append(name)
    for t in by:
        by[t]["coverage_pct"] = pct(by[t]["visited"], by[t]["accounts"])
    ab_cov = pct(by["A"]["visited"] + by["B"]["visited"], by["A"]["accounts"] + by["B"]["accounts"])
    return {"value": ab_cov, "unit": "%", "status": status_of(ab_cov),
            "data": {"by_tier": by, "a_not_visited": sorted(a_missing)[:30], "a_not_visited_count": len(a_missing)}}


async def sec_score(db: AsyncSession, p: Period, sections: Dict[str, dict]) -> dict:
    from services import rep_scorecard as rs
    from services.scorecard_math import PILLAR_LABELS

    ref = p.upto  # the month of the last day that has happened (a week across months scores the current month)
    cards = await rs.compute_month(db, ref.year, ref.month, [p.rep.id], p.today)
    card = cards.get(p.rep.id) or {}
    closed = await rs.closed_rows(db, rep_ids=[p.rep.id])
    this_month = rs.month_key(ref.year, ref.month)
    prev = next((r for r in closed if r.month < this_month), None)
    parts = []
    for name, pill in (card.get("pillars") or {}).items():
        parts.append({"key": name, "label": pill.get("label") or PILLAR_LABELS.get(name, name), "weight": pill.get("weight"),
                      "score": pill.get("score"), "status": status_of(pill.get("score"), p.settings["green_min"], p.settings["yellow_min"])})
    subs = [{"key": k, "score": v.get("score")} for k, v in (card.get("subs") or {}).items()]
    dv = ((card.get("inputs") or {}).get("dv") or {})
    return {"value": card.get("total"), "unit": "", "status": card.get("status") or "none",
            "data": {"month": this_month, "total": card.get("total"), "official_status": card.get("status"),
                     "pillars": parts, "subs": subs, "dv_sessions": dv.get("sessions", 0), "dv_weight": float(p.settings.get("w_dv") or 0),
                     "last_closed": {"month": prev.month, "total": prev.total, "status": prev.status} if prev else None,
                     "proposed": proposed(p, sections)}}


def proposed(p: Period, sections: Dict[str, dict]) -> dict:
    """The 4 «مقترح» items — shown in the report only, never part of the official total."""
    s = p.settings
    fu = (sections.get("followup") or {}).get("data") or {}
    tm = (sections.get("time") or {}).get("data") or {}
    att = (sections.get("attendance") or {}).get("data") or {}
    quality = pct(fu.get("collection_productive", 0), fu.get("collection_visits", 0)) if fu.get("collection_visits") else None
    area_days = area_adherence_days(p)
    area = pct(area_days, att.get("expected_so_far", 0)) if att.get("expected_so_far") else None
    market = pct(tm["mean_hours"], tm["market_hours"]) if tm.get("mean_hours") is not None else None
    closed = (fu.get("appointments_kept", 0) + fu.get("appointments_dismissed", 0))
    follow = pct(min(closed, fu.get("appointments_due", 0)), fu.get("appointments_due", 0)) if fu.get("appointments_due") else None
    items = {"collect_quality": quality, "area": area, "market": market, "followup": follow}
    weights = {"collect_quality": float(s.get("pw_collect_quality", 25)), "area": float(s.get("pw_area", 25)),
               "market": float(s.get("pw_market", 25)), "followup": float(s.get("pw_followup", 25))}
    labels = {"collect_quality": "جودة زيارة الاستحصال", "area": "الالتزام بالمنطقة", "market": "الوقت بالسوق",
              "followup": "إغلاق المتابعات"}
    return {"items": [{"key": k, "label": labels[k], "weight": weights[k], "value": None if v is None else min(100.0, v),
                       "status": status_of(v)} for k, v in items.items()],
            "total": weighted(items, weights), "area_days": area_days}


def area_adherence_days(p: Period) -> int:
    """Worked days whose most visits fell in that day's weekly-plan area."""
    n = 0
    for d in p.worked_days():
        plan = p.plan_group(d)
        if plan is None:
            continue
        groups = Counter(p.group_of((p.ph.get(l.pharmacy_id) or (None, None))[1]) for l in p.logs_on(d) if l.pharmacy_id)
        if groups and groups.most_common(1)[0][0] == plan:
            n += 1
    return n


async def sec_days(db: AsyncSession, p: Period) -> List[dict]:
    from services.cycle_day import adherence

    rows_out = []
    times = _day_times(p)
    rules_rows, _ = await _integrity_rows(db, p)
    flagged_by_day: Dict[date, int] = Counter(local_dt(r["timestamp"]).date() for r in rules_rows if r["flags"])
    orders_by_day = Counter()
    for (ts,) in (await db.execute(select(Orders.created_at).where(
            Orders.representative_id == p.rep.id, Orders.created_at >= p.start, Orders.created_at < p.end,
            Orders.deleted_at.is_(None)))).all():
        if ts is not None:
            orders_by_day[local_dt(ts).date()] += 1
    paid_by_day: Dict[date, float] = {}
    for x in p.payments:
        d = local_dt(x.created_at).date()
        paid_by_day[d] = paid_by_day.get(d, 0.0) + float(x.net_received or 0)
    for d in span(p.first, p.last):
        kind = p.kinds[d]
        plan_area = p.week_area.get(d)
        row = {"date": d.isoformat(), "kind": kind, "holiday_name": p.holidays.get(d) if kind == "holiday" else None,
               "plan_area": p.area_names.get(plan_area) if plan_area else None}
        rows, extra = _day_plan_rows(p, d)
        st = adherence([] if kind == "leave" else rows + extra)
        first_last = times.get(d)
        started = p.started.get(d)
        logs = p.logs_on(d)
        groups = Counter(p.group_of((p.ph.get(l.pharmacy_id) or (None, None))[1]) for l in logs if l.pharmacy_id)
        main_group = groups.most_common(1)[0][0] if groups else None
        other_area = bool(logs) and plan_area is not None and main_group is not None and main_group != p.group_of(plan_area)
        due = round(sum(r["amount"] or 0 for r in rows if r["reason"] == "collection" and r["status"] != "postponed"), 2)
        reasons = []
        if kind == "work" and d < p.today and not logs:
            reasons.append("ما بيه ولا زيارة")
        if flagged_by_day.get(d):
            reasons.append(f"{flagged_by_day[d]} زيارة مشكوك بيها")
        if started and first_last and (first_last[0] - started).total_seconds() >= EARLY_START_S:
            reasons.append("بدأ اليوم قبل أول زيارة بساعتين أو أكثر")
        if any("late" in f for f in visit_time_flags([l.timestamp if l.timestamp.tzinfo else l.timestamp.replace(tzinfo=timezone.utc) for l in logs])):
            reasons.append("زيارة بعد 10 بالليل")
        if other_area:
            reasons.append("اشتغل بمنطقة غير منطقة الخطة")
        row.update({
            "counted": kind == "work", "planned": st["planned"], "planned_done": st["planned_done"],
            "kept": min(st["planned"], st["planned_done"] + st["backup_done"]), "adherence_pct": st["adherence_pct"] if kind == "work" else None,  # Friday/holiday/leave: not counted
            "unplanned": st["unplanned"], "started_at": started.strftime("%H:%M") if started else None,
            "first_visit": first_last[0].strftime("%H:%M") if first_last else None,
            "last_visit": first_last[1].strftime("%H:%M") if first_last else None,
            "hours": round((first_last[1] - first_last[0]).total_seconds() / 3600, 2) if first_last else None,
            "visits": len(logs), "due": due, "collected": round(paid_by_day.get(d, 0.0), 2), "orders": orders_by_day.get(d, 0),
            "other_area": other_area, "odd": bool(reasons), "odd_reasons": reasons,
        })
        rows_out.append(row)
    return rows_out


# ---------------------------------------------------------------- the report

SECTION_FUNCS = {"plan": sec_plan, "attendance": sec_attendance, "time": sec_time, "integrity": sec_integrity,
                 "collection": sec_collection, "owed": sec_owed, "sales": sec_sales, "followup": sec_followup,
                 "coverage": sec_coverage}


def parse_sections(raw: Optional[str]) -> List[str]:
    if not raw or raw == "all":
        return list(SECTIONS)
    wanted = [s for s in raw.split(",") if s in SECTIONS]
    if not wanted:
        raise HTTPException(status_code=422, detail="اختر قسم واحد على الأقل")
    return wanted


async def build(db: AsyncSession, rep: Representatives, first: date, last: date, sections: List[str], today: date,
                with_tips: bool, visit_days: Optional[str] = None) -> dict:
    """visit_days (the PDF, which has no map): "all" or "odd" days of the day table also carry their visit list."""
    from services.rep_performance_tips import tips_for

    keep_loaded(db)
    p = await Period(rep, first, last, today).load(db)
    out: Dict[str, dict] = {}
    need = set(sections)
    if "score" in need:  # the proposed items read these
        need |= {"followup", "time", "attendance"}
    for key in SECTIONS:
        if key in need and key in SECTION_FUNCS:
            out[key] = await SECTION_FUNCS[key](db, p)
    if "score" in need:
        out["score"] = await sec_score(db, p, out)
    if "days" in need:
        rows = await sec_days(db, p)
        if visit_days:
            for r in rows:
                if r["visits"] and (visit_days == "all" or r["odd"]):
                    r["visit_list"] = await day_visits(db, p, date.fromisoformat(r["date"]))
        out["days"] = {"value": None, "unit": "", "status": "none", "data": {"rows": rows}}
    result = {}
    for key in sections:
        sec = dict(out[key])
        sec["key"], sec["label"] = key, SECTION_LABELS[key]
        if with_tips:
            sec["tips"] = tips_for(key, sec.get("data") or {}, {k: (v.get("data") or {}) for k, v in out.items()})
        result[key] = sec
    return {"rep": {"id": p.rep.id, "name": p.rep.name, "role": p.rep.role},
            "period": {"from": first.isoformat(), "to": last.isoformat(), "upto": p.upto.isoformat()},
            "sections": result, "order": list(sections), "generated_at": datetime.now(BAGHDAD).isoformat(timespec="minutes"),
            "with_tips": with_tips}


VISIT_TYPES = {"new_order": "طلبية", "debt_follow_up": "استحصال", "follow_up": "متابعة"}
FLAG_TEXT = {"out_of_range": "بعيد عن الصيدلية", "no_location": "بدون موقع", "burst": "متلاحقة", "repeated_note": "ملاحظة مكررة",
             "gap": "بعد السابقة بـ3 دقايق أو أقل", "late": "بعد 10 بالليل"}


async def day_visits(db: AsyncSession, p: Period, d: date) -> List[dict]:
    """The day's visits in order: time, customer, type, collected, distance, flags (doubtful = any flag)."""
    rules_rows, _ = await _integrity_rows(db, p)
    by_id = {r["id"]: r for r in rules_rows}
    logs = p.logs_on(d)
    tflags = visit_time_flags([l.timestamp if l.timestamp.tzinfo else l.timestamp.replace(tzinfo=timezone.utc) for l in logs])
    out = []
    for n, (l, tf) in enumerate(zip(logs, tflags), start=1):
        r = by_id.get(l.id) or {}
        flags = list(r.get("flags") or []) + sorted(tf)
        t = local_dt(l.timestamp)
        out.append({"n": n, "log_id": l.id, "time": t.strftime("%H:%M"), "kind": "doctor" if l.type == "doctor_visit" else "pharmacy",
                    "name": (l.doctor_name if l.type == "doctor_visit" else l.pharmacy_name) or "",
                    "visit_type": VISIT_TYPES.get(l.visit_type or "", l.visit_type or "زيارة"),
                    "collected": round(p.paid_on(d, l.pharmacy_id), 2) if l.type == "pharmacy_visit" else 0.0,
                    "distance_m": r.get("distance_m"), "flags": flags, "flag_labels": [FLAG_TEXT.get(f, f) for f in flags],
                    "doubtful": bool(flags), "lat": l.latitude, "lng": l.longitude})
    return out


async def day_detail(db: AsyncSession, rep: Representatives, d: date, today: date) -> dict:
    """One day: the ordered visits (time, pharmacy, type, collected, distance, flags), map points, timeline."""
    keep_loaded(db)
    p = await Period(rep, d, d, today).load(db)
    visits = await day_visits(db, p, d)
    started = p.started.get(d)
    timeline = ([{"time": started.strftime("%H:%M"), "label": "بدأ اليوم"}] if started else []) + \
               [{"time": v["time"], "label": v["name"], "doubtful": v["doubtful"]} for v in visits]
    return {"date": d.isoformat(), "kind": p.kinds[d], "visits": visits, "timeline": timeline,
            "points": [{"n": v["n"], "lat": v["lat"], "lng": v["lng"], "name": v["name"], "doubtful": v["doubtful"]}
                       for v in visits if v["lat"] is not None and v["lng"] is not None]}
