"""Smart reports: the five signals (docs/superpowers/specs/2026-11-30-smart-reports-design.md).

Each signal returns alert drafts:
{key, kind, severity, subject_type, subject_id, product_id, area_id, rep_id, reading, suggestion, data, amount}

1. reorder / other_source - a pharmacy's product: from its shelf counts when it has them (stock runs
   out / it bought elsewhere), else from its order rhythm (gone ``reorder_slack`` x its usual gap);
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
from models.cycle import Customer_types, Doctor_pharmacy_links, type_from_name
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

    @classmethod
    async def load(cls, db: AsyncSession, today: date, history_days: int, pharmacy_ids: Optional[Iterable[int]] = None) -> "Snapshot":
        b = cls()
        ids = set(pharmacy_ids) if pharmacy_ids is not None else None
        types = dict((await db.execute(select(Customer_types.pharmacy_id, Customer_types.customer_type))).all())
        q = select(Pharmacies.id, Pharmacies.name, Pharmacies.area, Pharmacies.area_id, Pharmacies.representative_id)
        for pid, name, area, area_id, rep in (await db.execute(q)).all():
            if ids is not None and pid not in ids:
                continue
            b.pharmacies[pid] = {"name": name, "area": area, "area_id": area_id, "rep_id": rep,
                                 "type": types.get(pid) or type_from_name(name), "keys": pharmacy_name_keys(name, area)}
        b.products = dict((await db.execute(select(Products.id, Products.name))).all())
        printed = func.coalesce(Orders.printed_at, Orders.created_at)
        oq = (select(Orders.id, Orders.pharmacy_id, printed, Orders.total_amount, Order_items.product_id,
                     Order_items.quantity, Order_items.gift_qty, Order_items.unit_price)
              .join(Order_items, Order_items.order_id == Orders.id)
              .where(Orders.status.in_(COUNTED_ORDER_STATUSES), printed >= day_start_utc(today - timedelta(days=history_days))))
        if ids is not None:
            oq = oq.where(Orders.pharmacy_id.in_(ids or {-1}))
        seen_orders = set()
        for oid, pid, at, total, product, qty, gift, price in (await db.execute(oq)).all():
            d = local_day(at)
            if d is None or pid is None:
                continue
            b.lines.append((pid, product, d, float(qty or 0) + float(gift or 0), float(qty or 0) * float(price or 0), oid))
            if oid not in seen_orders:
                seen_orders.add(oid)
                b.order_days.setdefault(pid, []).append((d, float(total or 0)))
        wq = (select(Orders.pharmacy_id, Order_items.product_id).join(Order_items, Order_items.order_id == Orders.id)
              .where(Orders.status.notin_(PENDING_STATUSES_EXCLUDED), Orders.created_at >= day_start_utc(today - timedelta(days=21))))
        b.on_way = {(p, pr) for p, pr in (await db.execute(wq)).all()}
        return b


# ---------------------------------------------------------------- 1. order rhythm

async def order_rhythm(db: AsyncSession, base: Snapshot, today: date, s: dict) -> List[dict]:
    from services.shelf_consumption import consumption

    out: List[dict] = []
    pids = [p for p, ph in base.pharmacies.items() if ph["type"] == "pharmacy"]
    shelf = await consumption(db, pids, lead_days=int(s["lead_days"])) if pids else {}
    shelf_known = set()
    for pid, products in shelf.items():
        ph = base.pharmacies.get(pid)
        if not ph:
            continue
        for p in products:
            shelf_known.add((pid, p["product_id"]))
            name = p.get("name") or base.products.get(p["product_id"]) or "مادة"
            common = dict(product_id=p["product_id"], area_id=ph["area_id"], rep_id=ph["rep_id"])
            if p.get("other_source"):
                out.append(draft("other_source", "critical", "pharmacy", pid, f"{pid}:{p['product_id']}",
                                 f"{ph['name']}: الرف زاد أكثر من الي وصلها منا من {name} — اشترت من مصدر ثاني",
                                 f"تأكد من سعر {name} وتوفرها عدنا، وشوف منو يجهزها", {"source": "shelf", **_shelf_numbers(p)}, **common))
            elif p.get("need_by") and p["need_by"] <= today.isoformat() and (pid, p["product_id"]) not in base.on_way:
                out.append(draft("reorder", "warning", "pharmacy", pid, f"{pid}:{p['product_id']}",
                                 f"{ph['name']}: {name} تخلص بحدود {_runs_out(today, p)} (تصرف {p['rate_per_day']} باليوم، باقي {p['stock_now']})",
                                 f"زيارة لأخذ طلبية {name} قبل ما تخلص", {"source": "shelf", **_shelf_numbers(p)}, **common))

    min_orders, slack = int(s["reorder_min_orders"]), float(s["reorder_slack"])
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
        interval = sum((b - a).days for a, b in zip(ds, ds[1:])) / (len(ds) - 1)
        gone = (today - ds[-1]).days
        if interval <= 0 or gone <= interval * slack:
            continue
        ph = base.pharmacies[pid]
        name = base.products.get(product) or "مادة"
        avg_value = sum(by_day.values()) / len(by_day)
        out.append(draft("reorder", "warning", "pharmacy", pid, f"{pid}:{product}",
                         f"{ph['name']} جانت تطلب {name} كل {round(interval)} يوم، صارلها {gone} يوم ما طلبت",
                         f"زيارة متابعة لـ{ph['name']} وأخذ طلبية {name}",
                         {"source": "cadence", "usual_interval": round(interval, 1), "days_since": gone,
                          "last_order": ds[-1].isoformat(), "orders": len(ds), "avg_value": round(avg_value)},
                         product_id=product, area_id=ph["area_id"], rep_id=ph["rep_id"], amount=round(avg_value)))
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
    for did, pid in (await db.execute(select(Doctor_pharmacy_links.doctor_id, Doctor_pharmacy_links.pharmacy_id).where(
            Doctor_pharmacy_links.doctor_id.in_(doctor_ids)))).all():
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
