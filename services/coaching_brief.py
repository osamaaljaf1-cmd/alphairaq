"""The card a manager sees before going out with a rep: how far the rep is on this month's target,
which products lag behind the calendar, which customers of the rep's area owe old debts, and the
development point from their last signed coaching day. Also the rep's pharmacies for the day plan,
the ones with overdue debts first.

Sales follow the app's rule: an order is a sale once printed, on the day it was printed
(statuses printed / delivering / delivered, day = coalesce(printed_at, created_at)); approved
returns of the month are subtracted at the product's price."""
import calendar
import json
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.coaching import Coaching_sessions
from models.debts import Debts
from models.order_items import Order_items
from models.orders import Orders
from models.pharmacies import Pharmacies
from models.products import Products
from models.rep_targets import RepTargets
from models.returns import Returns
from services.area_scope import _areas_for_reps
from services.customer_names import normalize_name
from services.customer_status import active_filter

BAGHDAD = timezone(timedelta(hours=3))
COUNTED_ORDER_STATUSES = ("printed", "delivering", "delivered")
OVERDUE_DAYS = 60  # a debt older than this (by invoice date) counts as overdue
MAX_LAGGING = 3
MAX_OVERDUE = 5


def _as_utc(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):  # SQLite hands coalesce() back as text
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _debt_day(invoice_date: Optional[str], created_at) -> Optional[date]:
    try:
        return date.fromisoformat((invoice_date or "")[:10])
    except ValueError:
        c = _as_utc(created_at)
        return c.astimezone(BAGHDAD).date() if c else None


def month_bounds(year: int, month: int) -> tuple[datetime, datetime]:
    """UTC start/end of a Baghdad calendar month."""
    start = datetime(year, month, 1, tzinfo=BAGHDAD)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=BAGHDAD)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


async def rep_pharmacies(db: AsyncSession, representative_id: int) -> list[tuple[int, str]]:
    """The rep's customers: pharmacies assigned to the rep or lying in the rep's areas."""
    area_ids = await _areas_for_reps(db, [representative_id])
    conds = [Pharmacies.representative_id == representative_id]
    if area_ids:
        conds.append(Pharmacies.area_id.in_(area_ids))
    rows = (await db.execute(select(Pharmacies.id, Pharmacies.name).where(or_(*conds), active_filter(Pharmacies)))).all()
    return [(pid, name or "") for pid, name in rows]


async def build_brief(db: AsyncSession, representative_id: int, now: datetime) -> dict:
    local = now.astimezone(BAGHDAD)
    year, month = local.year, local.month
    start, end = month_bounds(year, month)
    expected_pct = round(local.day / calendar.monthrange(year, month)[1] * 100, 1)

    # --- this month's sales of the rep (printed-date rule) minus approved returns
    printed_day = func.coalesce(Orders.printed_at, Orders.created_at)
    sale_rows = (await db.execute(
        select(Orders.id, Orders.total_amount, Orders.pharmacy_id).where(
            Orders.representative_id == representative_id,
            Orders.status.in_(COUNTED_ORDER_STATUSES),
            printed_day >= start, printed_day < end,
        )
    )).all()
    order_ids = [r[0] for r in sale_rows]
    gross = sum(r[1] or 0 for r in sale_rows)
    sold: dict[int, float] = {}
    bought: dict[int, set[int]] = {}  # pharmacy -> products bought this month
    if order_ids:
        pharmacy_of = {r[0]: r[2] for r in sale_rows}
        for oid, pid, qty in (await db.execute(  # the pieces toward the target count the free bonus too
            select(Order_items.order_id, Order_items.product_id, Order_items.quantity + func.coalesce(Order_items.gift_qty, 0))
            .where(Order_items.order_id.in_(order_ids))
        )).all():
            sold[pid] = sold.get(pid, 0) + (qty or 0)
            bought.setdefault(pharmacy_of.get(oid), set()).add(pid)
    returns_total = 0.0
    for pid, qty, price in (await db.execute(
        select(Returns.product_id, Returns.quantity, Products.price)
        .outerjoin(Products, Products.id == Returns.product_id)
        .where(Returns.status == "approved", Returns.representative_id == representative_id,
               Returns.created_at >= start, Returns.created_at < end)
    )).all():
        returns_total += (price or 0) * (qty or 0)
        if pid is not None:
            sold[pid] = sold.get(pid, 0) - (qty or 0)
    net_sales = gross - returns_total

    # --- targets
    target_amount = None
    product_targets: dict[int, float] = {}
    for row in (await db.execute(select(RepTargets).where(
        RepTargets.representative_id == representative_id, RepTargets.year == year, RepTargets.month == month
    ))).scalars().all():
        if row.product_id is None:
            target_amount = row.target_amount
        elif row.target_qty:
            product_targets[row.product_id] = row.target_qty
    names: dict[int, str] = {}
    if product_targets:
        # as on the Target page: the month's amount is the item quantities x selling price; the
        # overall amount typed by hand counts only when no item has a quantity
        derived = 0.0
        for pid, name, price in (await db.execute(
            select(Products.id, Products.name, Products.price).where(Products.id.in_(list(product_targets)))
        )).all():
            names[pid] = name
            derived += product_targets[pid] * (price or 0)
        if derived > 0:
            target_amount = derived
    target_pct = round(net_sales / target_amount * 100, 1) if target_amount else None

    lagging = []
    peers: dict[int, dict[int, float]] = {}
    if product_targets:
        from services.coaching_insights import median, month_achievement
        peers = (await month_achievement(db, year, month))["products"]
        for pid, tq in product_targets.items():
            achieved = sold.get(pid, 0)
            pct = round(achieved / tq * 100, 1)
            if pct < expected_pct:
                peer_pct = median(v for r, v in peers.get(pid, {}).items() if r != representative_id)
                lagging.append({"product_id": pid, "name": names.get(pid, f"#{pid}"), "target_qty": tq,
                                "achieved_qty": achieved, "pct": pct, "expected_pct": expected_pct, "peer_pct": peer_pct})
        lagging.sort(key=lambda x: (x["pct"] - x["expected_pct"], x["product_id"]))
        lagging = lagging[:MAX_LAGGING]

    # --- the rep's customers and their overdue debts (debts link to customers by name)
    pharmacies = await rep_pharmacies(db, representative_id)
    by_key = {}
    for pid, name in pharmacies:
        by_key.setdefault(normalize_name(name), (pid, name))
    today = local.date()
    overdue: dict[str, dict] = {}
    for cname, remaining, inv_date, created in (await db.execute(
        select(Debts.customer_name, Debts.remaining_amount, Debts.invoice_date, Debts.created_at).where(Debts.remaining_amount > 0.005)
    )).all():
        key = normalize_name(cname)
        if key not in by_key:
            continue
        day = _debt_day(inv_date, created)
        if day is None or (today - day).days <= OVERDUE_DAYS:
            continue
        o = overdue.setdefault(key, {"pharmacy_id": by_key[key][0], "name": by_key[key][1], "overdue_amount": 0.0, "oldest_days": 0})
        o["overdue_amount"] += float(remaining or 0)
        o["oldest_days"] = max(o["oldest_days"], (today - day).days)
    overdue_list = sorted(overdue.values(), key=lambda o: -o["overdue_amount"])

    lag_ids = [l["product_id"] for l in lagging]
    lag_names = {l["product_id"]: l["name"] for l in lagging}
    overdue_by_id = {o["pharmacy_id"]: o["overdue_amount"] for o in overdue_list}
    area_of = dict((await db.execute(
        select(Pharmacies.id, Pharmacies.area_id).where(Pharmacies.id.in_([pid for pid, _ in pharmacies] or [-1]))
    )).all())
    area_pharmacies = [
        {"id": pid, "name": name, "area_id": area_of.get(pid), "overdue_amount": overdue_by_id.get(pid),
         "missing_products": [lag_names[p] for p in lag_ids if p not in bought.get(pid, set())]}
        for pid, name in pharmacies
    ]
    area_pharmacies.sort(key=lambda p: (p["overdue_amount"] is None, -(p["overdue_amount"] or 0), p["name"]))

    # --- the development point of the last signed coaching day
    last = (await db.execute(
        select(Coaching_sessions).where(Coaching_sessions.representative_id == representative_id,
                                        Coaching_sessions.status == "signed_off")
        .order_by(Coaching_sessions.signed_off_at.desc()).limit(1)
    )).scalars().first()
    last_development = None
    if last and last.development_area:
        last_development = {"area": last.development_area, "note": last.development_note, "session_date": last.session_date}

    # --- pre-coaching suggestions: the agreed development point, the weakest skill last time, and
    # a negotiation training waiting to be checked
    suggested_focus: list[str] = []
    if last_development:
        suggested_focus.append(last_development["area"])
    if last:
        from models.coaching import Coaching_visits
        from services.coaching_scoring import summarize
        prev_visits = (await db.execute(select(Coaching_visits).where(Coaching_visits.session_id == last.id))).scalars().all()
        rows = [{"manager_role": v.manager_role, "scores": json.loads(v.scores_json) if v.scores_json else {}}
                for v in prev_visits if v.scanned_at is not None]
        keys = sorted({k for r in rows for k in r["scores"]})
        lowest = summarize(rows, last.route_time_score, keys)["lowest"]
        if lowest and lowest not in suggested_focus:
            suggested_focus.append(lowest)
    from models.coaching import Coaching_trainings
    waiting = (await db.execute(select(Coaching_trainings.topic).where(
        Coaching_trainings.representative_id == representative_id, Coaching_trainings.status == "trained",
        Coaching_trainings.check_session_id.is_(None),
    ))).scalars().all()
    if "negotiation_skill" in waiting and "negotiation" not in suggested_focus:
        suggested_focus.insert(0, "negotiation")
    if waiting:
        suggested_reason = "training_followup"
    elif last_development:
        suggested_reason = "dev_followup"
    elif last is None:
        suggested_reason = None
    else:
        suggested_reason = "low_target" if target_pct is not None and target_pct < expected_pct else None

    return {
        "year": year, "month": month, "expected_pct": expected_pct,
        "target_amount": target_amount, "net_sales": net_sales, "target_pct": target_pct,
        "lagging": lagging,
        "overdue_customers": overdue_list[:MAX_OVERDUE],
        "last_development": last_development,
        "suggested_focus": suggested_focus[:2],
        "suggested_reason": suggested_reason,
        "area_pharmacies": area_pharmacies,
    }


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)
