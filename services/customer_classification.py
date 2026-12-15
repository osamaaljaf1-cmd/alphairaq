"""Customer classification: Tier (A/B/C) + Loyalty (CH/LY/SW/AR/TR), e.g. "A-AR".

Pharmacies are classified from the data, over printed orders (the app's sale rule) of the last 90
days, and a manager may override either part (models/cycle.Customer_classifications):

- Tier: pharmacies ranked by sales; the top 20% are A, the next 30% B, the rest (and those without
  sales) C. Ranked company-wide, so an A means the same thing for every rep.
- Loyalty, first rule that holds:
  AR (at risk)  an overdue debt, sales of the last 45 days under half of the 45 before, or no
                order in 90 days for a customer who bought before;
  TR (trial)    first order ever within the last 90 days, or never ordered;
  SW (switcher) at least 60% of the order lines on bonus / gift / deal;
  CH (champion) tier A and an order in each of the last three 30-day periods;
  LY (loyalist) an order in at least two of those three periods;
  SW otherwise (buys now and then).
Doctors have no sales of their own in the app, so they start as B-LY until a manager sets them."""
import math
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.cycle import LOYALTY_LEVEL, Customer_classifications
from models.debts import Debts
from models.order_items import Order_items
from models.orders import Orders
from models.pharmacies import Pharmacies
from services.coaching_brief import BAGHDAD, COUNTED_ORDER_STATUSES, _as_utc, _debt_day
from services.customer_names import normalize_name
from services.customer_status import active_filter

WINDOW_DAYS = 90
A_SHARE, B_SHARE = 0.2, 0.3
DOCTOR_DEFAULT = ("B", "LY")


def _local_day(value) -> Optional[date]:
    v = _as_utc(value)
    return v.astimezone(BAGHDAD).date() if v else None


def pharmacy_name_keys(name: Optional[str], area: Optional[str]) -> list[str]:
    """A pharmacy's debts may be saved under its name or its name + area ("صيدلية X زيونه")."""
    key = normalize_name(name)
    keys = [key] if key else []
    area_key = normalize_name(area)
    if key and area_key and not key.endswith(area_key):
        keys.append(f"{key} {area_key}")
    return keys


async def overdue_by_pharmacy(db: AsyncSession, today: date, credit_days: int) -> Dict[int, float]:
    """Remaining amount of invoices older than the credit period, per pharmacy (debts link by name)."""
    owners: Dict[str, int] = {}
    for pid, name, area in (await db.execute(select(Pharmacies.id, Pharmacies.name, Pharmacies.area))).all():
        for k in pharmacy_name_keys(name, area):
            owners.setdefault(k, pid)
    out: Dict[int, float] = {}
    for name, remaining, inv_date, created in (await db.execute(
        select(Debts.customer_name, Debts.remaining_amount, Debts.invoice_date, Debts.created_at).where(Debts.remaining_amount > 0.005)
    )).all():
        pid = owners.get(normalize_name(name))
        day = _debt_day(inv_date, created)
        if pid is None or day is None or (today - day).days <= credit_days:
            continue
        out[pid] = out.get(pid, 0.0) + float(remaining or 0)
    return out


async def pharmacy_auto(db: AsyncSession, today: date, credit_days: int) -> Dict[int, dict]:
    """The computed class of every pharmacy: {id: {tier, loyalty, sales_90}}."""
    printed_day = func.coalesce(Orders.printed_at, Orders.created_at)
    since = datetime(today.year, today.month, today.day, tzinfo=BAGHDAD) - timedelta(days=WINDOW_DAYS)
    since_utc = since.astimezone(timezone.utc)

    first: Dict[int, date] = {}
    for pid, first_at in (await db.execute(
        select(Orders.pharmacy_id, func.min(printed_day)).where(
            Orders.status.in_(COUNTED_ORDER_STATUSES), Orders.pharmacy_id.isnot(None)).group_by(Orders.pharmacy_id)
    )).all():
        d = _local_day(first_at)
        if d:
            first[pid] = d

    sales: Dict[int, float] = {}
    recent: Dict[int, float] = {}
    earlier: Dict[int, float] = {}
    periods: Dict[int, set] = {}
    order_owner: Dict[int, int] = {}
    for oid, pid, total, at in (await db.execute(
        select(Orders.id, Orders.pharmacy_id, Orders.total_amount, printed_day).where(
            Orders.status.in_(COUNTED_ORDER_STATUSES), Orders.pharmacy_id.isnot(None), printed_day >= since_utc)
    )).all():
        d = _local_day(at)
        if d is None:
            continue
        age = (today - d).days
        amount = float(total or 0)
        sales[pid] = sales.get(pid, 0.0) + amount
        (recent if age < 45 else earlier)[pid] = (recent if age < 45 else earlier).get(pid, 0.0) + amount
        periods.setdefault(pid, set()).add(min(age // 30, 2))
        order_owner[oid] = pid

    lines: Dict[int, int] = {}
    bonus: Dict[int, int] = {}
    if order_owner:
        for oid, b, gift, deal in (await db.execute(
            select(Order_items.order_id, Order_items.bonus_amount, Order_items.gift_qty, Order_items.has_deal)
            .where(Order_items.order_id.in_(list(order_owner)))
        )).all():
            pid = order_owner[oid]
            lines[pid] = lines.get(pid, 0) + 1
            if (b or 0) > 0 or (gift or 0) > 0 or bool(deal):
                bonus[pid] = bonus.get(pid, 0) + 1

    overdue = await overdue_by_pharmacy(db, today, credit_days)
    ranked = sorted((p for p, v in sales.items() if v > 0), key=lambda p: -sales[p])
    n = len(ranked)
    a_cut = math.ceil(n * A_SHARE)
    b_cut = a_cut + math.ceil(n * B_SHARE)
    tier = {p: ("A" if i < a_cut else "B" if i < b_cut else "C") for i, p in enumerate(ranked)}

    out: Dict[int, dict] = {}
    for (pid,) in (await db.execute(select(Pharmacies.id).where(active_filter(Pharmacies)))).all():
        t = tier.get(pid, "C")
        bought_before = pid in first
        declining = earlier.get(pid, 0) > 0 and recent.get(pid, 0) < 0.5 * earlier[pid]
        if overdue.get(pid) or declining or (bought_before and not sales.get(pid)):
            loyalty = "AR"
        elif not bought_before or (today - first[pid]).days <= WINDOW_DAYS:
            loyalty = "TR"
        elif lines.get(pid) and bonus.get(pid, 0) / lines[pid] >= 0.6:
            loyalty = "SW"
        elif t == "A" and len(periods.get(pid, ())) == 3:
            loyalty = "CH"
        elif len(periods.get(pid, ())) >= 2:
            loyalty = "LY"
        else:
            loyalty = "SW"
        out[pid] = {"tier": t, "loyalty": loyalty, "sales_90": round(sales.get(pid, 0.0), 2)}
    return out


def _entry(customer_id: int, auto_tier: str, auto_loyalty: str, override: Optional[Customer_classifications]) -> dict:
    tier = (override.tier if override and override.tier else auto_tier)
    loyalty = (override.loyalty if override and override.loyalty else auto_loyalty)
    return {
        "customer_id": customer_id, "tier": tier, "loyalty": loyalty, "code": f"{tier}-{loyalty}",
        "loyalty_level": LOYALTY_LEVEL[loyalty], "auto_code": f"{auto_tier}-{auto_loyalty}",
        "overridden": bool(override and (override.tier or override.loyalty)),
    }


async def classify(db: AsyncSession, kind: str, ids: Iterable[int], today: date, credit_days: int,
                   auto: Optional[Dict[int, dict]] = None) -> Dict[int, dict]:
    """The effective class of these customers (override over computed). Pass ``auto`` to reuse
    a pharmacy computation within one request."""
    ids = list(ids)
    overrides = {o.customer_id: o for o in (await db.execute(select(Customer_classifications).where(
        Customer_classifications.kind == kind, Customer_classifications.customer_id.in_(ids or [-1])))).scalars().all()}
    if kind == "pharmacy":
        auto = auto if auto is not None else await pharmacy_auto(db, today, credit_days)
        return {i: _entry(i, auto.get(i, {}).get("tier", "C"), auto.get(i, {}).get("loyalty", "TR"), overrides.get(i)) for i in ids}
    return {i: _entry(i, DOCTOR_DEFAULT[0], DOCTOR_DEFAULT[1], overrides.get(i)) for i in ids}
