"""What a pharmacy visit came to (owner brief 2026-12-27, docs/superpowers/specs/2026-12-27-visit-outcomes-design.md).

The rep picks the outcome with one tap; a visit without an order says why; a partial collection or a
payment promise leaves a dated appointment, with the promised amount if written (a collection appointment, so it
shows in the daily plan); a pharmacy outside today's plan says why the rep went. The start (pharmacy
chosen) and the end (saved) give the visit's length; with the distance from the pharmacy's confirmed
location they mark a visit as suspicious - it is always saved.

Old visits have no row here and every report reads them as «غير مسجّل». The outcome also sets the old
visit_type, so the readers of visit_type (the plan, history, the old reports) keep working."""
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.visit_outcomes import AppointmentAmounts, VisitOutcomes

BAGHDAD = timezone(timedelta(hours=3))

OUTCOMES = {
    "order": "طلبية",
    "collection": "استحصال",
    "order_collection": "طلبية واستحصال",
    "payment_promise": "موعد دفع",
    "refused": "رفض",
    "owner_absent": "صاحب الصيدلية غايب",
    "follow_up": "زيارة متابعة فقط",
}
# the old visit_type each outcome stands for
VISIT_TYPE = {
    "order": "new_order", "order_collection": "new_order",
    "collection": "debt_follow_up", "payment_promise": "debt_follow_up",
    "follow_up": "follow_up", "refused": "follow_up", "owner_absent": "follow_up",
}
WITH_ORDER = {"order", "order_collection"}
WITH_COLLECTION = {"collection", "order_collection"}

NO_ORDER_REASONS = {
    "stock_enough": "المخزون كافي",
    "price": "السعر",
    "competitor": "منافس",
    "old_debts": "ديون سابقة",
    "not_interested": "غير مهتم",
    "other": "غيره",
}
UNPLANNED_REASONS = {
    "customer_asked": "طلب الزبون",
    "collection": "استحصال",
    "on_my_way": "قريب من طريقي",
    "other": "غيره",
}
COLLECTION_KINDS = {"full": "كامل", "partial": "جزئي"}
SUSPICIOUS_LABELS = {"far": "بعيد عن الصيدلية", "short": "أقل من دقيقتين"}

MIN_DURATION_S = 120  # shorter = suspicious
MIN_PROMISE_AMOUNT = 1000  # a promised amount (optional) under this is a typo (106 typed for 106,000), refused
PROMISE_AMOUNT_ERROR = "مبلغ الاستحصال لازم يكون 1,000 د.ع أو أكثر — تأكد من الأصفار"
MAX_DURATION_S = 12 * 3600  # a start older than this is a form left open, not a visit: no length
NOTE_MAX = 300

_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    """The migration: two new tables, created once (idempotent). No existing table is altered."""
    global _ready
    if _ready:
        return
    conn = await db.connection()
    for t in (VisitOutcomes, AppointmentAmounts):
        await conn.run_sync(lambda c, t=t: t.__table__.create(c, checkfirst=True))
    await db.commit()
    _ready = True


def today_baghdad() -> date:
    return datetime.now(BAGHDAD).date()


class OutcomeError(ValueError):
    pass


def _text(v: Optional[str]) -> Optional[str]:
    t = " ".join((v or "").split())
    return t[:NOTE_MAX] or None


def needs_promise(outcome: str, collection_kind: Optional[str]) -> bool:
    """A payment promise, or a collection that was only partial, must leave a dated appointment (the amount is optional)."""
    return outcome == "payment_promise" or (outcome in WITH_COLLECTION and collection_kind == "partial")


def clean(data, planned: Optional[bool]) -> dict:
    """The outcome fields of a visit request, checked. ``planned`` = the pharmacy is in the rep's plan
    today (None = no rep / no plan question). Raises OutcomeError with the message for the rep."""
    outcome = (data.outcome or "").strip()
    if not outcome:
        raise OutcomeError("اختار نتيجة الزيارة (إذا ما تشوف الخيارات حدّث الصفحة)")
    if outcome not in OUTCOMES:
        raise OutcomeError("نتيجة الزيارة غير معروفة")
    out = {"outcome": outcome, "no_order_reason": None, "no_order_note": None, "competitor_product": None,
           "competitor_price": None, "collection_kind": None, "unplanned_reason": None, "unplanned_note": None}
    if outcome not in WITH_ORDER:
        reason = (data.no_order_reason or "").strip()
        if reason not in NO_ORDER_REASONS:
            raise OutcomeError("اختار سبب عدم الطلب")
        out["no_order_reason"] = reason
        if reason == "other":
            out["no_order_note"] = _text(data.no_order_note)
            if not out["no_order_note"]:
                raise OutcomeError("اكتب سبب عدم الطلب")
        if reason == "competitor":
            out["competitor_product"] = _text(data.competitor_product)
            if data.competitor_price is not None:
                if data.competitor_price < 0:
                    raise OutcomeError("سعر المنافس غير صحيح")
                out["competitor_price"] = float(data.competitor_price)
    if outcome in WITH_COLLECTION:
        kind = (data.collection_kind or "").strip()
        if kind not in COLLECTION_KINDS:
            raise OutcomeError("حدد الاستحصال كامل لو جزئي")
        out["collection_kind"] = kind
    if planned is False:
        reason = (data.unplanned_reason or "").strip()
        if reason not in UNPLANNED_REASONS:
            raise OutcomeError("الصيدلية مو بخطة اليوم: اختار سبب الزيارة")
        out["unplanned_reason"] = reason
        if reason == "other":
            out["unplanned_note"] = _text(data.unplanned_note)
            if not out["unplanned_note"]:
                raise OutcomeError("اكتب سبب الزيارة الطارئة")
    return out


async def rep_of_user(db: AsyncSession, user_id: str) -> Optional[int]:
    from models.representatives import Representatives

    return (await db.execute(select(Representatives.id).where(Representatives.user_id == str(user_id)).limit(1))).scalar()


async def has_plan(db: AsyncSession, rep_id: int, day: date) -> bool:
    from models.cycle import Cycle_day_items

    return (await db.execute(select(Cycle_day_items.id).where(
        Cycle_day_items.representative_id == rep_id, Cycle_day_items.plan_date == day.isoformat()).limit(1))).first() is not None


async def planned_today(db: AsyncSession, rep_id: Optional[int], pharmacy_id: int, day: Optional[date] = None) -> Optional[bool]:
    """Is the pharmacy in the rep's call plan for the day? None when there is no rep (an office user) or the
    rep has no plan that day (nothing to be outside of)."""
    if not rep_id:
        return None
    if not await has_plan(db, rep_id, day or today_baghdad()):
        return None
    from models.cycle import Cycle_day_items

    day = day or today_baghdad()
    hit = (await db.execute(select(Cycle_day_items.id).where(
        Cycle_day_items.representative_id == rep_id, Cycle_day_items.plan_date == day.isoformat(),
        Cycle_day_items.kind == "pharmacy", Cycle_day_items.customer_id == pharmacy_id).limit(1))).first()
    return hit is not None


def duration(started_at: Optional[datetime], client_now: Optional[datetime]) -> Optional[int]:
    """Seconds from choosing the pharmacy to saving, both read by the phone (its clock may be off from the
    server's, the difference is not). None when missing, negative or a form left open for hours."""
    if started_at is None or client_now is None:
        return None
    a = started_at if started_at.tzinfo else started_at.replace(tzinfo=timezone.utc)
    b = client_now if client_now.tzinfo else client_now.replace(tzinfo=timezone.utc)
    s = int((b - a).total_seconds())
    return s if 0 <= s <= MAX_DURATION_S else None


async def save(db: AsyncSession, log, fields: dict, *, started_at: Optional[datetime], start_lat: Optional[float],
               start_lng: Optional[float], duration_s: Optional[int], appointment_amounts: Dict[int, float]) -> VisitOutcomes:
    """Store the outcome of a saved visit log, with its distance (from the check written at the save)."""
    from models.visit_integrity import VisitChecks

    await ensure_tables(db)
    chk = (await db.execute(select(VisitChecks).where(VisitChecks.log_id == log.id))).scalar_one_or_none()
    reasons = []
    if chk is not None and chk.distance_m is not None and chk.radius_m and chk.distance_m > chk.radius_m:
        reasons.append("far")
    if duration_s is not None and duration_s < MIN_DURATION_S:
        reasons.append("short")
    row = VisitOutcomes(log_id=log.id, user_id=log.user_id, rep_id=log.rep_id, pharmacy_id=log.pharmacy_id,
                        started_at=started_at, start_lat=start_lat, start_lng=start_lng,
                        ended_at=datetime.now(timezone.utc), duration_s=duration_s,
                        distance_m=chk.distance_m if chk else None, suspicious=bool(reasons),
                        suspicious_reasons=",".join(reasons) or None, **fields)
    db.add(row)
    for appointment_id, amount in appointment_amounts.items():
        db.add(AppointmentAmounts(appointment_id=appointment_id, amount=amount))
    await db.commit()
    return row


# ---------- reports ----------

async def promises(db: AsyncSession, start: datetime, end: datetime, user_ids: Iterable[str]) -> List[dict]:
    """Every appointment with a promised amount taken in [start, end) by these users, with how it went:
    kept (the customer paid at least the amount after the visit, up to the date), partial (paid some),
    missed (paid nothing and the date passed), due (the date has not come yet)."""
    from models.activity_logs import Activity_logs
    from models.collection_appointments import CollectionAppointments
    from models.payments import Payments

    await ensure_tables(db)
    users = list(user_ids) or ["-"]
    rows = (await db.execute(
        select(CollectionAppointments.id, CollectionAppointments.collection_date, AppointmentAmounts.amount,
               Activity_logs.id, Activity_logs.user_id, Activity_logs.pharmacy_id, Activity_logs.pharmacy_name,
               Activity_logs.timestamp)
        .join(AppointmentAmounts, AppointmentAmounts.appointment_id == CollectionAppointments.id)
        .join(Activity_logs, Activity_logs.id == CollectionAppointments.log_id)
        .where(Activity_logs.user_id.in_(users), Activity_logs.timestamp >= start, Activity_logs.timestamp < end)
    )).all()
    if not rows:
        return []
    pharmacy_ids = {r[5] for r in rows if r[5]}
    pays = (await db.execute(select(Payments.pharmacy_id, Payments.net_received, Payments.created_at).where(
        Payments.pharmacy_id.in_(pharmacy_ids or {-1}), func.coalesce(Payments.status, "active") != "canceled"))).all()
    by_pharmacy: Dict[int, list] = {}
    for pid, amount, at in pays:
        if at is not None:
            at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
            by_pharmacy.setdefault(pid, []).append((at, float(amount or 0)))
    today = today_baghdad()
    out = []
    for appt_id, due, amount, log_id, uid, pid, pname, ts in rows:
        ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        visit_day = ts.astimezone(BAGHDAD).date()
        # paid after the visit, up to the end of the promised day (Baghdad)
        paid = sum(a for at, a in by_pharmacy.get(pid, []) if at >= ts and at.astimezone(BAGHDAD).date() <= due)
        if paid >= float(amount) - 0.5:
            status = "kept"
        elif due >= today:
            status = "due"
        elif paid > 0:
            status = "partial"
        else:
            status = "missed"
        out.append({"appointment_id": appt_id, "log_id": log_id, "user_id": uid, "pharmacy_id": pid, "pharmacy_name": pname or "",
                    "visit_date": visit_day.isoformat(), "due": due.isoformat(), "amount": float(amount), "paid": round(paid, 2),
                    "status": status})
    return out


PROMISE_LABELS = {"kept": "التزم", "partial": "جزئي", "missed": "ما التزم", "due": "ما وصل موعده"}


async def report(db: AsyncSession, start: datetime, end: datetime, users: Dict[str, dict]) -> dict:
    """Per rep: outcome mix, no-order reasons, unplanned visits, suspicious visits, promise keeping;
    plus the company's top no-order reasons and the competitors named."""
    from models.activity_logs import Activity_logs

    await ensure_tables(db)
    uids = list(users) or ["-"]
    visits = (await db.execute(
        select(Activity_logs.id, Activity_logs.user_id, Activity_logs.pharmacy_name, Activity_logs.timestamp, VisitOutcomes)
        .outerjoin(VisitOutcomes, VisitOutcomes.log_id == Activity_logs.id)
        .where(Activity_logs.type == "pharmacy_visit", Activity_logs.user_id.in_(uids),
               Activity_logs.timestamp >= start, Activity_logs.timestamp < end)
    )).all()
    reps = {uid: {**r, "visits": 0, "recorded": 0, "outcomes": {k: 0 for k in OUTCOMES}, "no_order": {k: 0 for k in NO_ORDER_REASONS},
                  "unplanned": 0, "suspicious": 0, "far": 0, "short": 0, "avg_minutes": None,
                  "promises": {k: 0 for k in PROMISE_LABELS}, "keep_pct": None}
            for uid, r in users.items()}
    reasons_total = {k: 0 for k in NO_ORDER_REASONS}
    competitors: Dict[str, dict] = {}
    suspicious_items = []
    durations: Dict[str, list] = {}
    for log_id, uid, pname, ts, o in visits:
        r = reps.get(uid)
        if r is None:
            continue
        r["visits"] += 1
        if o is None:
            continue
        r["recorded"] += 1
        r["outcomes"][o.outcome] = r["outcomes"].get(o.outcome, 0) + 1
        if o.no_order_reason:
            r["no_order"][o.no_order_reason] += 1
            reasons_total[o.no_order_reason] += 1
        if o.competitor_product:
            c = competitors.setdefault(o.competitor_product, {"product": o.competitor_product, "count": 0, "prices": []})
            c["count"] += 1
            if o.competitor_price is not None:
                c["prices"].append(o.competitor_price)
        if o.unplanned_reason:
            r["unplanned"] += 1
        if o.duration_s is not None:
            durations.setdefault(uid, []).append(o.duration_s)
        if o.suspicious:
            r["suspicious"] += 1
            why = (o.suspicious_reasons or "").split(",")
            for w in why:
                if w in ("far", "short"):
                    r[w] += 1
            ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            suspicious_items.append({"log_id": log_id, "rep_name": r["name"], "pharmacy_name": pname or "", "timestamp": ts.isoformat(),
                                     "distance_m": None if o.distance_m is None else round(o.distance_m),
                                     "minutes": None if o.duration_s is None else round(o.duration_s / 60, 1),
                                     "reasons": [SUSPICIOUS_LABELS[w] for w in why if w in SUSPICIOUS_LABELS]})
    for uid, ds in durations.items():
        reps[uid]["avg_minutes"] = round(sum(ds) / len(ds) / 60, 1)
    promise_rows = await promises(db, start, end, uids)
    for p in promise_rows:
        r = reps.get(p["user_id"])
        if r is not None:
            r["promises"][p["status"]] += 1
    for r in reps.values():
        done = r["promises"]["kept"] + r["promises"]["partial"] + r["promises"]["missed"]
        r["keep_pct"] = round(r["promises"]["kept"] / done * 100, 1) if done else None
    suspicious_items.sort(key=lambda x: x["timestamp"], reverse=True)
    comp = sorted(competitors.values(), key=lambda c: -c["count"])
    for c in comp:
        prices = c.pop("prices")
        c["avg_price"] = round(sum(prices) / len(prices)) if prices else None
    return {
        "labels": {"outcomes": OUTCOMES, "no_order": NO_ORDER_REASONS, "promises": PROMISE_LABELS, "unplanned": UNPLANNED_REASONS},
        "reps": sorted(reps.values(), key=lambda r: (-r["visits"], r["name"])),
        "no_order_total": sorted(({"reason": k, "label": NO_ORDER_REASONS[k], "count": v} for k, v in reasons_total.items() if v),
                                 key=lambda x: -x["count"]),
        "competitors": comp[:30],
        "suspicious": suspicious_items[:300],
        "promises": [{**p, "status_label": PROMISE_LABELS[p["status"]], "rep_name": users.get(p["user_id"], {}).get("name")}
                     for p in sorted(promise_rows, key=lambda p: p["due"], reverse=True)[:300]],
    }


async def held_cash(db: AsyncSession, users: Dict[str, dict], older_than_days: int = 3) -> dict:
    """Cash the reps collected and have not handed to accounting for more than N days, per rep."""
    from models.payments import Payments

    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    rows = (await db.execute(select(Payments).where(
        Payments.user_id.in_(list(users) or ["-"]), func.coalesce(Payments.status, "active") != "canceled",
        (Payments.handed_over.is_(None)) | (Payments.handed_over.is_(False)), Payments.created_at < cutoff,
    ))).scalars().all()
    now = datetime.now(timezone.utc)
    reps: Dict[str, dict] = {}
    for p in rows:
        at = p.created_at if p.created_at.tzinfo else p.created_at.replace(tzinfo=timezone.utc)
        r = reps.setdefault(p.user_id, {"rep_id": users[p.user_id]["rep_id"], "name": users[p.user_id]["name"],
                                        "count": 0, "amount": 0.0, "oldest_days": 0, "items": []})
        days = (now - at).days
        r["count"] += 1
        r["amount"] += float(p.net_received or 0)
        r["oldest_days"] = max(r["oldest_days"], days)
        r["items"].append({"payment_id": p.id, "customer_name": p.customer_name, "amount": float(p.net_received or 0),
                           "created_at": at.isoformat(), "days": days})
    for r in reps.values():
        r["items"].sort(key=lambda i: -i["days"])
        r["amount"] = round(r["amount"], 2)
    out = sorted(reps.values(), key=lambda r: -r["amount"])
    return {"older_than_days": older_than_days, "reps": out,
            "total": round(sum(r["amount"] for r in out), 2), "count": sum(r["count"] for r in out)}


async def outcome_labels(db: AsyncSession, log_ids) -> Dict[int, str]:
    """log id -> the outcome's label, for lists (visits without an outcome are left out)."""
    ids = [i for i in log_ids if i]
    if not ids:
        return {}
    await ensure_tables(db)
    return {lid: OUTCOMES.get(o, o) for lid, o in (await db.execute(
        select(VisitOutcomes.log_id, VisitOutcomes.outcome).where(VisitOutcomes.log_id.in_(ids)))).all()}


async def visit_detail(db: AsyncSession, log) -> dict:
    """Everything recorded about one pharmacy visit, for the details window: the outcome (None for a visit
    saved before the outcomes), the distance check, the appointments with their amounts and how each went,
    the shelf count and the order date."""
    import json

    from models.collection_appointments import CollectionAppointments
    from models.products import Products
    from models.shelf import Shelf_counts
    from models.smart_alerts import OrderAppointments
    from models.visit_integrity import VisitChecks

    await ensure_tables(db)
    o = (await db.execute(select(VisitOutcomes).where(VisitOutcomes.log_id == log.id))).scalar_one_or_none()
    try:
        chk = (await db.execute(select(VisitChecks).where(VisitChecks.log_id == log.id))).scalar_one_or_none()
    except Exception:
        await db.rollback()
        chk = None

    def iso(dt):
        return None if dt is None else (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()

    outcome = None
    if o is not None:
        outcome = {
            "outcome": o.outcome, "outcome_label": OUTCOMES.get(o.outcome, o.outcome),
            "no_order_reason": NO_ORDER_REASONS.get(o.no_order_reason) if o.no_order_reason else None,
            "no_order_note": o.no_order_note,
            "competitor_product": o.competitor_product, "competitor_price": o.competitor_price,
            "collection_kind": COLLECTION_KINDS.get(o.collection_kind) if o.collection_kind else None,
            "unplanned_reason": UNPLANNED_REASONS.get(o.unplanned_reason) if o.unplanned_reason else None,
            "unplanned_note": o.unplanned_note,
            "started_at": iso(o.started_at), "ended_at": iso(o.ended_at), "duration_s": o.duration_s,
            "start_lat": o.start_lat, "start_lng": o.start_lng,
            "suspicious": bool(o.suspicious),
            "suspicious_reasons": [SUSPICIOUS_LABELS[w] for w in (o.suspicious_reasons or "").split(",") if w in SUSPICIOUS_LABELS],
        }
    check = None
    if chk is not None:
        check = {"distance_m": None if chk.distance_m is None else round(chk.distance_m), "radius_m": chk.radius_m,
                 "accuracy_m": None if chk.accuracy_m is None else round(chk.accuracy_m), "customer_location": chk.customer_location,
                 "out_of_range": chk.distance_m is not None and bool(chk.radius_m) and chk.distance_m > chk.radius_m}

    appts = []
    try:
        rows = (await db.execute(select(CollectionAppointments, AppointmentAmounts.amount)
                                 .outerjoin(AppointmentAmounts, AppointmentAmounts.appointment_id == CollectionAppointments.id)
                                 .where(CollectionAppointments.log_id == log.id).order_by(CollectionAppointments.collection_date))).all()
    except Exception:
        await db.rollback()
        rows = []
    status = {}
    if any(a is not None for _, a in rows):
        start = log.timestamp if log.timestamp.tzinfo else log.timestamp.replace(tzinfo=timezone.utc)
        for p in await promises(db, start, start + timedelta(seconds=1), [log.user_id]):
            if p["log_id"] == log.id:
                status[p["appointment_id"]] = p
    for ca, amount in rows:
        try:
            invoices = json.loads(ca.invoices) if ca.invoices else []
        except ValueError:
            invoices = []
        st = status.get(ca.id)
        appts.append({"date": ca.collection_date.isoformat() if hasattr(ca.collection_date, "isoformat") else str(ca.collection_date),
                      "invoices": invoices, "amount": amount,
                      "paid": st["paid"] if st else None, "status": PROMISE_LABELS[st["status"]] if st else None,
                      "status_key": st["status"] if st else None})

    shelf = []
    try:
        shelf = [{"product": name, "quantity": qty} for name, qty in (await db.execute(
            select(Products.name, Shelf_counts.quantity).join(Products, Products.id == Shelf_counts.product_id)
            .where(Shelf_counts.activity_log_id == log.id))).all()]
    except Exception:
        await db.rollback()
    order_date = None
    try:
        order_date = (await db.execute(select(OrderAppointments.order_date).where(OrderAppointments.log_id == log.id).limit(1))).scalar()
    except Exception:
        await db.rollback()
    return {"log_id": log.id, "outcome": outcome, "check": check, "appointments": appts, "shelf": shelf, "order_date": order_date}
