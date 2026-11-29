"""Rep evaluation and supervisor insights for double visits.

Sales follow the app's rule (printed orders, day = coalesce(printed_at, created_at), minus approved
returns at the product's price). A rep is always judged against the peers — the other reps over the
same period — so market swings that hit everyone cancel out:

- target ratio: the month's target achievement over what the calendar expects by now;
- coaching effect of a signed day: the rep's sales change from the N days before it to the N days
  after it, minus the peers' change over the same days (N = 30 from day 30, 60 from day 60);
- warnings: no net improvement while still below the peers -> first warning after 30 days, final
  after 60. An external factor the manager records lifts the warning only when the data backs it
  (the peers fell too, or the rep's orders were rejected for lack of stock).

Supervisors: coaching days done vs required (team size x days per rep), the week plan kept, score
inflation (high coaching scores, low target achievement), and a balanced score of compliance,
coaching quality, behaviour change and net results."""
import calendar
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.coaching import Coaching_plan_items, Coaching_sessions, Coaching_settings, Coaching_trainings, Coaching_visits
from models.order_items import Order_items
from models.orders import Orders
from models.products import Products
from models.rep_targets import RepTargets
from models.returns import Returns
from services.coaching_brief import BAGHDAD, COUNTED_ORDER_STATUSES, month_bounds
from services.coaching_scoring import ROUTE_TIME_KEY, summarize

FIRST_WARNING_DAYS = 30
FINAL_WARNING_DAYS = 60
DONE_STATUSES = ("ended", "sent", "signed_off")
REPORTED_STATUSES = ("sent", "signed_off")

SETTINGS_DEFAULTS = {
    "days_per_rep": 2.0,  # double-visit days each rep should get per month
    "inflation_score": 85.0,  # a coaching average at or above this...
    "inflation_target": 70.0,  # ...with target achievement (vs expected) below this is suspicious
    "w_compliance": 25.0,
    "w_quality": 20.0,
    "w_behavior": 35.0,
    "w_results": 20.0,
}
SETTINGS_RANGES = {"days_per_rep": (0.5, 10)}  # the rest are percentages 0-100

STOCK_OUT = "stock_out"
GOAL_SCORE = {"achieved": 100, "partial": 50, "not_achieved": 0}
COMPLIANCE_SCORE = {"complied": 100, "partial": 50, "not_complied": 0}


def day_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=BAGHDAD).astimezone(timezone.utc)


def today_baghdad() -> date:
    return datetime.now(timezone.utc).astimezone(BAGHDAD).date()


def expected_pct(year: int, month: int, today: date) -> float:
    """How much of a month's target the calendar expects by today."""
    if (year, month) < (today.year, today.month):
        return 100.0
    if (year, month) > (today.year, today.month):
        return 0.0
    return round(today.day / calendar.monthrange(year, month)[1] * 100, 1)


def pct_change(before: float, after: float) -> float:
    if before <= 0:
        return 0.0 if after <= 0 else 100.0
    return round((after - before) / before * 100, 1)


def median(values: Iterable[float]) -> Optional[float]:
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 1) if values else None


def mean(values: Iterable[float]) -> Optional[float]:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


async def get_settings(db: AsyncSession) -> dict:
    out = dict(SETTINGS_DEFAULTS)
    for key, value in (await db.execute(select(Coaching_settings.key, Coaching_settings.value))).all():
        if key in out and value is not None:
            out[key] = float(value)
    return out


# ---------------------------------------------------------------- sales

def _printed_day():
    return func.coalesce(Orders.printed_at, Orders.created_at)


async def net_sales_by_rep(db: AsyncSession, start: datetime, end: datetime) -> dict[int, float]:
    out: dict[int, float] = {}
    for rid, total in (await db.execute(
        select(Orders.representative_id, func.sum(Orders.total_amount)).where(
            Orders.status.in_(COUNTED_ORDER_STATUSES), _printed_day() >= start, _printed_day() < end,
        ).group_by(Orders.representative_id)
    )).all():
        if rid is not None:
            out[rid] = float(total or 0)
    for rid, qty, price in (await db.execute(
        select(Returns.representative_id, Returns.quantity, Products.price)
        .outerjoin(Products, Products.id == Returns.product_id)
        .where(Returns.status == "approved", Returns.created_at >= start, Returns.created_at < end)
    )).all():
        if rid is not None:
            out[rid] = out.get(rid, 0.0) - (price or 0) * (qty or 0)
    return out


async def month_achievement(db: AsyncSession, year: int, month: int) -> dict:
    """Per rep: target amount, net sales, target %. Per product: each rep's % of its quantity target."""
    start, end = month_bounds(year, month)
    overall: dict[int, float] = {}
    qty_targets: dict[int, dict[int, float]] = {}
    for row in (await db.execute(select(RepTargets).where(RepTargets.year == year, RepTargets.month == month))).scalars().all():
        if row.product_id is None:
            if row.target_amount:
                overall[row.representative_id] = row.target_amount
        elif row.target_qty:
            qty_targets.setdefault(row.representative_id, {})[row.product_id] = row.target_qty
    pids = {p for t in qty_targets.values() for p in t}
    prices = dict((await db.execute(select(Products.id, Products.price).where(Products.id.in_(pids or {-1})))).all())

    sold: dict[tuple[int, int], float] = {}
    for rid, pid, qty in (await db.execute(
        select(Orders.representative_id, Order_items.product_id, func.sum(Order_items.quantity + func.coalesce(Order_items.gift_qty, 0)))
        .join(Orders, Orders.id == Order_items.order_id)  # the pieces toward the target count the free bonus too
        .where(Orders.status.in_(COUNTED_ORDER_STATUSES), _printed_day() >= start, _printed_day() < end)
        .group_by(Orders.representative_id, Order_items.product_id)
    )).all():
        sold[(rid, pid)] = float(qty or 0)
    for rid, pid, qty in (await db.execute(
        select(Returns.representative_id, Returns.product_id, Returns.quantity).where(
            Returns.status == "approved", Returns.created_at >= start, Returns.created_at < end)
    )).all():
        sold[(rid, pid)] = sold.get((rid, pid), 0.0) - float(qty or 0)
    net = await net_sales_by_rep(db, start, end)

    reps: dict[int, dict] = {}
    products: dict[int, dict[int, float]] = {}
    for rid in set(overall) | set(qty_targets):
        derived = sum(q * (prices.get(p) or 0) for p, q in qty_targets.get(rid, {}).items())
        target = derived if derived > 0 else overall.get(rid)  # as on the Target page
        reps[rid] = {"target_amount": target, "net_sales": net.get(rid, 0.0),
                     "target_pct": round(net.get(rid, 0.0) / target * 100, 1) if target else None}
        for p, q in qty_targets.get(rid, {}).items():
            products.setdefault(p, {})[rid] = round(sold.get((rid, p), 0.0) / q * 100, 1)
    return {"reps": reps, "products": products, "qty_targets": qty_targets}


def peer_median(per_rep: dict[int, Optional[float]], rep_id: int) -> Optional[float]:
    return median(v for r, v in per_rep.items() if r != rep_id)


PEER_MARGIN = 2.0  # points of target achievement: a smaller gap to the peers is noise, not "below"


def below_peers(mine: Optional[float], peers: Optional[float]) -> Optional[bool]:
    """Is the rep clearly below the peers (by more than PEER_MARGIN points)? None: no data."""
    if mine is None or peers is None:
        return None
    return mine < peers - PEER_MARGIN


async def early_indicators(db: AsyncSession, rep_ids: list[int], start: datetime, end: datetime, target_products: dict[int, set[int]]) -> dict[int, dict]:
    """Signs that move before sales do: orders, pharmacies ordering, pharmacies buying target items."""
    out = {r: {"orders": 0, "active_pharmacies": 0, "target_buyers": 0} for r in rep_ids}
    rows = (await db.execute(select(Orders.id, Orders.representative_id, Orders.pharmacy_id).where(
        Orders.representative_id.in_(rep_ids or [-1]), Orders.status.in_(COUNTED_ORDER_STATUSES),
        _printed_day() >= start, _printed_day() < end,
    ))).all()
    pharmacies: dict[int, set] = {}
    for _, rid, pid in rows:
        out[rid]["orders"] += 1
        pharmacies.setdefault(rid, set()).add(pid)
    buyers: dict[int, set] = {}
    if rows:
        order_rep = {oid: (rid, pid) for oid, rid, pid in rows}
        for oid, product in (await db.execute(select(Order_items.order_id, Order_items.product_id).where(
                Order_items.order_id.in_(list(order_rep))))).all():
            rid, pid = order_rep[oid]
            if product in target_products.get(rid, set()):
                buyers.setdefault(rid, set()).add(pid)
    for rid in rep_ids:
        out[rid]["active_pharmacies"] = len(pharmacies.get(rid, set()))
        out[rid]["target_buyers"] = len(buyers.get(rid, set()))
    return out


# ---------------------------------------------------------------- the effect of a coaching day

async def session_effect(db: AsyncSession, s: Coaching_sessions, today: date, peers_ratio_gap: Optional[bool], labels: dict) -> dict:
    """Net sales effect of a signed day and the warning it raises. ``peers_ratio_gap`` is True when
    the rep is still below the peers on this month's target (None: no peer data)."""
    d = date.fromisoformat(s.session_date)
    days = (today - d).days
    base = {"session_id": s.id, "session_date": s.session_date, "days": days, "window": None,
            "rep_change": None, "company_change": None, "net": None, "excuse": None}
    if days < FIRST_WARNING_DAYS:
        return dict(base, level="measuring")
    window = FINAL_WARNING_DAYS if days >= FINAL_WARNING_DAYS else FIRST_WARNING_DAYS
    before = await net_sales_by_rep(db, day_utc(d - timedelta(days=window)), day_utc(d))
    after_start, after_end = day_utc(d), day_utc(d + timedelta(days=window))
    after = await net_sales_by_rep(db, after_start, after_end)
    rid = s.representative_id
    rep_change = pct_change(before.get(rid, 0.0), after.get(rid, 0.0))
    peers_change = pct_change(sum(v for r, v in before.items() if r != rid), sum(v for r, v in after.items() if r != rid))
    net = round(rep_change - peers_change, 1)

    excuse = None
    if s.external_factor:
        if s.external_factor == STOCK_OUT:
            rejected = (await db.execute(select(func.count(Orders.id)).where(
                Orders.representative_id == rid, Orders.status == "rejected",
                Orders.created_at >= after_start, Orders.created_at < after_end,
            ))).scalar() or 0
            supported = rejected > 0
            reason = None if supported else "لا توجد طلبيات مرفوضة للمندوب في هذه الفترة"
        else:
            supported = peers_change < 0
            reason = None if supported else f"الزملاء حققوا {peers_change:+.1f}% في نفس الفترة"
        excuse = {"factor": s.external_factor, "label": labels.get(s.external_factor, s.external_factor),
                  "note": s.external_note, "supported": supported, "reason": reason}

    not_improved = net <= 0 and peers_ratio_gap is not False
    if not not_improved:
        level = "none"
    elif excuse and excuse["supported"]:
        level = "excused"
    else:
        level = "final" if window == FINAL_WARNING_DAYS else "first"
    return dict(base, window=window, rep_change=rep_change, company_change=peers_change, net=net, excuse=excuse, level=level)


async def latest_reported(db: AsyncSession, rep_ids: list[int]) -> dict[int, Coaching_sessions]:
    rows = (await db.execute(select(Coaching_sessions).where(
        Coaching_sessions.representative_id.in_(rep_ids or [-1]), Coaching_sessions.status.in_(REPORTED_STATUSES),
    ).order_by(Coaching_sessions.session_date.desc(), Coaching_sessions.id.desc()))).scalars().all()
    out: dict[int, Coaching_sessions] = {}
    for s in rows:
        out.setdefault(s.representative_id, s)
    return out


# ---------------------------------------------------------------- coaching quality and behaviour

async def _skill_pct(db: AsyncSession, s: Coaching_sessions, area: str) -> Optional[float]:
    visits = (await db.execute(select(Coaching_visits).where(Coaching_visits.session_id == s.id))).scalars().all()
    import json
    rows = [{"manager_role": v.manager_role, "scores": json.loads(v.scores_json) if v.scores_json else {}}
            for v in visits if v.scanned_at is not None]
    keys = sorted({k for r in rows for k in r["scores"]} | ({area} if area != ROUTE_TIME_KEY else set()))
    sm = summarize(rows, s.route_time_score, keys)
    value = sm["route_time"] if area == ROUTE_TIME_KEY else sm["per_criterion"].get(area)
    return round(value / 5 * 100, 1) if value is not None else None


async def coaching_quality(db: AsyncSession, sessions: list[Coaching_sessions]) -> dict:
    """Over a manager's days: goal achieved rate, previous plan applied rate, skill improved rate
    (the agreed skill scored higher than on the day it was agreed), trainings that changed something."""
    goals = [GOAL_SCORE[s.goal_result] for s in sessions if s.goal_result in GOAL_SCORE]
    complied = [COMPLIANCE_SCORE[s.prev_plan_compliance] for s in sessions if s.prev_plan_compliance in COMPLIANCE_SCORE]
    improved = []
    for s in sessions:
        if not s.prev_session_id:
            continue
        prev = await db.get(Coaching_sessions, s.prev_session_id)
        if not prev or not prev.development_area:
            continue
        before, now = await _skill_pct(db, prev, prev.development_area), await _skill_pct(db, s, prev.development_area)
        if before is not None and now is not None:
            improved.append(100 if now > before else 0)
    checked = (await db.execute(select(Coaching_trainings.check_result).where(
        Coaching_trainings.check_session_id.in_([s.id for s in sessions] or [-1])))).scalars().all()
    trainings = [100 if r == "improved" else 0 for r in checked if r]
    return {"goal_rate": mean(goals), "prev_plan_rate": mean(complied), "skill_improved_rate": mean(improved),
            "training_improved_rate": mean(trainings)}


def balanced_score(settings: dict, compliance: Optional[float], quality: Optional[float],
                   behavior: Optional[float], results: Optional[float]) -> dict:
    parts = {"compliance": compliance, "quality": quality, "behavior": behavior, "results": results}
    weights = {k: settings[f"w_{k}"] for k in parts}
    have = {k: v for k, v in parts.items() if v is not None and weights[k] > 0}
    total = sum(weights[k] for k in have)
    overall = round(sum(have[k] * weights[k] for k in have) / total, 1) if total else None
    return {**{k: (round(v, 1) if v is not None else None) for k, v in parts.items()}, "overall": overall}


async def plan_adherence(db: AsyncSession, manager_user_id: str, start: str, end: str, today: date) -> dict:
    items = (await db.execute(select(Coaching_plan_items).where(
        Coaching_plan_items.manager_user_id == manager_user_id,
        Coaching_plan_items.plan_date >= start, Coaching_plan_items.plan_date <= min(end, today.isoformat()),
    ))).scalars().all()
    if not items:
        return {"planned": 0, "done": 0, "pct": None}
    ran = set((await db.execute(select(Coaching_sessions.session_date, Coaching_sessions.representative_id).where(
        Coaching_sessions.manager_user_id == manager_user_id,
        Coaching_sessions.session_date >= start, Coaching_sessions.session_date <= end,
    ))).all())
    done = sum(1 for i in items if (i.plan_date, i.representative_id) in ran)
    return {"planned": len(items), "done": done, "pct": round(done / len(items) * 100, 1)}
