"""Doctor-visit KPIs (instruction 8): one place on the server, so the Smart Report section, the
medical rep's scorecard and the alerts never disagree.

Only submitted calls count. A medical rep's target doctors are the active doctors in his areas, with
their class (A/B/C, a doctor with no class is B by services/customer_classification). Per rep:

- coverage: target doctors visited at least once in the month;
- reach: target doctors visited at least once in the last 3 months (this month and the 2 before);
- frequency: target doctors who got the visits their class asks for (cycle plan freq_A/B/C). In the
  open month the class's visits are scaled by the share of the month gone (at least 1);
- adherence: the doctors of his daily plans up to today that he visited that day, and how many of
  his calls were in a plan;
- visits per day: calls over the working days gone (Saturday to Thursday);
- quality: calls with a product discussed and a next objective set;
- objectives: objectives due up to today in the month that were done;
- location: calls within the radius (call_radius_m) of the clinic; a call with no distance is not;
- on time: calls sent the same day;
- objections: the 3 most frequent per product;
- presentation: mean seconds per slide shown, and the share of positive reactions.

Every rate is (numerator, denominator, pct); pct is None when there is nothing to count."""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.cycle import Cycle_day_items
from models.detailing import CallKeyMessages
from models.doctor_calls import CallObjections, CallObjectives, CallProducts, DoctorCalls, ObjectionCodes
from models.doctors import Doctors
from models.products import Products
from models.representatives import Representatives
from services import cycle_plan
from services.area_scope import _areas_for_reps, expand_area_ids
from services.customer_classification import classify
from services.customer_status import active_filter

MEDICAL_ROLES = ("scientific",)
TIERS = ("A", "B", "C")


def month_days(year: int, month: int) -> tuple[date, date]:
    first = date(year, month, 1)
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return first, nxt - timedelta(days=1)


def months_back(year: int, month: int, n: int) -> date:
    """The first day of the month n months before (year, month)."""
    idx = year * 12 + month - 1 - n
    return date(idx // 12, idx % 12 + 1, 1)


def working_days(first: date, last: date) -> int:
    """Saturday to Thursday: Friday is the weekly day off."""
    if last < first:
        return 0
    return sum(1 for i in range((last - first).days + 1) if (first + timedelta(days=i)).weekday() != 4)


def rate(num: int, den: int) -> dict:
    return {"num": num, "den": den, "pct": round(num / den * 100, 1) if den else None}


def needed_visits(freq: int, share: float) -> int:
    """The visits a doctor of this class should have had by now: the month's visits scaled by the
    share of the month gone, at least one."""
    return max(1, math.ceil(freq * share - 1e-9))


async def medical_reps(db: AsyncSession, rep_ids: Optional[Iterable[int]] = None) -> List[Representatives]:
    q = select(Representatives).where(Representatives.role.in_(MEDICAL_ROLES))
    if rep_ids is not None:
        q = q.where(Representatives.id.in_(list(rep_ids) or [-1]))
    return list((await db.execute(q.order_by(Representatives.name))).scalars().all())


async def compute(db: AsyncSession, reps: List[Representatives], year: int, month: int, today: date,
                  area_id: Optional[int] = None) -> dict:
    """{"reps": [per rep], "total": {...}, "objections": [...], "presentation": {...}} for the month.
    ``area_id`` keeps only that area's doctors (targets and calls)."""
    from services.doctor_calls import get_settings as call_settings

    first, last = month_days(year, month)
    upto = min(last, today)
    closed = today > last
    share = 1.0 if closed else min(1.0, max(0.0, ((today - first).days + 1) / ((last - first).days + 1)))
    cyc = await cycle_plan.get_settings(db)
    radius = float((await call_settings(db))["call_radius_m"])
    rep_ids = [r.id for r in reps]

    # a rep's areas with their sub-areas (as the cycle plan); an area filter keeps that area and its sub-areas
    wanted = await expand_area_ids(db, {area_id}) if area_id is not None else None
    areas_of: Dict[int, set] = {}
    for r in reps:
        mine = set(await _areas_for_reps(db, [r.id]) or set())
        areas_of[r.id] = mine & wanted if wanted is not None else mine
    all_areas = {a for s in areas_of.values() for a in s}
    doctors = (await db.execute(select(Doctors.id, Doctors.area_id).where(
        Doctors.area_id.in_(all_areas or {-1}), active_filter(Doctors)))).all()
    tiers = {i: c["tier"] or "B" for i, c in (await classify(db, "doctor", [d for d, _ in doctors], today, 0)).items()}
    area_doctor = {d: a for d, a in doctors}
    if wanted is not None:
        in_area = set((await db.execute(select(Doctors.id).where(Doctors.area_id.in_(wanted or {-1})))).scalars().all())
    else:
        in_area = None

    since = months_back(year, month, 2)
    calls = (await db.execute(select(DoctorCalls).where(
        DoctorCalls.rep_id.in_(rep_ids or [-1]), DoctorCalls.status == "submitted",
        DoctorCalls.planned_date >= since, DoctorCalls.planned_date <= last))).scalars().all()
    if in_area is not None:
        calls = [c for c in calls if c.doctor_id in in_area]
    month_calls = [c for c in calls if c.planned_date >= first]
    ids = [c.id for c in month_calls]
    with_product = set((await db.execute(select(CallProducts.call_id).where(CallProducts.call_id.in_(ids or [-1])))).scalars().all())
    with_objective = set((await db.execute(select(CallObjectives.created_in_call_id).where(
        CallObjectives.created_in_call_id.in_(ids or [-1])))).scalars().all())
    objectives = (await db.execute(select(CallObjectives.rep_id, CallObjectives.doctor_id, CallObjectives.status).where(
        CallObjectives.rep_id.in_(rep_ids or [-1]), CallObjectives.due_date >= first, CallObjectives.due_date <= upto))).all()
    items = (await db.execute(select(Cycle_day_items).where(
        Cycle_day_items.representative_id.in_(rep_ids or [-1]), Cycle_day_items.kind == "doctor",
        Cycle_day_items.plan_date >= first.isoformat(), Cycle_day_items.plan_date <= upto.isoformat()))).scalars().all()
    if in_area is not None:
        items = [i for i in items if i.customer_id in in_area]
        objectives = [o for o in objectives if o[1] in in_area]

    out_reps = []
    totals = {k: [0, 0] for k in ("coverage", "reach", "frequency", "adherence", "in_plan", "quality", "objectives", "location", "on_time")}
    total_calls, total_days = 0, 0
    for r in reps:
        mine = areas_of.get(r.id, set())
        targets = [d for d, a in area_doctor.items() if a in mine]
        rc = [c for c in calls if c.rep_id == r.id]
        mc = [c for c in month_calls if c.rep_id == r.id]
        month_count: Dict[int, int] = {}
        for c in mc:
            month_count[c.doctor_id] = month_count.get(c.doctor_id, 0) + 1
        ever = {c.doctor_id for c in rc}
        by_tier = {t: {"doctors": 0, "visited": 0, "met": 0, "required": 0} for t in TIERS}
        met = 0
        for d in targets:
            t = tiers.get(d, "B")
            need = needed_visits(cycle_plan.required_per_month(cyc, t), share)
            got = month_count.get(d, 0)
            by_tier[t]["doctors"] += 1
            by_tier[t]["visited"] += 1 if got else 0
            by_tier[t]["required"] += need
            if got >= need:
                met += 1
                by_tier[t]["met"] += 1
        visited = sum(1 for d in targets if month_count.get(d))
        reached = sum(1 for d in targets if d in ever)

        from services.leave_days import plan_off_days

        off = {d.isoformat() for d in await plan_off_days(db, r.id, first, upto)}  # Fridays, holidays, his leave
        plan = [i for i in items if i.representative_id == r.id and not i.backup and i.plan_date not in off]
        kept_items = set()
        by_day = {(c.doctor_id, c.planned_date.isoformat()) for c in mc}
        item_ids = {c.cycle_day_item_id for c in mc if c.cycle_day_item_id}
        for i in plan:
            if i.id in item_ids or (i.customer_id, i.plan_date) in by_day:
                kept_items.add(i.id)
        plan_keys = {(i.customer_id, i.plan_date) for i in items if i.representative_id == r.id}
        all_item_ids = {i.id for i in items if i.representative_id == r.id}
        in_plan = sum(1 for c in mc if (c.cycle_day_item_id in all_item_ids) or (c.doctor_id, c.planned_date.isoformat()) in plan_keys)

        good = sum(1 for c in mc if c.id in with_product and c.id in with_objective)
        objs = [o for o in objectives if o[0] == r.id and o[2] in ("open", "done", "dropped")]
        done_objs = sum(1 for o in objs if o[2] == "done")
        within = sum(1 for c in mc if c.distance_to_doctor_m is not None and c.distance_to_doctor_m <= radius)
        on_time = sum(1 for c in mc if not c.is_late)
        from services.leave_days import rep_working_days

        days = await rep_working_days(db, r.id, first, upto)  # minus holidays and his leave

        row = {
            "rep_id": r.id, "rep_name": r.name, "targets": len(targets), "calls": len(mc), "working_days": days,
            "coverage": rate(visited, len(targets)),
            "reach": rate(reached, len(targets)),
            "frequency": rate(met, len(targets)),
            "adherence": rate(len(kept_items), len(plan)),
            "in_plan": rate(in_plan, len(mc)),
            "visits_per_day": round(len(mc) / days, 1) if days else None,
            "quality": rate(good, len(mc)),
            "objectives": rate(done_objs, len(objs)),
            "location": rate(within, len(mc)),
            "on_time": rate(on_time, len(mc)),
            "by_tier": by_tier,
        }
        out_reps.append(row)
        for k in totals:
            totals[k][0] += row[k]["num"]
            totals[k][1] += row[k]["den"]
        total_calls += len(mc)
        total_days += days

    total = {k: rate(n, d) for k, (n, d) in totals.items()}
    total["calls"] = total_calls
    total["targets"] = sum(r["targets"] for r in out_reps)
    total["visits_per_day"] = round(total_calls / total_days, 1) if total_days else None
    return {
        "month": f"{year:04d}-{month:02d}", "live": not closed, "expected_pct": round(share * 100, 1), "radius_m": radius,
        "reps": out_reps, "total": total,
        "objections": await _objections(db, ids),
        "presentation": await _presentation(db, ids),
    }


async def _objections(db: AsyncSession, call_ids: List[int]) -> List[dict]:
    """Per product (None = no product): the 3 most frequent objections of these calls."""
    rows = (await db.execute(select(CallObjections.item_id, CallObjections.objection_code_id).where(
        CallObjections.call_id.in_(call_ids or [-1])))).all()
    if not rows:
        return []
    counts: Dict[Optional[int], Dict[int, int]] = {}
    for item, code in rows:
        m = counts.setdefault(item, {})
        m[code] = m.get(code, 0) + 1
    codes = {i: (c, n) for i, c, n in (await db.execute(select(ObjectionCodes.id, ObjectionCodes.code, ObjectionCodes.name).where(
        ObjectionCodes.id.in_({c for _, c in rows})))).all()}
    names = dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_({i for i in counts if i} or {-1})))).all())
    out = []
    for item, m in counts.items():
        top = sorted(m.items(), key=lambda x: (-x[1], codes.get(x[0], ("", ""))[1]))[:3]
        out.append({"item_id": item, "item_name": names.get(item) if item else None, "total": sum(m.values()),
                    "top": [{"code": codes.get(c, ("", ""))[0], "name": codes.get(c, ("", "?"))[1], "count": n} for c, n in top]})
    return sorted(out, key=lambda x: -x["total"])


async def _presentation(db: AsyncSession, call_ids: List[int]) -> dict:
    """Mean seconds per slide shown and the positive share of the reactions, overall and per product."""
    rows = (await db.execute(select(CallKeyMessages.item_id, CallKeyMessages.duration_sec, CallKeyMessages.reaction).where(
        CallKeyMessages.call_id.in_(call_ids or [-1])))).all()

    def summary(rs) -> dict:
        reacted = [x for x in rs if x[2]]
        return {"slides": len(rs), "avg_sec": round(sum(x[1] or 0 for x in rs) / len(rs), 1) if rs else None,
                "positive": rate(sum(1 for x in reacted if x[2] == "positive"), len(reacted))}

    per: Dict[int, list] = {}
    for row in rows:
        per.setdefault(row[0], []).append(row)
    names = dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_(set(per) or {-1})))).all())
    return {**summary(rows), "products": sorted(
        ({"item_id": i, "item_name": names.get(i), **summary(rs)} for i, rs in per.items()), key=lambda x: -x["slides"])}
