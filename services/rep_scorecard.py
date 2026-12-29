"""Rep scorecard: settings (company + per-rep overrides), the month's card for every sales rep, and
frozen month snapshots. The arithmetic lives in services/scorecard_math.py.
Spec: docs/superpowers/specs/2026-12-02-rep-scorecard-design.md."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.areas import Areas
from models.coaching import Coaching_sessions, Coaching_visits
from models.smart_alerts import SmartAlerts
from models.customer_locations import CustomerLocations as Customer_locations
from models.orders import Orders
from models.products import Products
from models.returns import Returns
from models.shelf import Shelf_counts
from models.rep_scorecard import AreaDifficulty, RepScorecardOverrides, RepScorecards, RepScorecardSettingLog, RepScorecardSettings
from models.representative_areas import Representative_areas
from models.representatives import Representatives
from services import cycle_plan, doctor_kpis, report_engine
from services.coaching_brief import COUNTED_ORDER_STATUSES, month_bounds
from services.coaching_insights import DONE_STATUSES, _printed_day, expected_pct, month_achievement, today_baghdad
from services.customer_classification import classify, pharmacy_auto
from services.cycle_day import daily_target, distance_m, month_adherence
from services.scorecard_math import (
    CASES, DEFAULTS, OVERRIDABLE, advise, closeable, coerce, effective, gps_score, multiplier, returns_score, score_card, shelf_score,
)

logger = logging.getLogger(__name__)
_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    global _ready
    if _ready:
        return
    conn = await db.connection()
    for t in (RepScorecards, RepScorecardSettings, RepScorecardOverrides, RepScorecardSettingLog, AreaDifficulty):
        await conn.run_sync(lambda c, t=t: t.__table__.create(c, checkfirst=True))
    await db.commit()
    _ready = True


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def show(value) -> Optional[str]:
    """A setting as text for storage and the change log (30.0 -> "30")."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


async def company_settings(db: AsyncSession) -> dict:
    await ensure_tables(db)
    out = dict(DEFAULTS)
    for k, v in (await db.execute(select(RepScorecardSettings.key, RepScorecardSettings.value))).all():
        if k in out and v is not None:
            try:
                out[k] = coerce(k, v)
            except ValueError:
                pass
    return out


async def rep_overrides(db: AsyncSession, rep_ids: Optional[Iterable[int]] = None) -> Dict[int, dict]:
    await ensure_tables(db)
    q = select(RepScorecardOverrides)
    if rep_ids is not None:
        q = q.where(RepScorecardOverrides.representative_id.in_(list(rep_ids) or [-1]))
    out: Dict[int, dict] = {}
    for o in (await db.execute(q)).scalars().all():
        if o.key in OVERRIDABLE:
            out.setdefault(o.representative_id, {})[o.key] = coerce(o.key, o.value)
    return out


async def settings_for(db: AsyncSession, rep_ids: Iterable[int]) -> Dict[int, dict]:
    """Each rep's effective settings: the company's, with his overrides."""
    ids = list(rep_ids)
    company = await company_settings(db)
    overrides = await rep_overrides(db, ids)
    return {rid: effective(company, overrides.get(rid, {})) for rid in ids}


async def area_levels(db: AsyncSession, area_ids: Optional[Iterable[int]] = None) -> Dict[int, str]:
    await ensure_tables(db)
    q = select(AreaDifficulty.area_id, AreaDifficulty.level)
    if area_ids is not None:
        q = q.where(AreaDifficulty.area_id.in_(list(area_ids) or [-1]))
    return dict((await db.execute(q)).all())


SALES_ROLES = ("rep", "sales")
SCORED_ROLES = SALES_ROLES + ("scientific",)
SUBS = ("target", "focus", "collection", "reach", "frequency", "adherence", "dv", "gps", "shelf", "returns")
MEDICAL_SUBS = ("coverage", "frequency", "adherence", "quality", "objectives", "dv", "location", "ontime")
PRO_RATA = ("target", "focus", "reach", "frequency")  # volumes that build up over the month
LIVE_WARNING_AFTER_DAY = 7  # the open month's reds reach the warning list after its first week


def month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def month_days(year: int, month: int) -> tuple[date, date]:
    first = date(year, month, 1)
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


async def scored_reps(db: AsyncSession, rep_ids: Optional[Iterable[int]] = None) -> List[Representatives]:
    q = select(Representatives).where(Representatives.role.in_(SCORED_ROLES))
    if rep_ids is not None:
        q = q.where(Representatives.id.in_(list(rep_ids) or [-1]))
    return list((await db.execute(q.order_by(Representatives.id))).scalars().all())


async def _commercial(db: AsyncSession, reps: List[Representatives], year: int, month: int) -> Dict[int, dict]:
    """Per rep: raw target / focus / collection and what they came from."""
    from routers.reports import _appointments_kept  # the Smart Report's own measure

    ach = await month_achievement(db, year, month)
    pids = {p for t in ach["qty_targets"].values() for p in t}
    products = {pid: (name, price or 0.0) for pid, name, price in (await db.execute(
        select(Products.id, Products.name, Products.price).where(Products.id.in_(pids or {-1})))).all()}
    first, last = month_days(year, month)
    out: Dict[int, dict] = {}
    for r in reps:
        a = ach["reps"].get(r.id, {})
        targets = ach["qty_targets"].get(r.id, {})
        value = sum(q * products.get(p, ("", 0.0))[1] for p, q in targets.items())
        focus = None
        if targets and value > 0:
            focus = sum((ach["products"].get(p, {}).get(r.id) or 0.0) * q * products.get(p, ("", 0.0))[1]
                        for p, q in targets.items()) / value
        appts = await _appointments_kept(db, r, first, last)
        out[r.id] = {
            "raw": {"target": a.get("target_pct"), "focus": focus, "collection": appts["pct"]},
            "inputs": {
                "target_amount": a.get("target_amount"), "net_sales": round(a.get("net_sales") or 0.0, 2),
                "products": [{"id": p, "name": products.get(p, ("", 0))[0], "target_qty": q,
                              "pct": ach["products"].get(p, {}).get(r.id)} for p, q in targets.items()],
                "appointments": {"due": appts["due"], "kept": appts["kept"]},
            },
        }
    return out


async def _field(db: AsyncSession, reps: List[Representatives], year: int, month: int, today: date,
                 settings: Dict[int, dict]) -> Dict[int, dict]:
    """Per rep: raw reach / frequency / adherence over his targeted pharmacies, and his territory
    difficulty. One pass for every rep: areas, pharmacies, classes and visits are read once."""
    if not reps:
        return {}
    first, last = month_days(year, month)
    start, end = month_bounds(year, month)
    cyc = await cycle_plan.get_settings(db)
    areas_of: Dict[int, set] = {}
    for rid, aid in (await db.execute(select(Representative_areas.representative_id, Representative_areas.area_id).where(
            Representative_areas.representative_id.in_([r.id for r in reps])))).all():
        areas_of.setdefault(rid, set()).add(aid)
    all_areas = {a for s in areas_of.values() for a in s}
    pharmacies, _ = await cycle_plan.territory_accounts(db, all_areas)
    area_names = dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_(all_areas or {-1})))).all())
    levels = await area_levels(db, all_areas)
    tiers: Dict[int, str] = {}
    if pharmacies:
        credit = int(cyc["credit_days"])
        auto = await pharmacy_auto(db, today, credit)
        tiers = {pid: c["tier"] for pid, c in (await classify(db, "pharmacy", [p[0] for p in pharmacies], today, credit, auto)).items()}
    visits: Dict[tuple, int] = {}
    users = {r.user_id: r.id for r in reps if r.user_id}
    for uid, pid in (await db.execute(select(Activity_logs.user_id, Activity_logs.pharmacy_id).where(
            Activity_logs.type == "pharmacy_visit", Activity_logs.user_id.in_(list(users) or ["-"]),
            Activity_logs.pharmacy_id.isnot(None), Activity_logs.timestamp >= start, Activity_logs.timestamp < end))).all():
        key = (users[uid], pid)
        visits[key] = visits.get(key, 0) + 1
    out: Dict[int, dict] = {}
    for r in reps:
        s = settings[r.id]
        wanted = {t for t in str(s["reach_tiers"]).split(",") if t}
        mine = areas_of.get(r.id, set())
        targeted = [(pid, area) for pid, _, area in pharmacies if area in mine and tiers.get(pid) in wanted]
        per_area: Dict[int, int] = {}
        for _, area in targeted:
            per_area[area] = per_area.get(area, 0) + 1
        visited = sum(1 for pid, _ in targeted if visits.get((r.id, pid)))
        required = sum(cycle_plan.required_per_month(cyc, tiers[pid]) for pid, _ in targeted)
        done = sum(min(visits.get((r.id, pid), 0), cycle_plan.required_per_month(cyc, tiers[pid])) for pid, _ in targeted)
        by_tier = {t: {"accounts": 0, "visited": 0} for t in ("A", "B", "C")}
        for pid, _, area in pharmacies:
            t = tiers.get(pid)
            if area in mine and t in by_tier:
                by_tier[t]["accounts"] += 1
                by_tier[t]["visited"] += 1 if visits.get((r.id, pid)) else 0
        adh = await month_adherence(db, r.id, r.user_id, first, min(last, today))
        out[r.id] = {
            "raw": {"reach": visited / len(targeted) * 100 if targeted else None,
                    "frequency": done / required * 100 if required else None,
                    "adherence": adh["adherence_pct"] if adh["planned"] else 0.0},
            "multiplier": multiplier({a: levels.get(a, "mature") for a in per_area}, per_area, s),
            "inputs": {"targeted": len(targeted), "visited": visited, "required": required, "done": done, "by_tier": by_tier,
                       "tiers": sorted(wanted), "planned": adh["planned"], "adherence_pct": adh["adherence_pct"],
                       "areas": [{"id": a, "name": area_names.get(a, ""), "level": levels.get(a, "mature"),
                                  "accounts": per_area.get(a, 0)} for a in sorted(mine)]},
        }
    return out


async def _dv(db: AsyncSession, reps: List[Representatives], year: int, month: int, today: date) -> Dict[int, dict]:
    """Mean score of the month's done Double Visits; else the latest one within 60 days before the
    month's end; else nothing. Also the coaching effect (shown, no longer a warning)."""
    from routers.coaching_insights import _warnings_for

    first, last = month_days(year, month)
    since = (last - timedelta(days=60)).isoformat()
    rows = (await db.execute(select(Coaching_sessions.representative_id, Coaching_sessions.session_date, Coaching_sessions.overall_pct).where(
        Coaching_sessions.representative_id.in_([r.id for r in reps] or [-1]), Coaching_sessions.status.in_(DONE_STATUSES),
        Coaching_sessions.overall_pct.isnot(None), Coaching_sessions.session_date >= since,
        Coaching_sessions.session_date <= last.isoformat()))).all()
    effects = await _warnings_for(db, [r.id for r in reps], today) if reps else {}
    out: Dict[int, dict] = {}
    for r in reps:
        mine = sorted(((d, p) for rid, d, p in rows if rid == r.id), reverse=True)
        in_month = [p for d, p in mine if d >= first.isoformat()]
        if in_month:
            raw, from_month = sum(in_month) / len(in_month), True
        elif mine:
            raw, from_month = mine[0][1], False
        else:
            raw, from_month = None, False
        eff = effects.get(r.id)
        out[r.id] = {"raw": {"dv": raw}, "inputs": {"sessions": len(in_month), "from_month": from_month,
                                                    "last_session": mine[0][0] if mine else None,
                                                    "coaching_effect": eff}}
    return out


async def _integrity(db: AsyncSession, reps: List[Representatives], year: int, month: int, settings: Dict[int, dict]) -> Dict[int, dict]:
    """Reliable visits (services.visit_integrity: no out-of-range / no-location / burst / repeated-note
    flag), shelf counts per visit, and the rep's returns rate against the company's over the same month
    (a return belongs to the rep who entered it: services.metrics)."""
    from services import metrics, visit_integrity

    start, end = month_bounds(year, month)
    users = {r.user_id: r.id for r in reps if r.user_id}
    visits = await visit_integrity.visit_flags(db, start, end, list(users))
    counted = {i for (i,) in (await db.execute(select(Shelf_counts.activity_log_id).where(
        Shelf_counts.activity_log_id.in_([v["id"] for v in visits if v["kind"] == "pharmacy"] or [-1])))).all()}
    # returns: approved returns value / printed sales value, both within the month
    sold: Dict[int, float] = {}
    for rid, total in (await db.execute(select(Orders.representative_id, func.sum(Orders.total_amount)).where(
            Orders.status.in_(COUNTED_ORDER_STATUSES), _printed_day() >= start, _printed_day() < end).group_by(Orders.representative_id))).all():
        if rid is not None:
            sold[rid] = float(total or 0)
    returned: Dict[int, float] = {}
    for rid, _pid, _qty, value in await metrics.returns_rows(db, start, end):
        if rid is not None:
            returned[rid] = returned.get(rid, 0.0) + value
    total_sold = sum(sold.values())
    company_rate = round(sum(returned.values()) / total_sold * 100, 2) if total_sold else None
    out: Dict[int, dict] = {}
    for r in reps:
        s = settings[r.id]
        mine = [v for v in visits if users.get(v["user_id"]) == r.id]
        pharmacy_visits = [v for v in mine if v["kind"] == "pharmacy"]
        matched = sum(1 for v in mine if not v["flags"])
        flag_counts = {f: sum(1 for v in mine if f in v["flags"]) for f in visit_integrity.FLAG_LABELS if f != "short"}
        misses = []
        for v in reversed(mine):
            if v["flags"] and len(misses) < 20:
                day = cycle_plan.local_day(v["timestamp"])
                misses.append({"date": day.isoformat() if day else None, "pharmacy": v["customer_name"],
                               "distance_m": v["distance_m"], "flags": [visit_integrity.FLAG_LABELS[f] for f in v["flags"]]})
        with_count = sum(1 for v in pharmacy_visits if v["id"] in counted)
        rate = round(returned.get(r.id, 0.0) / sold[r.id] * 100, 2) if sold.get(r.id) else None
        out[r.id] = {
            "raw": {"gps": gps_score(matched, len(mine)), "shelf": shelf_score(with_count, len(pharmacy_visits), float(s["shelf_target_pct"])),
                    "returns": returns_score(rate, company_rate)},
            "inputs": {"gps_total": len(mine), "gps_matched": matched, "gps_radius_m": float(s["gps_radius_m"]), "misses": misses,
                       "flags": flag_counts, "shelf_visits": with_count, "visits": len(pharmacy_visits),
                       "returns_rate": rate, "company_rate": company_rate},
        }
    return out


async def compute_month(db: AsyncSession, year: int, month: int, rep_ids: Optional[Iterable[int]], today: date) -> Dict[int, dict]:
    """The live card of every scored rep for the month (nothing is stored here)."""
    reps = await scored_reps(db, rep_ids)
    settings = await settings_for(db, [r.id for r in reps])
    overrides = await rep_overrides(db, [r.id for r in reps])
    sales = [r for r in reps if r.role in SALES_ROLES]
    commercial = await _commercial(db, sales, year, month)
    field = await _field(db, sales, year, month, today, settings)
    dv = await _dv(db, sales, year, month, today)
    integrity = await _integrity(db, sales, year, month, settings)
    medical = [r for r in reps if r.role in doctor_kpis.MEDICAL_ROLES]
    med = await _medical(db, medical, year, month, today)
    # the open month is judged against what the calendar expects by today (as the target page does):
    # on day 2 a rep cannot have sold a month's target or visited every account
    share = expected_pct(year, month, today) / 100
    out: Dict[int, dict] = {}
    for r in reps:
        base = {"representative_id": r.id, "rep_name": r.name, "role": r.role, "month": month_key(year, month),
                "overridden": bool(overrides.get(r.id)), "live": True}
        if r.id in med:
            card = score_card(med[r.id]["raw"], 1.0, settings[r.id], medical=True)
            out[r.id] = {**base, **card, "kind": "medical", "multiplier": 1.0, "inputs": med[r.id]["inputs"]}
            continue
        if r.role not in SALES_ROLES:
            out[r.id] = {**base, "status": "excluded", "total": None, "pillars": {}, "subs": {}, "inputs": {},
                         "multiplier": 1.0, "gate_applied": False, "weight_present": 0.0}
            continue
        raw = {k: None for k in SUBS}
        raw.update(commercial[r.id]["raw"])
        raw.update(field[r.id]["raw"])
        raw.update(dv[r.id]["raw"])
        raw.update(integrity[r.id]["raw"])
        if share < 1:
            for k in PRO_RATA:
                if raw[k] is not None:
                    raw[k] = raw[k] / share if share > 0 else None
        commercial[r.id]["inputs"]["expected_pct"] = round(share * 100, 1)
        mult = field[r.id]["multiplier"]
        card = score_card(raw, mult, settings[r.id])
        out[r.id] = {**base, **card, "kind": "sales", "multiplier": mult,
                     "inputs": {"commercial": commercial[r.id]["inputs"], "field": field[r.id]["inputs"],
                                "dv": dv[r.id]["inputs"], "integrity": integrity[r.id]["inputs"]}}
    return out


async def _medical(db: AsyncSession, reps: List[Representatives], year: int, month: int, today: date) -> Dict[int, dict]:
    """Per medical rep: the raw sub-scores of his card, from the doctor-visit KPIs (instruction 8).
    Coverage builds up over the month, so the open month judges it against the calendar share (as the
    sales reach); frequency is already scaled inside services/doctor_kpis. No plan -> adherence 0, as
    for the sales reps."""
    if not reps:
        return {}
    k = await doctor_kpis.compute(db, reps, year, month, today)
    dv = await _dv(db, reps, year, month, today)
    share = expected_pct(year, month, today) / 100
    out: Dict[int, dict] = {}
    for row in k["reps"]:
        rid = row["rep_id"]
        cov = row["coverage"]["pct"]
        if cov is not None and share < 1:
            cov = cov / share if share > 0 else None
        out[rid] = {
            "raw": {"coverage": cov, "frequency": row["frequency"]["pct"],
                    "adherence": row["adherence"]["pct"] if row["adherence"]["den"] else 0.0,
                    "quality": row["quality"]["pct"], "objectives": row["objectives"]["pct"],
                    "dv": dv[rid]["raw"]["dv"], "location": row["location"]["pct"], "ontime": row["on_time"]["pct"]},
            "inputs": {"medical": {**row, "expected_pct": round(share * 100, 1), "radius_m": k["radius_m"]},
                       "dv": dv[rid]["inputs"]},
        }
    return out


# ---------------------------------------------------------------- manager advisor (phase 2)

def working_days(first: date, last: date) -> int:
    """Saturday to Thursday: Friday is the weekly day off."""
    return sum(1 for i in range((last - first).days + 1) if (first + timedelta(days=i)).weekday() != 4) if last >= first else 0


async def _bnp_share(db: AsyncSession, reps: List[Representatives], year: int, month: int) -> Dict[int, Optional[float]]:
    """Share of each rep's printed sales of the month that went to pharmacies the Smart Report flags
    as buying without paying (open alert)."""
    await report_engine.ensure_tables(db)
    flagged = {i for (i,) in (await db.execute(select(SmartAlerts.subject_id).where(
        SmartAlerts.kind == "buying_not_paying", SmartAlerts.subject_type == "pharmacy", SmartAlerts.status != "closed"))).all()}
    start, end = month_bounds(year, month)
    total: Dict[int, float] = {}
    bad: Dict[int, float] = {}
    for rid, pid, amount in (await db.execute(select(Orders.representative_id, Orders.pharmacy_id, Orders.total_amount).where(
            Orders.representative_id.in_([r.id for r in reps] or [-1]), Orders.status.in_(COUNTED_ORDER_STATUSES),
            _printed_day() >= start, _printed_day() < end))).all():
        total[rid] = total.get(rid, 0.0) + float(amount or 0)
        if pid in flagged:
            bad[rid] = bad.get(rid, 0.0) + float(amount or 0)
    return {r.id: (round(bad.get(r.id, 0.0) / total[r.id] * 100, 1) if total.get(r.id) else None) for r in reps}


async def _dv_close(db: AsyncSession, reps: List[Representatives], last: date) -> Dict[int, Optional[float]]:
    """The weaker of closing and negotiation (as %) in the rep's latest done Double Visit within 60 days."""
    since = (last - timedelta(days=60)).isoformat()
    latest: Dict[int, int] = {}
    for sid, rid, d in (await db.execute(select(Coaching_sessions.id, Coaching_sessions.representative_id, Coaching_sessions.session_date).where(
            Coaching_sessions.representative_id.in_([r.id for r in reps] or [-1]), Coaching_sessions.status.in_(DONE_STATUSES),
            Coaching_sessions.session_date >= since, Coaching_sessions.session_date <= last.isoformat())
            .order_by(Coaching_sessions.session_date, Coaching_sessions.id))).all():
        latest[rid] = sid
    scores: Dict[int, Dict[str, list]] = {}
    for sid, role, raw, scanned in (await db.execute(select(Coaching_visits.session_id, Coaching_visits.manager_role,
                                                             Coaching_visits.scores_json, Coaching_visits.scanned_at).where(
            Coaching_visits.session_id.in_(list(latest.values()) or [-1])))).all():
        if role == "model" or scanned is None or not raw:
            continue
        for k, v in json.loads(raw).items():
            if k in ("closing", "negotiation") and isinstance(v, int):
                scores.setdefault(sid, {}).setdefault(k, []).append(v)
    out: Dict[int, Optional[float]] = {}
    for r in reps:
        per = scores.get(latest.get(r.id, -1), {})
        means = [sum(v) / len(v) * 20 for v in per.values() if v]
        out[r.id] = round(min(means), 1) if means else None
    return out


async def advisor(db: AsyncSession, year: int, month: int, rep_ids: Optional[Iterable[int]], today: date) -> List[dict]:
    """Each sales rep's advisor cases for the month (read live), with the numbers behind them."""
    from routers.coaching_insights import _managers_of
    from routers.reports import _no_result

    cards = await compute_month(db, year, month, rep_ids, today)
    reps = [r for r in await scored_reps(db, list(cards)) if r.role in SALES_ROLES]
    first, last = month_days(year, month)
    start, end = month_bounds(year, month)
    settings = await settings_for(db, [r.id for r in reps])
    bnp = await _bnp_share(db, reps, year, month)
    dv_close = await _dv_close(db, reps, last)
    cyc = await cycle_plan.get_settings(db)
    rsettings = await report_engine.settings(db)
    managers = await _managers_of(db)
    from services.leave_days import rep_working_days
    history: Dict[int, List[dict]] = {}
    for row in await closed_rows(db, None, [r.id for r in reps]):
        if row.month < month_key(year, month) and row.status not in ("insufficient", "excluded"):
            history.setdefault(row.representative_id, []).append(row_card(row))
    from services.shift_split import rep_splits, total as split_total

    splits = await rep_splits(db, [r.id for r in reps])
    out = []
    for r in reps:
        c = cards[r.id]
        field_in = c["inputs"].get("field", {})
        tiers = field_in.get("by_tier", {})
        reach = lambda t: (round(tiers[t]["visited"] / tiers[t]["accounts"] * 100, 1) if tiers.get(t, {}).get("accounts") else None)  # noqa: E731
        rule = splits.get(r.id)  # a split day (morning / evening) is the sum of its shifts
        target_day = split_total(rule) if rule else await daily_target(db, r.id, cyc)
        visits = c["inputs"].get("integrity", {}).get("visits", 0)
        days = await rep_working_days(db, r.id, first, min(last, today))  # minus holidays and his leave
        nr = await _no_result(db, r, start, end, int(rsettings["no_result_days"]))
        hist = history.get(r.id, [])[:3]
        hist_planned = [h["inputs"]["field"]["adherence_pct"] for h in hist
                        if h.get("inputs", {}).get("field", {}).get("planned") and h["inputs"]["field"].get("adherence_pct") is not None]
        metrics = {
            "target": c["subs"]["target"]["raw"],
            "collection": c["subs"]["collection"]["raw"],
            "bnp_share": bnp.get(r.id),
            "adherence": field_in.get("adherence_pct") if field_in.get("planned") else None,
            "visits_pct": round(visits / (target_day * days) * 100, 1) if days and target_day else None,
            "dv_close": dv_close.get(r.id),
            "no_result": nr.get("pct"),
            "hist_mean": round(sum(h["total"] for h in hist) / 3, 1) if len(hist) == 3 else None,
            "hist_adherence": round(sum(hist_planned) / len(hist_planned), 1) if len(hist) == 3 and hist_planned else None,
            "a_reach": reach("A"),
            "c_reach": reach("C"),
        }
        cases = advise(metrics, settings[r.id])
        out.append({"representative_id": r.id, "rep_name": r.name, "manager_name": managers.get(r.id), "month": month_key(year, month),
                    "live": True, "cases": cases, "primary": cases[0] if cases else None, "metrics": metrics,
                    "visits": visits, "daily_target": target_day, "working_days": days,
                    "no_result_pharmacies": nr.get("pharmacies", [])[:5]})
    order = {c: i for i, c in enumerate(CASES)}
    out.sort(key=lambda a: (order.get(a["primary"], 9), a["rep_name"] or ""))
    return out


# ---------------------------------------------------------------- frozen months

def prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def parse_card_json(raw) -> dict:
    """Tolerant read of a stored card: invalid JSON or a non-object becomes {}."""
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def row_card(row: RepScorecards) -> dict:
    """The row's own columns are authoritative for status/total/month/representative_id."""
    card = parse_card_json(row.card_json)
    card.setdefault("pillars", {})
    card.setdefault("subs", {})
    card.setdefault("inputs", {})
    card.setdefault("rep_name", None)
    for k in ("pillars", "subs", "inputs"):
        if not isinstance(card[k], dict):
            card[k] = {}
    card.update(status=row.status, total=row.total, month=row.month, representative_id=row.representative_id,
                live=False, closed_at=row.closed_at.isoformat() if row.closed_at else None)
    return card


async def closed_rows(db: AsyncSession, month: Optional[str] = None, rep_ids: Optional[Iterable[int]] = None) -> List[RepScorecards]:
    await ensure_tables(db)
    q = select(RepScorecards)
    if month is not None:
        q = q.where(RepScorecards.month == month)
    if rep_ids is not None:
        q = q.where(RepScorecards.representative_id.in_(list(rep_ids) or [-1]))
    return list((await db.execute(q.order_by(RepScorecards.month.desc()))).scalars().all())


async def close_month(db: AsyncSession, year: int, month: int, today: date) -> int:
    """Freeze the month for every scored rep that has no row yet; rows already written stay as they are."""
    key = month_key(year, month)
    have = {r.representative_id for r in await closed_rows(db, key)}
    cards = await compute_month(db, year, month, None, today)
    settings = await settings_for(db, list(cards))
    written = 0
    for rid, card in cards.items():
        if rid in have:
            continue
        frozen = {**card, "live": False}
        db.add(RepScorecards(representative_id=rid, month=key, total=card.get("total"), status=card["status"],
                             card_json=json.dumps(frozen, ensure_ascii=False, default=str),
                             settings_json=json.dumps(settings.get(rid, {}), ensure_ascii=False),
                             computed_at=now_utc(), closed_at=now_utc()))
        written += 1
    try:
        await db.commit()
    except IntegrityError:  # another worker closed it at the same moment
        await db.rollback()
        written = 0
    from services import rep_pip  # here: rep_pip imports this module
    await rep_pip.check_triggers(db, year, month)  # also when nothing was written: drafts are idempotent
    return written


async def run_closing(db: AsyncSession, today: date) -> int:
    """Close last month once its closing day has come (day ``close_after_days``, Baghdad)."""
    y, m = prev_month(today.year, today.month)
    if not closeable(y, m, today, await company_settings(db)):
        return 0
    if await closed_rows(db, month_key(y, m)):
        return 0
    return await close_month(db, y, m, today)


async def loop(session_maker, first_delay: int = 90, every: int = 3600) -> None:
    await asyncio.sleep(first_delay)
    while True:
        try:
            async with session_maker() as db:
                n = await run_closing(db, today_baghdad())
                if n:
                    logger.info("rep scorecard: closed last month for %d reps", n)
        except Exception:
            logger.exception("rep scorecard loop")
        await asyncio.sleep(every)


def log_change(db: AsyncSession, rep_id: Optional[int], key: str, old, new, user_id: str, user_name: str) -> None:
    db.add(RepScorecardSettingLog(representative_id=rep_id, key=key, old=show(old), new=show(new),
                                  user_id=user_id, user_name=user_name, at=now_utc()))
