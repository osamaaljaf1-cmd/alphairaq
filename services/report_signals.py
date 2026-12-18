"""Smart reports: the five signals (docs/superpowers/specs/2026-11-30-smart-reports-design.md).

Each signal returns alert drafts:
{key, kind, severity, subject_type, subject_id, product_id, area_id, rep_id, reading, suggestion, data, amount}

1. reorder / other_source - a pharmacy's product: from its shelf counts when it has them (stock runs
   out / it bought elsewhere), else from its order rhythm (due ``reorder_slack`` x its usual gap after
   the last order); both warn ``lead_days`` (5) before that date, so the rep gets there before a rival;
2. doctor_gap - a doctor visited on a product (deal visits weigh more) while his pharmacy (the one in
   the report, or one linked to him) has not bought it since;
3. postponing - a customer moved its collection appointment again and again without paying;
4. buying_not_paying - it keeps buying while its payments fell (or an invoice is overdue);
5. area_gap / area_growth - a product reaches far fewer pharmacies of an area than of the others /
   its sales there grew.

Sales follow the app's rule: printed orders, dated by printed_at (Baghdad)."""
import json
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.areas import Areas
from models.collection_appointments import CollectionAppointments
from models.cycle import Customer_types, type_from_name
from models.doctor_calls import DoctorPharmacies
from models.debts import Debts
from models.doctors import Doctors
from models.order_items import Order_items
from models.orders import Orders
from models.payments import Payments
from models.pharmacies import Pharmacies
from models.products import Products
from services.coaching_brief import BAGHDAD, COUNTED_ORDER_STATUSES, _as_utc
from services.customer_classification import overdue_by_pharmacy, pharmacy_name_keys
from services.customer_names import name_sql, normalize_name
from services.customer_status import active_filter

PENDING_STATUSES_EXCLUDED = ("rejected", "refused", "canceled", "cancelled") + COUNTED_ORDER_STATUSES


def money(v: float) -> str:
    return f"{round(v or 0):,}"


def pct(v: float) -> str:
    return f"⁦{round(v)}%⁩"


def local_day(value) -> Optional[date]:
    v = _as_utc(value)
    return v.astimezone(BAGHDAD).date() if v else None


def day_start_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=BAGHDAD).astimezone(timezone.utc)


def draft(kind: str, severity: str, subject_type: str, subject_id: int, key_tail: str, reading: str,
          suggestion: Optional[str], data: dict, *, product_id=None, area_id=None, rep_id=None, amount=None) -> dict:
    return {"key": f"{kind}:{key_tail}", "kind": kind, "severity": severity, "subject_type": subject_type,
            "subject_id": subject_id, "product_id": product_id, "area_id": area_id, "rep_id": rep_id,
            "reading": reading, "suggestion": suggestion, "data": json.dumps(data, ensure_ascii=False, default=str),
            "amount": amount}


class Snapshot:
    """What the signals share: the pharmacies, the products, the counted order lines of the last
    ``history_days`` and the orders still on their way."""

    def __init__(self):
        self.pharmacies: Dict[int, dict] = {}
        self.products: Dict[int, str] = {}
        self.lines: List[tuple] = []  # (pharmacy_id, product_id, day, units, value, order_id)
        self.order_days: Dict[int, List[tuple]] = {}  # pharmacy -> [(day, value)] counted orders
        self.on_way: set = set()  # (pharmacy, product) in an order not printed yet
        self.orders: Dict[int, dict] = {}  # order id -> {pharmacy, day, total, bonus}

    @classmethod
    async def load(cls, db: AsyncSession, today: date, history_days: int, pharmacy_ids: Optional[Iterable[int]] = None) -> "Snapshot":
        b = cls()
        ids = set(pharmacy_ids) if pharmacy_ids is not None else None
        types = dict((await db.execute(select(Customer_types.pharmacy_id, Customer_types.customer_type))).all())
        # an inactive customer raises no alert (services/customer_status.py)
        q = select(Pharmacies.id, Pharmacies.name, Pharmacies.area, Pharmacies.area_id, Pharmacies.representative_id).where(
            active_filter(Pharmacies))
        for pid, name, area, area_id, rep in (await db.execute(q)).all():
            if ids is not None and pid not in ids:
                continue
            b.pharmacies[pid] = {"name": name, "area": area, "area_id": area_id, "rep_id": rep,
                                 "type": types.get(pid) or type_from_name(name), "keys": pharmacy_name_keys(name, area)}
        b.products = dict((await db.execute(select(Products.id, Products.name))).all())
        printed = func.coalesce(Orders.printed_at, Orders.created_at)
        oq = (select(Orders.id, Orders.pharmacy_id, printed, Orders.total_amount, Order_items.product_id,
                     Order_items.quantity, Order_items.gift_qty, Order_items.unit_price, Orders.bonus_total)
              .join(Order_items, Order_items.order_id == Orders.id)
              .where(Orders.status.in_(COUNTED_ORDER_STATUSES), printed >= day_start_utc(today - timedelta(days=history_days))))
        if ids is not None:
            oq = oq.where(Orders.pharmacy_id.in_(ids or {-1}))
        seen_orders = set()
        for oid, pid, at, total, product, qty, gift, price, bonus in (await db.execute(oq)).all():
            d = local_day(at)
            if d is None or pid is None:
                continue
            o = b.orders.setdefault(oid, {"pharmacy": pid, "day": d, "total": float(total or 0), "bonus": bool(bonus and bonus > 0)})
            if gift and gift > 0:
                o["bonus"] = True
            b.lines.append((pid, product, d, float(qty or 0) + float(gift or 0), float(qty or 0) * float(price or 0), oid))
            if oid not in seen_orders:
                seen_orders.add(oid)
                b.order_days.setdefault(pid, []).append((d, float(total or 0)))
        wq = (select(Orders.pharmacy_id, Order_items.product_id).join(Order_items, Order_items.order_id == Orders.id)
              .where(Orders.status.notin_(PENDING_STATUSES_EXCLUDED), Orders.created_at >= day_start_utc(today - timedelta(days=21))))
        b.on_way = {(p, pr) for p, pr in (await db.execute(wq)).all()}
        return b


# ---------------------------------------------------------------- 1. order rhythm

async def open_order_appointments(db: AsyncSession, pharmacy_ids: Iterable[int]) -> Dict[int, dict]:
    """The latest «موعد الطلبية» of each pharmacy with no order after it: {pharmacy: {date, at, rep_id, log_id}}."""
    from models.smart_alerts import OrderAppointments
    from services.report_engine import ensure_tables

    ids = list(pharmacy_ids)
    if not ids:
        return {}
    await ensure_tables(db)  # the Cycle Plan may ask before the job ever ran
    latest: Dict[int, OrderAppointments] = {}
    for a in (await db.execute(select(OrderAppointments).where(OrderAppointments.pharmacy_id.in_(ids)))).scalars().all():
        if a.pharmacy_id not in latest or _as_utc(a.created_at) > _as_utc(latest[a.pharmacy_id].created_at):
            latest[a.pharmacy_id] = a
    if not latest:
        return {}
    ordered: Dict[int, datetime] = {}
    for pid, at in (await db.execute(select(Orders.pharmacy_id, func.max(Orders.created_at)).where(
            Orders.pharmacy_id.in_(list(latest)), Orders.status.notin_(("rejected", "refused", "canceled", "cancelled")))
            .group_by(Orders.pharmacy_id))).all():
        ordered[pid] = _as_utc(at)
    out = {}
    for pid, a in latest.items():
        if ordered.get(pid) is not None and ordered[pid] > _as_utc(a.created_at):
            continue  # it ordered after the promise
        out[pid] = {"date": date.fromisoformat(a.order_date), "at": _as_utc(a.created_at), "rep_id": a.rep_id, "log_id": a.log_id}
    return out


async def order_rhythm(db: AsyncSession, base: Snapshot, today: date, s: dict) -> List[dict]:
    """One reorder alert per pharmacy with its late products (the regular ones from the order rhythm,
    and those its shelf says run out), held while it gave the rep a later order date; other_source
    per product; order_promise when that date passed without an order."""
    from services.shelf_consumption import consumption

    out: List[dict] = []
    pids = [p for p, ph in base.pharmacies.items() if ph["type"] == "pharmacy"]
    shelf = await consumption(db, pids, lead_days=int(s["lead_days"])) if pids else {}
    promised = await open_order_appointments(db, pids)
    late: Dict[int, list] = {}
    shelf_known = set()
    for pid, products in shelf.items():
        ph = base.pharmacies.get(pid)
        if not ph:
            continue
        for p in products:
            shelf_known.add((pid, p["product_id"]))
            name = p.get("name") or base.products.get(p["product_id"]) or "مادة"
            if p.get("other_source"):
                out.append(draft("other_source", "critical", "pharmacy", pid, f"{pid}:{p['product_id']}",
                                 f"{ph['name']}: الرف زاد أكثر من الي وصلها منا من {name} — اشترت من مصدر ثاني",
                                 f"تأكد من سعر {name} وتوفرها عدنا، وشوف منو يجهزها", {"source": "shelf", **_shelf_numbers(p)},
                                 product_id=p["product_id"], area_id=ph["area_id"], rep_id=ph["rep_id"]))
            elif p.get("need_by") and p["need_by"] <= today.isoformat() and (pid, p["product_id"]) not in base.on_way:
                left = p.get("days_left")
                late.setdefault(pid, []).append({**_shelf_numbers(p), "product_id": p["product_id"], "name": name, "source": "shelf",
                                                 "due": _runs_out(today, p), "days_left": None if left is None else max(int(left), 0),
                                                 "text": f"{name} تخلص بالرف بحدود {_runs_out(today, p)}"})

    min_orders, slack, cv_max = int(s["reorder_min_orders"]), float(s["reorder_slack"]), float(s["reorder_regular_cv"])
    lead = int(s["lead_days"])
    since = today - timedelta(days=int(s["reorder_history_days"]))
    days: Dict[tuple, Dict[date, float]] = {}
    for pid, product, d, units, value, _ in base.lines:
        if d < since or (pid, product) in shelf_known:
            continue
        ph = base.pharmacies.get(pid)
        if not ph or ph["type"] != "pharmacy":
            continue
        days.setdefault((pid, product), {})
        days[(pid, product)][d] = days[(pid, product)].get(d, 0.0) + value
    for (pid, product), by_day in days.items():
        ds = sorted(by_day)
        if len(ds) < min_orders or (pid, product) in base.on_way:
            continue
        gaps = [(y - x_).days for x_, y in zip(ds, ds[1:])]
        interval = sum(gaps) / len(gaps)
        if interval <= 0:
            continue
        spread = (sum((g - interval) ** 2 for g in gaps) / len(gaps)) ** 0.5 / interval
        if spread > cv_max:
            continue  # not a regular buy: its gaps vary too much to expect a date
        gone = (today - ds[-1]).days
        due = ds[-1] + timedelta(days=round(interval * slack))
        if today < due - timedelta(days=lead):
            continue  # not yet within the warning window before its expected date
        name = base.products.get(product) or "مادة"
        left = (due - today).days
        late.setdefault(pid, []).append({"product_id": product, "name": name, "source": "cadence",
                                         "usual_interval": round(interval, 1), "days_since": gone, "last_order": ds[-1].isoformat(),
                                         "due": due.isoformat(), "days_left": left,
                                         "avg_value": round(sum(by_day.values()) / len(by_day)),
                                         "text": f"{name} كل {round(interval)} يوم، صارلها {gone}"
                                                 + (f" (موعدها بعد {left} يوم)" if left > 0 else "")})

    for pid, items in late.items():
        ph = base.pharmacies[pid]
        held = promised.get(pid)
        if held and held["date"] >= today:
            continue  # the pharmacy gave a later date: wait for it
        items.sort(key=lambda i: -(i.get("avg_value") or 0))
        value = sum(i.get("avg_value") or 0 for i in items)
        n = f"{len(items)} {'مادة' if len(items) == 1 else 'مواد'}"
        overdue = any((i.get("days_left") or 0) <= 0 for i in items)
        soonest = min((i["days_left"] for i in items if i.get("days_left") is not None), default=0)
        head = f"فات موعد طلب {n}" if overdue else f"قرب موعد طلب {n} (خلال {soonest} يوم)"
        out.append(draft("reorder", "warning", "pharmacy", pid, str(pid),
                         f"{ph['name']}: {head} — " + "، ".join(i["text"] for i in items[:4])
                         + ("…" if len(items) > 4 else ""),
                         f"زيارة لـ{ph['name']} وأخذ طلبية ({'، '.join(i['name'] for i in items[:3])})"
                         + ("" if overdue else " قبل لا تشتري من شركة ثانية"),
                         {"products": items, "value": round(value), "past_due": overdue},
                         product_id=items[0]["product_id"] if len(items) == 1 else None,
                         area_id=ph["area_id"], rep_id=ph["rep_id"], amount=round(value) or None))

    for pid, a in promised.items():
        ph = base.pharmacies.get(pid)
        if not ph or a["date"] >= today:
            continue
        out.append(draft("order_promise", "warning", "pharmacy", pid, str(pid),
                         f"{ph['name']} وعدت بطلبية يوم {a['date']} وما طلبت",
                         f"زيارة لـ{ph['name']} وسؤالها شنو السبب (سعر، توفر، منافس؟)",
                         {"order_date": a["date"].isoformat(), "promised_at": a["at"].isoformat(), "late_days": (today - a["date"]).days},
                         area_id=ph["area_id"], rep_id=a["rep_id"] or ph["rep_id"]))
    return out


def _shelf_numbers(p: dict) -> dict:
    return {k: p.get(k) for k in ("rate_per_day", "prev_rate_per_day", "stock_now", "days_left", "need_by", "last_count", "last_count_at")}


def _runs_out(today: date, p: dict) -> str:
    if p.get("days_left") is None:
        return "قريب"
    return (today + timedelta(days=max(int(p["days_left"]), 0))).isoformat()


# ---------------------------------------------------------------- 2. doctor -> pharmacy

async def doctor_gap(db: AsyncSession, base: Snapshot, today: date, s: dict, pharmacy_ids: Optional[set] = None) -> List[dict]:
    window, wait = int(s["gap_window_days"]), int(s["gap_wait_days"])
    need, deal_w = float(s["gap_visits"]), float(s["gap_deal_weight"])
    visits = (await db.execute(select(Activity_logs).where(
        Activity_logs.type == "doctor_visit", Activity_logs.item_id.isnot(None), Activity_logs.doctor_id.isnot(None),
        Activity_logs.timestamp >= day_start_utc(today - timedelta(days=window))))).scalars().all()
    groups: Dict[tuple, list] = {}
    for v in visits:
        groups.setdefault((v.doctor_id, v.item_id), []).append(v)
    if not groups:
        return []
    doctor_ids = {d for d, _ in groups}
    links: Dict[int, set] = {}
    for did, pid in (await db.execute(select(DoctorPharmacies.doctor_id, DoctorPharmacies.pharmacy_id).where(
            DoctorPharmacies.doctor_id.in_(doctor_ids), DoctorPharmacies.deleted_at.is_(None)))).all():
        links.setdefault(did, set()).add(pid)
    doctors = dict((await db.execute(select(Doctors.id, Doctors.name).where(Doctors.id.in_(doctor_ids)))).all())
    bought: Dict[tuple, date] = {}  # (pharmacy, product) -> the last day it bought
    for pid, product, d, *_ in base.lines:
        k = (pid, product)
        bought[k] = max(bought.get(k, d), d)

    out = []
    for (did, product), vs in groups.items():
        vs.sort(key=lambda v: _as_utc(v.timestamp))
        weight = sum(deal_w if v.visit_type == "deal" else 1.0 for v in vs)
        first = local_day(vs[0].timestamp)
        if weight < need or first is None or (today - first).days < wait:
            continue
        watch: Dict[int, str] = {}
        for v in vs:
            if v.pharmacy_id:
                watch[v.pharmacy_id] = "report"
        for pid in links.get(did, set()):
            watch.setdefault(pid, "link")
        has_deal = any(v.visit_type == "deal" for v in vs)
        name = base.products.get(product) or vs[-1].item_name or "مادة"
        doctor = doctors.get(did) or vs[-1].doctor_name or "الطبيب"
        for pid, source in watch.items():
            if pharmacy_ids is not None and pid not in pharmacy_ids:
                continue
            ph = base.pharmacies.get(pid)
            if not ph:
                continue
            b = bought.get((pid, product))
            if b is not None and b >= first:
                continue
            out.append(draft(
                "doctor_gap", "critical" if has_deal else "warning", "doctor", did, f"{did}:{product}:{pid}",
                f"{doctor if doctor.startswith('د') else 'د. ' + doctor} انزار {len(vs)} مرات على {name} (آخرها {local_day(vs[-1].timestamp)})"
                f"{' بيها ديل' if has_deal else ''}، و{ph['name']} ما سحبت {name} من {first}",
                f"تأكد من توفر {name} بـ{ph['name']} وسعرها",
                {"doctor_id": did, "doctor_name": doctor, "pharmacy_id": pid, "pharmacy_name": ph["name"], "pharmacy_source": source,
                 "visits": len(vs), "weight": weight, "deal": has_deal, "first_visit": first.isoformat(),
                 "last_visit": local_day(vs[-1].timestamp).isoformat(), "scientific_rep_id": vs[-1].rep_id},
                product_id=product, area_id=ph["area_id"], rep_id=ph["rep_id"]))
    return out


# ---------------------------------------------------------------- payments per pharmacy

async def payments_by_pharmacy(db: AsyncSession, base: Snapshot, since: date) -> Dict[int, List[tuple]]:
    owner: Dict[str, int] = {}
    for pid, ph in base.pharmacies.items():
        for k in ph["keys"]:
            owner.setdefault(k, pid)
    out: Dict[int, List[tuple]] = {}
    q = select(Payments.customer_name, Payments.created_at, Payments.net_received).where(
        (Payments.status.is_(None)) | (Payments.status != "canceled"), Payments.created_at >= day_start_utc(since))
    if len(base.pharmacies) <= 50:  # one pharmacy (a refresh / the order screen): only its names
        q = q.where(name_sql(Payments.customer_name).in_(list(owner) or ["-"]))
    for name, at, amount in (await db.execute(q)).all():
        pid = owner.get(normalize_name(name))
        if pid is not None and at is not None:
            out.setdefault(pid, []).append((_as_utc(at), float(amount or 0)))
    return out


async def remaining_by_pharmacy(db: AsyncSession, base: Snapshot) -> Dict[int, float]:
    owner: Dict[str, int] = {}
    for pid, ph in base.pharmacies.items():
        for k in ph["keys"]:
            owner.setdefault(k, pid)
    out: Dict[int, float] = {}
    q = select(Debts.customer_name, Debts.remaining_amount).where(Debts.remaining_amount > 0.005)
    if len(base.pharmacies) <= 50:
        q = q.where(name_sql(Debts.customer_name).in_(list(owner) or ["-"]))
    for name, rem in (await db.execute(q)).all():
        pid = owner.get(normalize_name(name))
        if pid is not None:
            out[pid] = out.get(pid, 0.0) + float(rem or 0)
    return out


# ---------------------------------------------------------------- 3. postponing

async def postponing(db: AsyncSession, base: Snapshot, today: date, s: dict) -> List[dict]:
    from routers.collections import _invoice_list, ensure_appointments_table

    await ensure_appointments_table(db)
    q = select(Activity_logs).where(Activity_logs.type == "pharmacy_visit", Activity_logs.visit_type == "debt_follow_up",
                                    Activity_logs.pharmacy_id.isnot(None), Activity_logs.timestamp >= day_start_utc(today - timedelta(days=365)))
    logs = [l for l in (await db.execute(q)).scalars().all() if l.pharmacy_id in base.pharmacies]
    if not logs:
        return []
    latest_date: Dict[int, date] = {}
    for log_id, d in (await db.execute(select(CollectionAppointments.log_id, CollectionAppointments.collection_date).where(
            CollectionAppointments.log_id.in_([l.id for l in logs])))).all():
        if d and (log_id not in latest_date or d > latest_date[log_id]):
            latest_date[log_id] = d
    pays = await payments_by_pharmacy(db, base, today - timedelta(days=400))
    owed = await remaining_by_pharmacy(db, base)
    by_ph: Dict[int, list] = {}
    for l in logs:
        by_ph.setdefault(l.pharmacy_id, []).append(l)
    need = int(s["postpone_count"])
    out = []
    for pid, ls in by_ph.items():
        if owed.get(pid, 0) <= 0.005:
            continue
        last_paid = max((t for t, _ in pays.get(pid, [])), default=None)
        chain = sorted([l for l in ls if l.timestamp is not None and (last_paid is None or _as_utc(l.timestamp) > last_paid)],
                       key=lambda l: _as_utc(l.timestamp))
        moved, dates = 0, []
        for a, b in zip(chain, chain[1:]):
            due = latest_date.get(a.id) or a.collection_date
            if due is not None and local_day(b.timestamp) > due:
                moved += 1
                dates.append(due.isoformat())
        if moved < need:
            continue
        ph = base.pharmacies[pid]
        last_due = latest_date.get(chain[-1].id) or chain[-1].collection_date
        out.append(draft("postponing", "critical", "pharmacy", pid, str(pid),
                         f"{ph['name']} أجّلت موعد السداد {moved} مرات ورا بعض ({'، '.join(dates)}) — يوجد خطر عدم الالتزام بالسداد",
                         "متابعة من المشرف ومراجعة شروط الدفع قبل أي طلبية جديدة",
                         {"postponements": moved, "missed_dates": dates, "next_date": last_due.isoformat() if last_due else None,
                          "remaining": round(owed.get(pid, 0)), "last_payment": last_paid.isoformat() if last_paid else None},
                         area_id=ph["area_id"], rep_id=ph["rep_id"], amount=round(owed.get(pid, 0))))
    return out


# ---------------------------------------------------------------- 4. buying without paying

BNP_TEXT = "الزبون يشتري ولا يسدد — يرجى عدم إعطاء بونص لحين التسديد"


async def buying_not_paying(db: AsyncSession, base: Snapshot, today: date, s: dict, credit_days: int) -> List[dict]:
    w = int(s["bnp_window_days"])
    now_from, before_from = today - timedelta(days=w - 1), today - timedelta(days=2 * w - 1)
    pays = await payments_by_pharmacy(db, base, before_from)
    overdue = await overdue_by_pharmacy(db, today, credit_days)
    owed = await remaining_by_pharmacy(db, base)
    out = []
    for pid, ph in base.pharmacies.items():
        if owed.get(pid, 0) <= 0.005:
            continue
        orders = base.order_days.get(pid, [])
        buy_now = sum(v for d, v in orders if d >= now_from)
        buy_before = sum(v for d, v in orders if before_from <= d < now_from)
        if buy_now <= 0 or buy_now < buy_before:
            continue
        pay_now = sum(a for t, a in pays.get(pid, []) if local_day(t) >= now_from)
        pay_before = sum(a for t, a in pays.get(pid, []) if before_from <= local_day(t) < now_from)
        late = overdue.get(pid, 0.0)
        dropped = pay_before > 0 and pay_now < float(s["bnp_pay_drop"]) * pay_before
        if not dropped and late <= 0.005:
            continue
        why = f"تسديده نزل من {money(pay_before)} إلى {money(pay_now)}" if dropped else f"وعليه {money(late)} متأخرة أكثر من {credit_days} يوم"
        out.append(draft("buying_not_paying", "critical", "pharmacy", pid, str(pid),
                         f"{ph['name']}: سحب {money(buy_now)} د.ع بآخر {w} يوم (قبلها {money(buy_before)})، {why}",
                         BNP_TEXT,
                         {"window_days": w, "bought_now": round(buy_now), "bought_before": round(buy_before),
                          "paid_now": round(pay_now), "paid_before": round(pay_before), "overdue": round(late),
                          "remaining": round(owed.get(pid, 0)), "warning": BNP_TEXT},
                         area_id=ph["area_id"], rep_id=ph["rep_id"], amount=round(late or owed.get(pid, 0))))
    return out


# ---------------------------------------------------------------- 5. product x area

async def area_products(db: AsyncSession, base: Snapshot, today: date, s: dict) -> dict:
    """The reach matrix: {areas: {id: {name, pharmacies}}, cells: {(area, product): {...}}, products: {...}}."""
    w = int(s["area_window_days"])
    now_from, before_from = today - timedelta(days=w - 1), today - timedelta(days=2 * w - 1)
    area_names = dict((await db.execute(select(Areas.id, Areas.name))).all())
    members: Dict[int, set] = {}
    for pid, ph in base.pharmacies.items():
        if ph["type"] == "pharmacy" and ph["area_id"]:
            members.setdefault(ph["area_id"], set()).add(pid)
    buyers: Dict[tuple, set] = {}
    sales_now: Dict[tuple, float] = {}
    sales_before: Dict[tuple, float] = {}
    for pid, product, d, units, value, _ in base.lines:
        ph = base.pharmacies.get(pid)
        if not ph or ph["type"] != "pharmacy" or not ph["area_id"]:
            continue
        k = (ph["area_id"], product)
        if d >= now_from:
            buyers.setdefault(k, set()).add(pid)
            sales_now[k] = sales_now.get(k, 0.0) + value
        elif d >= before_from:
            sales_before[k] = sales_before.get(k, 0.0) + value
    total_ph = sum(len(m) for m in members.values())
    products = {p for _, p in buyers}
    prod_buyers = {p: sum(len(b) for (a, pp), b in buyers.items() if pp == p) for p in products}
    cells = {}
    for a, m in members.items():
        for p in products:
            nb = len(buyers.get((a, p), ()))
            others_ph = total_ph - len(m)
            others_avg = (prod_buyers[p] - nb) / others_ph if others_ph > 0 else None
            cells[(a, p)] = {"buyers": nb, "pharmacies": len(m), "reach": nb / len(m) if m else 0.0,
                             "others_reach": others_avg, "sales_now": round(sales_now.get((a, p), 0.0)),
                             "sales_before": round(sales_before.get((a, p), 0.0))}
    return {"areas": {a: {"name": area_names.get(a) or f"منطقة {a}", "pharmacies": len(m)} for a, m in members.items()},
            "products": {p: {"name": base.products.get(p) or f"مادة {p}", "reach": prod_buyers[p] / total_ph if total_ph else 0.0}
                         for p in products},
            "cells": cells, "members": members, "buyers": buyers}


async def area_signals(db: AsyncSession, base: Snapshot, today: date, s: dict) -> List[dict]:
    m = await area_products(db, base, today, s)
    ratio, min_ph, growth = float(s["area_gap_ratio"]), int(s["area_min_pharmacies"]), float(s["area_growth_pct"])
    out = []
    for (a, p), c in m["cells"].items():
        area, prod = m["areas"][a], m["products"][p]
        if c["pharmacies"] >= min_ph and prod["reach"] >= 0.10 and c["others_reach"] and c["reach"] < ratio * c["others_reach"]:
            missing = sorted(m["members"][a] - m["buyers"].get((a, p), set()))
            out.append(draft("area_gap", "warning", "area", a, f"{a}:{p}",
                             f"{prod['name']} توصل لـ{pct(c['reach'] * 100)} من صيدليات {area['name']}، ومعدل باقي المناطق {pct(c['others_reach'] * 100)} — يوجد فرص ضائعة ({len(missing)} صيدلية ما تشتريها)",
                             f"عرض أو حملة لـ{prod['name']} بمنطقة {area['name']}",
                             {**c, "missing": [{"id": i, "name": base.pharmacies[i]["name"]} for i in missing[:60]]},
                             product_id=p, area_id=a, amount=None))
        if c["sales_before"] > 0 and c["sales_now"] >= c["sales_before"] * (1 + growth / 100):
            up = (c["sales_now"] - c["sales_before"]) / c["sales_before"] * 100
            out.append(draft("area_growth", "positive", "area", a, f"{a}:{p}",
                             f"تطور بالمنطقة: مبيعات {prod['name']} بـ{area['name']} صعدت {pct(up)} ({money(c['sales_before'])} ← {money(c['sales_now'])})",
                             None, c, product_id=p, area_id=a, amount=c["sales_now"]))
    return out


# ---------------------------------------------------------------- credit limit

DEFAULT_CREDIT_LIMIT = 1_000_000  # the backfilled default: treated as "not set" (owner, option A)


async def credit_limit(db: AsyncSession, base: Snapshot, today: date, s: dict) -> List[dict]:
    limits = {pid: lim for pid, lim in (await db.execute(select(Pharmacies.id, Pharmacies.credit_limit).where(
        Pharmacies.id.in_(list(base.pharmacies) or [-1])))).all()
        if lim is not None and lim > 0 and abs(lim - DEFAULT_CREDIT_LIMIT) > 0.5}
    if not limits:
        return []
    owed = await remaining_by_pharmacy(db, base)
    warn = float(s["credit_warn_pct"]) / 100
    out = []
    for pid, lim in limits.items():
        debt = owed.get(pid, 0.0)
        if debt < warn * lim:
            continue
        ph = base.pharmacies[pid]
        over = debt >= lim
        out.append(draft("credit_limit", "critical" if over else "warning", "pharmacy", pid, str(pid),
                         f"{ph['name']}: دينها {money(debt)} من سقف {money(lim)} ({pct(debt / lim * 100)})"
                         + (" — عبرت السقف" if over else " — قربت من السقف"),
                         "لا طلبية جديدة بالدين قبل تسديد" if over else "تحصيل قبل الطلبية الجاية",
                         {"debt": round(debt), "limit": round(lim), "used_pct": round(debt / lim * 100, 1)},
                         area_id=ph["area_id"], rep_id=ph["rep_id"], amount=round(debt)))
    return out


# ---------------------------------------------------------------- returns

async def returns_rates(db: AsyncSession, base: Snapshot, today: date, s: dict) -> dict:
    """Approved returns value / sales value over the window, per pharmacy, area and rep."""
    from models.returns import Returns

    w = int(s["returns_window_days"])
    since = today - timedelta(days=w - 1)
    sold_ph: Dict[int, float] = {}
    for pid, product, d, units, value, _ in base.lines:
        if d >= since:
            sold_ph[pid] = sold_ph.get(pid, 0.0) + value
    prices = {i: float(p or 0) for i, p in (await db.execute(select(Products.id, Products.price))).all()}
    ret_ph: Dict[int, float] = {}
    ret_rep: Dict[int, float] = {}
    for pid, rid, product, qty in (await db.execute(select(Returns.pharmacy_id, Returns.representative_id, Returns.product_id, Returns.quantity).where(
            Returns.status == "approved", Returns.created_at >= day_start_utc(since)))).all():
        v = prices.get(product, 0.0) * float(qty or 0)
        if pid in base.pharmacies:
            ret_ph[pid] = ret_ph.get(pid, 0.0) + v
        if rid:
            ret_rep[rid] = ret_rep.get(rid, 0.0) + v
    sold_rep: Dict[int, float] = {}
    for pid, v in sold_ph.items():
        r = base.pharmacies.get(pid, {}).get("rep_id")
        if r:
            sold_rep[r] = sold_rep.get(r, 0.0) + v
    sold_area: Dict[int, float] = {}
    ret_area: Dict[int, float] = {}
    for pid, v in sold_ph.items():
        a = base.pharmacies.get(pid, {}).get("area_id")
        if a:
            sold_area[a] = sold_area.get(a, 0.0) + v
    for pid, v in ret_ph.items():
        a = base.pharmacies.get(pid, {}).get("area_id")
        if a:
            ret_area[a] = ret_area.get(a, 0.0) + v
    total_sold, total_ret = sum(sold_ph.values()), sum(ret_ph.values())

    def table(ret, sold):
        return {k: {"returns": round(v), "sales": round(sold.get(k, 0.0)),
                    "rate": round(v / sold[k] * 100, 1) if sold.get(k) else None} for k, v in ret.items()}

    return {"window_days": w, "company_rate": round(total_ret / total_sold * 100, 2) if total_sold else None,
            "pharmacies": table(ret_ph, sold_ph), "areas": table(ret_area, sold_area), "reps": table(ret_rep, sold_rep)}


async def returns_signals(db: AsyncSession, base: Snapshot, today: date, s: dict, rates: Optional[dict] = None) -> List[dict]:
    rates = rates or await returns_rates(db, base, today, s)
    company = rates["company_rate"]
    if not company:
        return []
    ratio, min_v = float(s["returns_ratio"]), float(s["returns_min_value"])
    area_names = dict((await db.execute(select(Areas.id, Areas.name))).all())
    out = []
    for pid, r in rates["pharmacies"].items():
        if r["rate"] is not None and r["rate"] >= ratio * company and r["returns"] >= min_v:
            ph = base.pharmacies[pid]
            out.append(draft("returns_high", "warning", "pharmacy", pid, f"p{pid}",
                             f"{ph['name']}: مرتجعها {pct(r['rate'])} من مشترياتها ({money(r['returns'])} د.ع) — معدل الشركة {pct(company)}",
                             "شوف سبب المرتجع (صلاحية، تحميل زايد، جودة) قبل الطلبية الجاية", {**r, "company_rate": company},
                             area_id=ph["area_id"], rep_id=ph["rep_id"], amount=r["returns"]))
    for a, r in rates["areas"].items():
        if r["rate"] is not None and r["rate"] >= ratio * company and r["returns"] >= min_v:
            out.append(draft("returns_high", "warning", "area", a, f"a{a}",
                             f"منطقة {area_names.get(a, a)}: المرتجع {pct(r['rate'])} من المبيعات ({money(r['returns'])} د.ع) — معدل الشركة {pct(company)}",
                             "راجع مرتجعات المنطقة: أي مواد وأي صيدليات", {**r, "company_rate": company}, area_id=a, amount=r["returns"]))
    return out


# ---------------------------------------------------------------- bonus dependence

async def bonus_signals(db: AsyncSession, base: Snapshot, today: date, s: dict) -> List[dict]:
    since = today - timedelta(days=180)
    per: Dict[int, list] = {}
    for o in base.orders.values():
        if o["day"] >= since:
            per.setdefault(o["pharmacy"], []).append(o)
    share_min = float(s["bonus_share"])
    out = []
    for pid, orders in per.items():
        ph = base.pharmacies.get(pid)
        if not ph or ph["type"] != "pharmacy" or len(orders) < 4:
            continue
        with_b = [o["total"] for o in orders if o["bonus"]]
        without = [o["total"] for o in orders if not o["bonus"]]
        share = len(with_b) / len(orders)
        data = {"orders": len(orders), "with_bonus": len(with_b), "without_bonus": len(without),
                "avg_with": round(sum(with_b) / len(with_b)) if with_b else None,
                "avg_without": round(sum(without) / len(without)) if without else None}
        if share >= share_min:
            out.append(draft("bonus_only", "warning", "pharmacy", pid, str(pid),
                             f"{ph['name']}: {len(with_b)} من {len(orders)} طلبيات ببونص — تشتري بس بالبونص",
                             "جرّب طلبية بدون بونص، أو اربط البونص بكمية أكبر", data,
                             area_id=ph["area_id"], rep_id=ph["rep_id"], amount=data["avg_with"]))
        elif len(with_b) >= 2 and len(without) >= 2 and data["avg_without"] >= 0.8 * data["avg_with"]:
            out.append(draft("bonus_not_needed", "positive", "pharmacy", pid, str(pid),
                             f"{ph['name']}: معدل طلبيتها بدون بونص {money(data['avg_without'])} وببونص {money(data['avg_with'])} — البونص ما يفرق عندها",
                             "ممكن تقلل البونص لهاي الصيدلية وتوفر الهامش", data,
                             area_id=ph["area_id"], rep_id=ph["rep_id"]))
    return out


# ---------------------------------------------------------------- a new customer that did not come back

async def new_customer_lost(db: AsyncSession, base: Snapshot, today: date, s: dict) -> List[dict]:
    printed = func.coalesce(Orders.printed_at, Orders.created_at)
    rows = (await db.execute(select(Orders.pharmacy_id, func.min(printed), func.count(Orders.id)).where(
        Orders.status.in_(COUNTED_ORDER_STATUSES), Orders.pharmacy_id.in_(list(base.pharmacies) or [-1]))
        .group_by(Orders.pharmacy_id))).all()
    wait = int(s["new_customer_days"])
    out = []
    for pid, first, n in rows:
        d = local_day(first)
        if d is None or n != 1 or (today - d).days > 120 or (today - d).days < wait:
            continue
        ph = base.pharmacies[pid]
        if ph["type"] != "pharmacy":
            continue
        out.append(draft("new_customer_lost", "warning", "pharmacy", pid, str(pid),
                         f"{ph['name']}: زبون جديد طلب أول مرة يوم {d} وصارله {(today - d).days} يوم ما رجع",
                         "زيارة متابعة: شلون جانت الطلبية الأولى؟ (سعر، توصيل، بونص)",
                         {"first_order": d.isoformat(), "days_since": (today - d).days},
                         area_id=ph["area_id"], rep_id=ph["rep_id"]))
    return out


# ---------------------------------------------------------------- doctor visits that need a manager's look

REVIEW_FLAG_WORDS = {"outside_radius": "بعيدة عن العيادة", "under_10_min": "بفرق أقل من {g} دقايق",
                     "late": "إرسال متأخر", "weak_gps": "GPS ضعيف"}


async def visit_review(db: AsyncSession, today: date, s: dict) -> List[dict]:
    """One alert per medical rep: his submitted doctor calls of the last 7 days that carry a review
    flag (services/doctor_calls.py compute_flags). It closes by itself once none is left in the window."""
    from models.doctor_calls import DoctorCalls
    from models.representatives import Representatives
    from services.doctor_calls import get_settings as call_settings

    window = int(s.get("review_window_days", 7))
    since = today - timedelta(days=window - 1)
    rows = (await db.execute(select(DoctorCalls.rep_id, DoctorCalls.flags).where(
        DoctorCalls.status == "submitted", DoctorCalls.planned_date >= since,
        DoctorCalls.flags.isnot(None), DoctorCalls.flags != ""))).all()
    if not rows:
        return []
    gap = int((await call_settings(db))["call_min_gap_min"])
    per_rep: Dict[int, Dict[str, int]] = {}
    totals: Dict[int, int] = {}
    for rep_id, flags in rows:
        totals[rep_id] = totals.get(rep_id, 0) + 1
        counts = per_rep.setdefault(rep_id, {})
        for f in flags.split(","):
            if f:
                counts[f] = counts.get(f, 0) + 1
    names = dict((await db.execute(select(Representatives.id, Representatives.name).where(Representatives.id.in_(list(totals))))).all())
    out = []
    for rep_id, n in totals.items():
        counts = per_rep[rep_id]
        parts = [f"{c} {REVIEW_FLAG_WORDS.get(f, f).format(g=gap)}" for f, c in sorted(counts.items(), key=lambda x: -x[1])]
        out.append(draft(
            "visit_review", "warning", "rep", rep_id, str(rep_id),
            f"{names.get(rep_id) or 'مندوب'}: {n} زيارة طبيب تحتاج مراجعة بآخر {window} أيام ({'، '.join(parts)})",
            "افتح الزيارات وشوف التقرير، وإذا بيها غلط افتحها (Unlock) بسبب",
            {"flagged_visits": n, "since": since.isoformat(), "outside_radius": counts.get("outside_radius", 0),
             "under_10_min": counts.get("under_10_min", 0), "late": counts.get("late", 0), "weak_gps": counts.get("weak_gps", 0)},
            rep_id=rep_id))
    return out


async def doctor_behind(db: AsyncSession, today: date, s: dict) -> List[dict]:
    """One alert per medical rep (instruction 8): his A/B doctors behind the visits their class asks
    for, by the share of the month gone (services/doctor_kpis). Only after day ``doctor_behind_after_day``;
    before it, or once every A/B doctor is on track, the alert closes by itself."""
    from services import doctor_kpis

    if today.day <= int(s.get("doctor_behind_after_day", 10)):
        return []
    reps = await doctor_kpis.medical_reps(db)
    if not reps:
        return []
    k = await doctor_kpis.compute(db, reps, today.year, today.month, today)
    out = []
    for row in k["reps"]:
        parts, behind = [], 0
        for t in ("A", "B"):
            b = row["by_tier"][t]
            late = b["doctors"] - b["met"]
            if late > 0:
                behind += late
                parts.append(f"{late} من {b['doctors']} فئة {t}")
        if not behind:
            continue
        out.append(draft(
            "doctor_behind", "warning", "rep", row["rep_id"], str(row["rep_id"]),
            f"{row['rep_name'] or 'مندوب'}: {behind} طبيب A/B متأخرين على زياراتهم هذا الشهر ({'، '.join(parts)})",
            "حط الأطباء المتأخرين بخطة الأيام الجاية، وابدأ بفئة A",
            {"behind": behind, "month": k["month"], "expected_pct": k["expected_pct"],
             "by_tier": {t: row["by_tier"][t] for t in ("A", "B")}},
            rep_id=row["rep_id"]))
    return out


async def doctor_integrity(db: AsyncSession, today: date, s: dict) -> List[dict]:
    """One alert per medical rep (instruction 8): over the last ``doctor_integrity_days`` days, with at
    least ``doctor_integrity_min_calls`` submitted calls, the share within the clinic radius or the share
    sent the same day is below ``doctor_integrity_pct``."""
    from models.doctor_calls import DoctorCalls
    from services import doctor_kpis
    from services.doctor_calls import get_settings as call_settings

    days = int(s.get("doctor_integrity_days", 14))
    goal = float(s.get("doctor_integrity_pct", 70))
    least = int(s.get("doctor_integrity_min_calls", 5))
    since = today - timedelta(days=days - 1)
    reps = {r.id: r.name for r in await doctor_kpis.medical_reps(db)}
    if not reps:
        return []
    radius = float((await call_settings(db))["call_radius_m"])
    rows = (await db.execute(select(DoctorCalls.rep_id, DoctorCalls.distance_to_doctor_m, DoctorCalls.is_late).where(
        DoctorCalls.rep_id.in_(list(reps)), DoctorCalls.status == "submitted",
        DoctorCalls.planned_date >= since, DoctorCalls.planned_date <= today))).all()
    per: Dict[int, list] = {}
    for rid, dist, late in rows:
        per.setdefault(rid, []).append((dist, late))
    out = []
    for rid, calls in per.items():
        n = len(calls)
        if n < least:
            continue
        within = sum(1 for d, _ in calls if d is not None and d <= radius)
        on_time = sum(1 for _, late in calls if not late)
        loc_pct, time_pct = round(within / n * 100, 1), round(on_time / n * 100, 1)
        parts = []
        if loc_pct < goal:
            parts.append(f"ضمن {int(radius)} متر {loc_pct:g}%")
        if time_pct < goal:
            parts.append(f"مرسلة نفس اليوم {time_pct:g}%")
        if not parts:
            continue
        out.append(draft(
            "doctor_integrity", "warning", "rep", rid, str(rid),
            f"{reps.get(rid) or 'مندوب'}: موثوقية زيارات الأطباء ضعيفة بآخر {days} يوم ({'، '.join(parts)} من {n} زيارة)",
            "راجع زياراته بتحقق الزيارات، واتفق وياه يسوي Check In بالعيادة ويرسل نفس اليوم",
            {"calls": n, "since": since.isoformat(), "within": within, "location_pct": loc_pct,
             "on_time": on_time, "on_time_pct": time_pct, "goal_pct": goal, "radius_m": radius},
            rep_id=rid))
    return out
