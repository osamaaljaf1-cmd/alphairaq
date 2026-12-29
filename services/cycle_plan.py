"""Cycle Plan measures: what a territory (an area of the rep, with its sub-areas) needs this cycle.

- coverage: the rep's accounts there, how many he visited this month, how many are left;
- required visits: each account's monthly frequency by tier (A 3, B 2, C 1 by default);
- overdue priority: A/B accounts whose last visit by the rep is older than 30 / frequency days;
- collections: open collection appointments due by the day, and invoices past the credit period;
- reorder: from the shelf counts when the pharmacy has them (stock runs out by the day planned),
  else from the order rhythm (a regular buyer gone 20% past its usual interval);
- weakest product: the item whose sales in the territory fell most, last 30 days vs the 30 before.

A sales plan (rep / sales rep) covers pharmacies, warehouses and points of sale; a medical plan
(scientific rep) covers doctors, each with the pharmacies he works with and whether they bought.

Visits are the rep's own pharmacy / doctor visit logs (activity_logs). Sales follow the app's rule."""
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.agreements import Agreements
from models.cycle import Customer_types, Cycle_settings, type_from_name
from models.doctor_calls import DoctorPharmacies
from models.doctors import Doctors
from models.order_items import Order_items
from models.orders import Orders
from models.pharmacies import Pharmacies
from models.products import Products
from services.coaching_brief import BAGHDAD, COUNTED_ORDER_STATUSES, _as_utc
from services.customer_classification import classify, overdue_by_pharmacy, pharmacy_auto
from services.customer_status import active_filter

SETTINGS_DEFAULTS = {
    "freq_A": 3.0, "freq_B": 2.0, "freq_C": 1.0,  # visits per month by tier
    "credit_days": 60.0,  # an invoice older than this is due for collection
    "daily_visits": 20.0,  # a sales rep's calls per day when his profile sets none (15-25)
    "backup_pct": 20.0,  # Auto-Fill adds this share of reserve calls on top (25 -> 5)
    "morning_min": 3.0, "morning_max": 5.0,  # doctors in a medical rep's morning (hospitals, morning clinics)
    "evening_min": 6.0, "evening_max": 8.0,  # doctors in a medical rep's evening (clinics)
}
REORDER_SLACK = 1.2
REORDER_MIN_ORDERS = 3


def day_start_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=BAGHDAD).astimezone(timezone.utc)


def local_day(value) -> Optional[date]:
    v = _as_utc(value)
    return v.astimezone(BAGHDAD).date() if v else None


async def get_settings(db: AsyncSession) -> dict:
    out = dict(SETTINGS_DEFAULTS)
    for key, value in (await db.execute(select(Cycle_settings.key, Cycle_settings.value))).all():
        if key in out and value is not None:
            out[key] = float(value)
    return out


async def territory_accounts(db: AsyncSession, area_ids: Iterable[int]) -> tuple[list, list]:
    """(pharmacies, doctors) lying in these areas: [(id, name, area_id)]; the inactive ones are out of the plans."""
    ids = list(area_ids) or [-1]
    ph = (await db.execute(select(Pharmacies.id, Pharmacies.name, Pharmacies.area_id).where(Pharmacies.area_id.in_(ids), active_filter(Pharmacies)))).all()
    dr = (await db.execute(select(Doctors.id, Doctors.name, Doctors.area_id).where(Doctors.area_id.in_(ids), active_filter(Doctors)))).all()
    return [tuple(r) for r in ph], [tuple(r) for r in dr]


async def rep_visits(db: AsyncSession, rep_user_id: str, since: date) -> tuple[dict, dict]:
    """Per account (kind, id): visits since ``since`` and the day of the last visit ever."""
    counts: Dict[tuple, int] = {}
    last: Dict[tuple, date] = {}
    for typ, pid, did, ts in (await db.execute(
        select(Activity_logs.type, Activity_logs.pharmacy_id, Activity_logs.doctor_id, Activity_logs.timestamp).where(
            Activity_logs.user_id == rep_user_id, Activity_logs.type.in_(("pharmacy_visit", "doctor_visit")))
    )).all():
        key = ("pharmacy", pid) if typ == "pharmacy_visit" else ("doctor", did)
        if key[1] is None:
            continue
        d = local_day(ts)
        if d is None:
            continue
        if d >= since:
            counts[key] = counts.get(key, 0) + 1
        if key not in last or d > last[key]:
            last[key] = d
    return counts, last


async def open_appointments(db: AsyncSession, pharmacy_ids: List[int]) -> List[dict]:
    """Open collection appointments of these pharmacies (the Collections page's rules)."""
    from routers.collections import _resolve_appointments

    if not pharmacy_ids:
        return []
    logs = (await db.execute(select(Activity_logs).where(
        Activity_logs.type == "pharmacy_visit", Activity_logs.collection_date.isnot(None),
        Activity_logs.pharmacy_id.in_(pharmacy_ids)))).scalars().all()
    nearest: Dict[int, dict] = {}  # a customer with two appointments is still one call, at the nearer date
    for r in await _resolve_appointments(db, list(logs)):
        pid = r["log"].pharmacy_id
        if pid not in nearest or r["date"] < nearest[pid]["date"]:
            nearest[pid] = {"pharmacy_id": pid, "pharmacy_name": r["log"].pharmacy_name, "date": r["date"],
                            "number": r["number"], "invoices": r["invoices"]}
    return list(nearest.values())


async def own_appointments_between(db: AsyncSession, rep_user_id: str, first: date, last: date) -> List[dict]:
    """The open collection appointments this rep owns that fall in [first, last], at active pharmacies,
    whatever their area: the ones he set himself, plus those a leave handed to him; minus those a leave
    handed away. One entry per appointment (log_id + its stored date name it)."""
    from models.leaves import AppointmentMoves
    from routers.collections import _resolve_appointments

    pids = {p for (p,) in (await db.execute(select(Activity_logs.pharmacy_id).where(
        Activity_logs.type == "pharmacy_visit", Activity_logs.collection_date.isnot(None),
        Activity_logs.user_id == rep_user_id, Activity_logs.pharmacy_id.isnot(None)).distinct())).all()}
    pids |= {p for (p,) in (await db.execute(select(Activity_logs.pharmacy_id).join(
        AppointmentMoves, AppointmentMoves.log_id == Activity_logs.id).where(
        AppointmentMoves.new_user_id == str(rep_user_id), Activity_logs.pharmacy_id.isnot(None)))).all()}
    if not pids:
        return []
    names = dict((await db.execute(select(Pharmacies.id, Pharmacies.name).where(
        Pharmacies.id.in_(pids), active_filter(Pharmacies)))).all())
    if not names:
        return []
    logs = (await db.execute(select(Activity_logs).where(  # every visit of these pharmacies: the latest one decides
        Activity_logs.type == "pharmacy_visit", Activity_logs.collection_date.isnot(None),
        Activity_logs.pharmacy_id.in_(list(names))))).scalars().all()
    out: List[dict] = []
    for r in await _resolve_appointments(db, list(logs)):
        pid = r["log"].pharmacy_id
        if first <= r["date"] <= last and r["owner_user_id"] == str(rep_user_id) and pid in names:
            out.append({"pharmacy_id": pid, "pharmacy_name": names[pid], "date": r["date"], "log_id": r["log"].id,
                        "original_date": r["original_date"], "number": r["number"], "invoices": r["invoices"]})
    return out


async def own_appointments_on(db: AsyncSession, rep_user_id: str, day: date) -> List[dict]:
    """The open collection appointments this rep owns on ``day`` (see own_appointments_between), one per
    pharmacy: they go into his plan for that day (owner 2026-12-29). An appointment another rep set at
    the same pharmacy is that rep's."""
    out: Dict[int, dict] = {}
    for a in await own_appointments_between(db, rep_user_id, day, day):
        out.setdefault(a["pharmacy_id"], a)
    return list(out.values())


async def customer_types(db: AsyncSession, pharmacies: Iterable[tuple]) -> Dict[int, str]:
    """pharmacy/warehouse/pos for [(id, name, ...)]: a manager's correction, else the name's first word."""
    pharmacies = list(pharmacies)
    fixed = dict((await db.execute(select(Customer_types.pharmacy_id, Customer_types.customer_type).where(
        Customer_types.pharmacy_id.in_([p[0] for p in pharmacies] or [-1])))).all())
    return {p[0]: fixed.get(p[0]) or type_from_name(p[1]) for p in pharmacies}


async def reorder_due(db: AsyncSession, pharmacy_ids: List[int], today: date, day: Optional[date] = None) -> List[dict]:
    """Pharmacies that need an order by ``day``: from the shelf counts when there are any (a product's
    need-by day has come), else regular buyers gone 20% past their usual interval (last 180 days)."""
    from services.shelf_consumption import consumption

    if not pharmacy_ids:
        return []
    day = day or today
    shelf = await consumption(db, pharmacy_ids)
    out = []
    for pid, products in shelf.items():
        due = [p for p in products if p["need_by"] and p["need_by"] <= day.isoformat()]
        if due:
            first = min(due, key=lambda p: p["need_by"])
            out.append({"pharmacy_id": pid, "source": "shelf", "need_by": first["need_by"],
                        "products": [{"product_id": p["product_id"], "name": p["name"], "days_left": p["days_left"]} for p in due]})
    pharmacy_ids = [p for p in pharmacy_ids if p not in shelf]  # counted pharmacies follow their counts only
    if not pharmacy_ids:
        return out
    printed_day = func.coalesce(Orders.printed_at, Orders.created_at)
    days: Dict[int, set] = {}
    for pid, at in (await db.execute(select(Orders.pharmacy_id, printed_day).where(
        Orders.pharmacy_id.in_(pharmacy_ids), Orders.status.in_(COUNTED_ORDER_STATUSES),
        printed_day >= day_start_utc(today - timedelta(days=180))))).all():
        d = local_day(at)
        if d:
            days.setdefault(pid, set()).add(d)
    for pid, ds in days.items():
        ds = sorted(ds)
        if len(ds) < REORDER_MIN_ORDERS:
            continue
        interval = sum((b - a).days for a, b in zip(ds, ds[1:])) / (len(ds) - 1)
        since = (day - ds[-1]).days
        if interval > 0 and since > interval * REORDER_SLACK:
            out.append({"pharmacy_id": pid, "source": "cadence", "days_since": since, "usual_interval": round(interval, 1),
                        "last_order": ds[-1].isoformat()})
    return sorted(out, key=lambda r: (r["source"] != "shelf", r.get("need_by") or "", -(r.get("days_since") or 0)))


async def weakest_product(db: AsyncSession, pharmacy_ids: List[int], today: date) -> Optional[dict]:
    if not pharmacy_ids:
        return None
    printed_day = func.coalesce(Orders.printed_at, Orders.created_at)
    cut, start = day_start_utc(today - timedelta(days=29)), day_start_utc(today - timedelta(days=59))
    now: Dict[int, float] = {}
    prev: Dict[int, float] = {}
    for pid, qty, at in (await db.execute(
        select(Order_items.product_id, Order_items.quantity, printed_day).join(Orders, Orders.id == Order_items.order_id).where(
            Orders.pharmacy_id.in_(pharmacy_ids), Orders.status.in_(COUNTED_ORDER_STATUSES), printed_day >= start)
    )).all():
        at = _as_utc(at)
        bucket = now if at >= cut else prev
        bucket[pid] = bucket.get(pid, 0.0) + float(qty or 0)
    candidates = [(p, now.get(p, 0.0), q) for p, q in prev.items() if q > 0]
    if not candidates:
        return None
    pid, n, p = min(candidates, key=lambda c: (c[1] / c[2], -c[2]))
    name = (await db.execute(select(Products.name).where(Products.id == pid))).scalar()
    return {"product_id": pid, "name": name, "now_qty": n, "prev_qty": p, "change_pct": round((n - p) / p * 100, 1)}


def required_per_month(settings: dict, tier: str) -> int:
    return int(settings.get(f"freq_{tier}", 1))


async def doctor_links(db: AsyncSession, doctor_ids: List[int]) -> Dict[int, List[dict]]:
    """doctor -> pharmacies he works with: added by hand, or in one of his agreements."""
    out: Dict[int, Dict[int, str]] = {}
    for did, pid in (await db.execute(select(DoctorPharmacies.doctor_id, DoctorPharmacies.pharmacy_id).where(
            DoctorPharmacies.doctor_id.in_(doctor_ids or [-1]), DoctorPharmacies.deleted_at.is_(None)))).all():
        out.setdefault(did, {})[pid] = "manual"
    for did, pid in (await db.execute(select(Agreements.doctor_id, Agreements.pharmacy_id).where(
            Agreements.doctor_id.in_(doctor_ids or [-1])).distinct())).all():
        out.setdefault(did, {}).setdefault(pid, "agreement")
    names = dict((await db.execute(select(Pharmacies.id, Pharmacies.name).where(
        Pharmacies.id.in_({p for m in out.values() for p in m} or {-1})))).all())
    return {d: [{"pharmacy_id": p, "name": names.get(p), "source": src} for p, src in sorted(m.items())] for d, m in out.items()}


async def bought_since(db: AsyncSession, pharmacy_ids: Iterable[int], since: date) -> set:
    printed_day = func.coalesce(Orders.printed_at, Orders.created_at)
    return set((await db.execute(select(Orders.pharmacy_id).where(
        Orders.pharmacy_id.in_(list(pharmacy_ids) or [-1]), Orders.status.in_(COUNTED_ORDER_STATUSES),
        printed_day >= day_start_utc(since)).distinct())).scalars().all())


def _coverage(accounts: list, counts: dict, settings: dict) -> dict:
    """accounts: [(kind, id, name, class)] -> how much of the month's visiting is done."""
    visited = sum(1 for akind, cid, _, _ in accounts if counts.get((akind, cid)))
    return {"accounts": len(accounts), "visited": visited, "remaining": len(accounts) - visited,
            "required_visits": sum(required_per_month(settings, c["tier"]) for *_, c in accounts),
            "done_visits": sum(counts.get((akind, cid), 0) for akind, cid, _, _ in accounts)}


def _overdue_priority(accounts: list, last: dict, day: date, settings: dict) -> List[dict]:
    """A / B accounts not visited within their interval (30 days / visits required a month)."""
    out = []
    for akind, cid, name, c in accounts:
        if c["tier"] not in ("A", "B"):
            continue
        gap = 30 / max(required_per_month(settings, c["tier"]), 1)
        lv = last.get((akind, cid))
        if lv is None or (day - lv).days > gap:
            out.append({"kind": akind, "id": cid, "name": name, "code": c["code"], "tier": c["tier"],
                        "loyalty": c["loyalty"], "last_visit": lv.isoformat() if lv else None})
    out.sort(key=lambda a: (a["tier"], a["loyalty"] != "AR", a["last_visit"] or ""))
    return out


async def territory_summaries(db: AsyncSession, rep_user_id: str, groups: List[dict], day: date, settings: dict,
                              auto: Optional[dict] = None, kind: str = "sales") -> Dict[int, dict]:
    """The month overview's numbers for each of the rep's territories ({id, area_ids}), read in one
    pass over all of them: a rep with 19 areas used to pay for 19 territory cards (~300 queries)."""
    today = datetime.now(timezone.utc).astimezone(BAGHDAD).date()
    credit = int(settings["credit_days"])
    pharmacies, doctors = await territory_accounts(db, {a for g in groups for a in g["area_ids"]})
    counts, last = await rep_visits(db, rep_user_id, day.replace(day=1))
    if kind == "sales":
        auto = auto if auto is not None else await pharmacy_auto(db, today, credit)
        cls = await classify(db, "pharmacy", [p[0] for p in pharmacies], today, credit, auto)
        rows = [(area, ("pharmacy", pid, name, cls[pid])) for pid, name, area in pharmacies]
        appts = [a for a in await open_appointments(db, [p[0] for p in pharmacies]) if a["date"] <= day]
        overdue = await overdue_by_pharmacy(db, today, credit)
    else:
        cls = await classify(db, "doctor", [d[0] for d in doctors], today, credit)
        rows = [(area, ("doctor", did, name, cls[did])) for did, name, area in doctors]
        appts, overdue = [], {}
    area_of = {pid: area for pid, _, area in pharmacies}
    out = {}
    for g in groups:
        ids = set(g["area_ids"])
        accounts = [a for area, a in rows if area in ids]
        mine = {a[1] for a in accounts}
        out[g["id"]] = {
            "coverage": _coverage(accounts, counts, settings),
            "overdue_priority": len(_overdue_priority(accounts, last, day, settings)),
            "collections_due": sum(1 for a in appts if area_of.get(a["pharmacy_id"]) in ids),
            "overdue_amount": round(sum(v for p, v in overdue.items() if p in mine), 2) if kind == "sales" else 0.0,
        }
    return out


async def territory_card(db: AsyncSession, rep_user_id: str, area_ids: List[int], day: date, settings: dict,
                         auto: Optional[dict] = None, kind: str = "sales") -> dict:
    today = datetime.now(timezone.utc).astimezone(BAGHDAD).date()
    credit = int(settings["credit_days"])
    pharmacies, doctors = await territory_accounts(db, area_ids)
    auto = auto if auto is not None else await pharmacy_auto(db, today, credit)
    pcls = await classify(db, "pharmacy", [p[0] for p in pharmacies], today, credit, auto)
    dcls = await classify(db, "doctor", [d[0] for d in doctors], today, credit)
    month_start = day.replace(day=1)
    counts, last = await rep_visits(db, rep_user_id, month_start)

    accounts = ([("pharmacy", pid, name, pcls[pid]) for pid, name, _ in pharmacies] if kind == "sales"
                else [("doctor", did, name, dcls[did]) for did, name, _ in doctors])
    coverage = _coverage(accounts, counts, settings)
    overdue_priority = _overdue_priority(accounts, last, day, settings)
    if kind == "medical":
        links = await doctor_links(db, [d[0] for d in doctors])
        bought = await bought_since(db, {l["pharmacy_id"] for ls in links.values() for l in ls}, today - timedelta(days=30))
        return {
            "plan_kind": kind, "coverage": coverage, "overdue_priority": overdue_priority,
            "doctors": [{
                "id": did, "name": name, "code": dcls[did]["code"], "visits_month": counts.get(("doctor", did), 0),
                "last_visit": last[("doctor", did)].isoformat() if ("doctor", did) in last else None,
                "linked_pharmacies": [dict(l, bought_30d=l["pharmacy_id"] in bought) for l in links.get(did, [])],
            } for did, name, _ in doctors],
            "area_pharmacies": [{"id": pid, "name": name} for pid, name, _ in sorted(pharmacies, key=lambda p: p[1] or "")],
        }

    pids = [p[0] for p in pharmacies]
    names = {p[0]: p[1] for p in pharmacies}
    types = await customer_types(db, pharmacies)
    appts = [a for a in await open_appointments(db, pids) if a["date"] <= day]
    overdue = await overdue_by_pharmacy(db, today, credit)
    in_area_overdue = {pid: amt for pid, amt in overdue.items() if pid in names}
    reorder = [dict(r, name=names.get(r["pharmacy_id"]), code=pcls[r["pharmacy_id"]]["code"],
                    customer_type=types[r["pharmacy_id"]]) for r in await reorder_due(db, pids, today, day)]
    return {
        "plan_kind": kind,
        "coverage": coverage,
        "types": {t: sum(1 for v in types.values() if v == t) for t in ("pharmacy", "warehouse", "pos")},
        "overdue_priority": overdue_priority,
        "collections": {
            "appointments": [{"pharmacy_id": a["pharmacy_id"], "name": names.get(a["pharmacy_id"]) or a["pharmacy_name"],
                              "date": a["date"].isoformat(), "number": a["number"],
                              "amount": round(overdue.get(a["pharmacy_id"], 0.0), 2)} for a in appts],
            "overdue_invoices": len(in_area_overdue), "overdue_amount": round(sum(in_area_overdue.values()), 2),
            "overdue_list": sorted(({"pharmacy_id": p, "name": names[p], "amount": round(a, 2), "code": pcls[p]["code"]}
                                    for p, a in in_area_overdue.items()), key=lambda x: -x["amount"]),
        },
        "reorder": reorder,
        "weakest_product": await weakest_product(db, pids, today),
    }

