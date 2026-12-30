"""Daily Call Plan: the calls of a rep's day, what to suggest for it, and how much of it he kept.

Suggestions for a day in an area (``candidates``), most urgent first:
1. collection - a collection appointment due by the day, or invoices past the credit period;
2. at_risk - A customers (pharmacy or doctor) that are At-Risk or Switchers and overdue a visit;
3. reorder - pharmacies that need an order by the day (medical plan: doctors whose pharmacies need
   one, or did not buy in 30 days: "linked");
4. overdue - other A/B customers overdue a visit;
5. cycle - customers still short of their visits this month.

Auto-Fill takes them in that order up to the day's capacity. A sales rep's day holds his daily
visits (set in his profile, 15-25, else the admin default) as main calls plus a reserve (backup_pct,
25 -> 5) for calls that fall through; an area short of that is completed from another area. A
medical rep's day: evening clinics first, then the morning. Collection appointments are always taken,
and the rep's own appointments of that day in his other areas join the day too.

A call is done when the rep logged a visit to that customer that day (pharmacy / doctor visit), or
- a collection call - a payment from it. Every call of the day's plan is planned, whenever it was added
(owner 2026-12-28); only a visit to a customer outside the plan is unplanned (زيارة طارئة). Adherence = planned main calls done (a reserve call done
stands in for a main one that was not) / planned main calls."""
import math
from datetime import date, datetime, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.customer_locations import CustomerLocations
from models.cycle import Cycle_day_items, Cycle_days, Rep_daily_targets
from models.debts import Debts
from models.payments import Payments
from models.pharmacies import Pharmacies
from services.coaching_brief import BAGHDAD, _as_utc
from services.customer_classification import classify, overdue_by_pharmacy, pharmacy_auto, pharmacy_name_keys
from services.customer_names import normalize_name
from services.cycle_plan import (day_start_utc, local_day, own_appointments_on, required_per_month, reorder_due, rep_visits,
                                 territory_accounts, territory_card)

REASONS = ("collection", "at_risk", "reorder", "linked", "overdue", "cycle", "postponed", "replacement", "manual", "alert", "objective")
# "alert": a smart-reports alert a manager turned into a call (routers/reports.py)
# "objective": the next call a medical rep set when submitting a doctor call (routers/doctor_calls.py)
PRIORITY = {"collection": 1, "at_risk": 2, "reorder": 3, "linked": 3, "overdue": 4, "cycle": 5, "postponed": 2, "replacement": 2, "manual": 6, "alert": 2, "objective": 2}


def shifts_for(kind: str, split: Optional[dict] = None) -> tuple:
    return ("day",) if kind == "sales" and not split else ("morning", "evening")


async def daily_target(db: AsyncSession, rep_id: int, settings: dict) -> int:
    """The calls of a sales rep's day: his profile's number, else the admin default."""
    own = (await db.execute(select(Rep_daily_targets.daily_visits).where(Rep_daily_targets.representative_id == rep_id))).scalar()
    return int(own or settings["daily_visits"])


def backup_count(settings: dict, target: int) -> int:
    return int(round(target * settings["backup_pct"] / 100))


def capacity(settings: dict, kind: str, target: Optional[int] = None, split: Optional[dict] = None) -> Dict[str, dict]:
    """The calls each shift of the day should hold. A sales day is one list ("day"), or a morning and
    an evening of their own numbers when the rep's day is split (services/shift_split.py)."""
    if kind == "sales" and split:
        return {s: {"min": split[s]["visits"], "max": split[s]["visits"]} for s in ("morning", "evening")}
    if kind == "sales":
        t = target or int(settings["daily_visits"])
        return {"day": {"min": t, "max": t}}
    return {s: {"min": int(settings[f"{s}_min"]), "max": int(settings[f"{s}_max"])} for s in ("morning", "evening")}


def _add(out: Dict[tuple, dict], key: tuple, reason: str, **fields) -> None:
    c = out.get(key)
    if c is None:
        out[key] = {"kind": key[0], "id": key[1], "reason": reason, "tags": [reason], **fields}
        return
    if reason not in c["tags"]:
        c["tags"].append(reason)
    if PRIORITY[reason] < PRIORITY[c["reason"]]:
        c["reason"] = reason
    for k, v in fields.items():
        if v is not None and c.get(k) is None:
            c[k] = v


async def candidates(db: AsyncSession, rep_user_id: str, area_ids: List[int], day: date, settings: dict, kind: str) -> List[dict]:
    """Every customer of the area, ranked for the day, with why (reason / tags) and what to do there."""
    today = datetime.now(timezone.utc).astimezone(BAGHDAD).date()
    credit = int(settings["credit_days"])
    auto = await pharmacy_auto(db, today, credit)
    card = await territory_card(db, rep_user_id, area_ids, day, settings, auto, kind)
    pharmacies, doctors = await territory_accounts(db, area_ids)
    counts, last = await rep_visits(db, rep_user_id, day.replace(day=1))
    out: Dict[tuple, dict] = {}

    if kind == "sales":
        accounts = {p[0]: p[1] for p in pharmacies}
        # the rep's own collection appointments of the day in his other areas come too (owner 2026-12-29)
        own = [a for a in await own_appointments_on(db, rep_user_id, day) if a["pharmacy_id"] not in accounts]
        accounts.update({a["pharmacy_id"]: a["pharmacy_name"] for a in own})
        cls = await classify(db, "pharmacy", list(accounts), today, credit, auto)
        remaining = await overdue_by_pharmacy(db, today, -1)  # everything still owed
        col = card["collections"]
        for a in col["appointments"] + own:
            _add(out, ("pharmacy", a["pharmacy_id"]), "collection", appointment_date=a["date"],
                 amount=round(remaining.get(a["pharmacy_id"], 0.0), 2) or None)
        for d in col["overdue_list"]:
            _add(out, ("pharmacy", d["pharmacy_id"]), "collection", amount=d["amount"])
        for r in card["reorder"]:
            _add(out, ("pharmacy", r["pharmacy_id"]), "reorder", need_by=r.get("need_by"))
        from services.report_signals import open_order_appointments

        for pid, a in (await open_order_appointments(db, [p[0] for p in pharmacies])).items():
            if a["date"] <= day:  # the pharmacy said: come back on this day for the order
                _add(out, ("pharmacy", pid), "reorder", need_by=a["date"].isoformat())
    else:
        accounts = {d[0]: d[1] for d in doctors}
        cls = await classify(db, "doctor", list(accounts), today, credit)
        need = {r["pharmacy_id"] for r in await reorder_due(db, [p[0] for p in pharmacies], today, day)}
        for d in card["doctors"]:
            weak = [l for l in d["linked_pharmacies"] if l["pharmacy_id"] in need or not l.get("bought_30d")]
            if weak:
                _add(out, ("doctor", d["id"]), "linked", linked=[l["name"] for l in weak])

    for a in card["overdue_priority"]:
        reason = "at_risk" if a["tier"] == "A" and a["loyalty"] in ("AR", "SW") else "overdue"
        _add(out, (a["kind"], a["id"]), reason)
    akind = "pharmacy" if kind == "sales" else "doctor"
    for cid in accounts:
        if counts.get((akind, cid), 0) < required_per_month(settings, cls[cid]["tier"]):
            _add(out, (akind, cid), "cycle")

    ranked = []
    for (k, cid), c in out.items():
        if cid not in accounts:
            continue
        lv = last.get((k, cid))
        ranked.append(dict(c, name=accounts[cid], code=cls[cid]["code"], tier=cls[cid]["tier"], loyalty=cls[cid]["loyalty"],
                           last_visit=lv.isoformat() if lv else None, visits_month=counts.get((k, cid), 0)))
    ranked.sort(key=lambda c: (PRIORITY[c["reason"]], c["tier"], c["loyalty"] != "AR", -(c.get("amount") or 0), c["last_visit"] or ""))
    return ranked


async def day_started(db: AsyncSession, rep_id: int, rep_user_id: str, day: date) -> Optional[datetime]:
    """When the day started: the rep's start, else his first visit logged that day."""
    row = (await db.execute(select(Cycle_days.started_at).where(
        Cycle_days.representative_id == rep_id, Cycle_days.plan_date == day.isoformat()))).scalar()
    if row:
        return _as_utc(row)
    first = (await db.execute(select(Activity_logs.timestamp).where(
        Activity_logs.user_id == rep_user_id, Activity_logs.type.in_(("pharmacy_visit", "doctor_visit")),
        Activity_logs.timestamp >= day_start_utc(day), Activity_logs.timestamp < day_start_utc(date.fromordinal(day.toordinal() + 1)),
    ).order_by(Activity_logs.timestamp).limit(1))).scalar()
    return _as_utc(first)


async def fieldwork(db: AsyncSession, rep_user_id: str, first: date, last: date) -> tuple[dict, dict]:
    """What the rep did between two days: visits {(day, kind, id): {at, log_id}} and payments
    {(day, name key): amount}."""
    start, end = day_start_utc(first), day_start_utc(date.fromordinal(last.toordinal() + 1))
    visits: Dict[tuple, dict] = {}
    for lid, typ, pid, did, ts in (await db.execute(
        select(Activity_logs.id, Activity_logs.type, Activity_logs.pharmacy_id, Activity_logs.doctor_id, Activity_logs.timestamp).where(
            Activity_logs.user_id == rep_user_id, Activity_logs.type.in_(("pharmacy_visit", "doctor_visit")),
            Activity_logs.timestamp >= start, Activity_logs.timestamp < end).order_by(Activity_logs.timestamp)
    )).all():
        key = (local_day(ts), "pharmacy" if typ == "pharmacy_visit" else "doctor", pid if typ == "pharmacy_visit" else did)
        if key[2] is not None and key not in visits:
            visits[key] = {"at": _as_utc(ts), "log_id": lid}
    paid: Dict[tuple, float] = {}
    for name, amount, ts, status in (await db.execute(
        select(Payments.customer_name, Payments.net_received, Payments.created_at, Payments.status).where(
            Payments.user_id == rep_user_id, Payments.created_at >= start, Payments.created_at < end)
    )).all():
        if status == "canceled":
            continue
        key = (local_day(ts), normalize_name(name))
        paid[key] = paid.get(key, 0.0) + float(amount or 0)
    return visits, paid


async def pharmacy_keys(db: AsyncSession, ids: Iterable[int]) -> Dict[int, list]:
    return {pid: pharmacy_name_keys(name, area) for pid, name, area in (await db.execute(
        select(Pharmacies.id, Pharmacies.name, Pharmacies.area).where(Pharmacies.id.in_(list(ids) or [-1])))).all()}


async def debt_names(db: AsyncSession, keys: Dict[int, list]) -> Dict[int, str]:
    """The name a pharmacy's open debts are saved under (debts link by name, see customer_names)."""
    wanted = {k: pid for pid, ks in keys.items() for k in ks}
    out: Dict[int, str] = {}
    if not wanted:
        return out
    for (name,) in (await db.execute(select(Debts.customer_name).where(Debts.remaining_amount > 0.005).distinct())).all():
        pid = wanted.get(normalize_name(name))
        if pid is not None and pid not in out:
            out[pid] = name
    return out


def item_state(item: Cycle_day_items, day: date, visits: dict, paid: dict, keys: Dict[int, list]) -> dict:
    v = visits.get((day, item.kind, item.customer_id))
    collected = sum(paid.get((day, k), 0.0) for k in keys.get(item.customer_id, [])) if item.kind == "pharmacy" else 0.0
    done = v is not None or (item.reason == "collection" and collected > 0)
    return {"done": done, "visited_at": v["at"] if v else None, "log_id": v["log_id"] if v else None, "collected": round(collected, 2)}


def adherence(items: List[dict]) -> dict:
    planned = [i for i in items if i["planned"] and not i.get("backup")]
    done = sum(1 for i in planned if i["status"] == "done")
    backup_done = sum(1 for i in items if i["planned"] and i.get("backup") and i["status"] == "done")
    kept = min(len(planned), done + backup_done)
    return {
        "planned": len(planned), "planned_done": done, "backup_done": backup_done,
        "skipped": sum(1 for i in planned if i["status"] == "skipped"),
        "postponed": sum(1 for i in planned if i["status"] == "postponed"),
        "unplanned": sum(1 for i in items if not i["planned"]),
        "adherence_pct": round(kept / len(planned) * 100, 1) if planned else None,
    }


async def month_adherence(db: AsyncSession, rep_id: int, rep_user_id: str, first: date, last: date) -> dict:
    """Planned calls kept over [first, last] (each day's own plan). Fridays, company holidays and the rep's
    approved leave are left out, even with calls planned on them (services/leave_days.plan_off_days)."""
    from services.leave_days import plan_off_days

    items = (await db.execute(select(Cycle_day_items).where(
        Cycle_day_items.representative_id == rep_id, Cycle_day_items.plan_date >= first.isoformat(),
        Cycle_day_items.plan_date <= last.isoformat()))).scalars().all()
    off = {d.isoformat() for d in await plan_off_days(db, rep_id, first, last)}
    items = [i for i in items if i.plan_date not in off]
    if not items:
        return adherence([])
    visits, paid = await fieldwork(db, rep_user_id, first, last)
    keys = await pharmacy_keys(db, {i.customer_id for i in items if i.kind == "pharmacy"})
    rows = []
    for i in items:
        st = item_state(i, date.fromisoformat(i.plan_date), visits, paid, keys)
        rows.append({"planned": True, "backup": bool(i.backup), "status": "done" if st["done"] else i.status})
    return adherence(rows)


# ---------------------------------------------------------------- nearby backup

def distance_m(a: tuple, b: tuple) -> float:
    """Great-circle distance in metres between (lat, lng) points."""
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


async def locations(db: AsyncSession, kind: str, ids: Iterable[int]) -> Dict[int, tuple]:
    """Where customers are: a pharmacy's saved location, else the middle of the GPS points of the
    visits logged there (doctors have only those)."""
    ids = list(ids)
    out: Dict[int, tuple] = {}
    if not ids:
        return out
    if kind == "pharmacy":
        for pid, lat, lng in (await db.execute(select(CustomerLocations.pharmacy_id, CustomerLocations.latitude, CustomerLocations.longitude).where(
                CustomerLocations.pharmacy_id.in_(ids)))).all():
            out[pid] = (float(lat), float(lng))
    col = Activity_logs.pharmacy_id if kind == "pharmacy" else Activity_logs.doctor_id
    points: Dict[int, list] = {}
    for cid, lat, lng in (await db.execute(select(col, Activity_logs.latitude, Activity_logs.longitude).where(
            col.in_([i for i in ids if i not in out] or [-1]), Activity_logs.type == f"{kind}_visit",
            Activity_logs.latitude.isnot(None), Activity_logs.longitude.isnot(None)))).all():
        points.setdefault(cid, []).append((float(lat), float(lng)))
    for cid, pts in points.items():
        lats, lngs = sorted(p[0] for p in pts), sorted(p[1] for p in pts)
        out[cid] = (lats[len(lats) // 2], lngs[len(lngs) // 2])  # the median: one bad GPS fix does not move it
    return out
