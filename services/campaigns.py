"""Campaign scoring, all computed on read (docs/superpowers/specs/2026-11-27-campaigns-design.md).

- item: units of the campaign products in the rep's printed orders in the window (the sale rule:
  printed date, Baghdad); a provincial rep is measured on what left the warehouses of his areas
  (shelf counts + our deliveries), not on what was loaded into them.
- collection: net received of his non-cancelled payments in the window (every dinar the same, so
  nothing rewards letting a debt age).
- quota: his printed orders in the window that the customer pinned to this campaign in the order
  screen: every essential product at its minimum, and the gift values of the campaign products sold
  (qty x gift value per piece, bonus pieces not counted) add up; each prize_value of them is one
  quota (400,000 on a 200,000 campaign = 2).
- gatekeeper (item / quota): collected / sold in the window >= the campaign's %, else "locked".
- ranking by % of the rep's own goal, per league; a team scores the mean % of its members."""
import math
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.campaigns import (
    Campaign_goals, Campaign_order_picks, Campaign_package_lines, Campaign_products, Campaign_rejections, Campaigns, Rep_leagues,
    Team_members, Teams,
)
from models.cycle import Customer_types, type_from_name
from models.order_items import Order_items
from models.orders import Orders
from models.payments import Payments
from models.pharmacies import Pharmacies
from models.rep_targets import RepTargets as Rep_targets
from models.representatives import Representatives
from models.shelf import Shelf_counts
from services.coaching_brief import BAGHDAD, COUNTED_ORDER_STATUSES, _as_utc
from services.shelf_consumption import deliveries
from services.customer_status import active_filter

GAME_ROLES = ("rep", "sales")  # medical reps (doctors) join in the doctors phase
UPLIFT = 1.2  # a goal from the rep's own history asks 20% more
HISTORY_DAYS = 60
DEFAULT_PACKAGES = 5
TOP = 3


def today_b() -> date:
    return datetime.now(timezone.utc).astimezone(BAGHDAD).date()


def day_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=BAGHDAD).astimezone(timezone.utc)


def window(c: Campaigns) -> tuple:
    """[start, end) in UTC of the campaign's Baghdad dates (both inclusive)."""
    s, e = date.fromisoformat(c.start_date), date.fromisoformat(c.end_date)
    return day_utc(s), day_utc(e + timedelta(days=1))


def days_of(c: Campaigns) -> int:
    return (date.fromisoformat(c.end_date) - date.fromisoformat(c.start_date)).days + 1


_printed = func.coalesce(Orders.printed_at, Orders.created_at)


# ---------------------------------------------------------------- reps, leagues, teams

async def game_reps(db: AsyncSession, ids: Optional[Iterable[int]] = None) -> List[Representatives]:
    q = select(Representatives).where(Representatives.role.in_(GAME_ROLES), Representatives.user_id.isnot(None))
    if ids is not None:
        q = q.where(Representatives.id.in_(list(ids) or [-1]))
    return list((await db.execute(q.order_by(Representatives.name))).scalars().all())


async def leagues_of(db: AsyncSession, rep_ids: Iterable[int]) -> Dict[int, str]:
    rep_ids = list(rep_ids)
    got = dict((await db.execute(select(Rep_leagues.representative_id, Rep_leagues.league).where(
        Rep_leagues.representative_id.in_(rep_ids or [-1])))).all())
    return {r: got.get(r, "baghdad") for r in rep_ids}


async def teams_of(db: AsyncSession) -> tuple:
    """({team_id: name}, {rep_id: team_id})"""
    names = dict((await db.execute(select(Teams.id, Teams.name))).all())
    members = dict((await db.execute(select(Team_members.representative_id, Team_members.team_id))).all())
    return names, members


async def campaign_reps(db: AsyncSession, c: Campaigns, ids: Optional[Iterable[int]] = None) -> List[Representatives]:
    reps = await game_reps(db, ids)
    if c.league == "all":
        return reps
    lg = await leagues_of(db, [r.id for r in reps])
    return [r for r in reps if lg[r.id] == c.league]


# ---------------------------------------------------------------- raw measures

async def units_sold(db: AsyncSession, rep_ids: List[int], product_ids: List[int], s: datetime, e: datetime) -> Dict[int, float]:
    """Pieces sold, the free bonus included (as the targets count them)."""
    out: Dict[int, float] = {}
    for rid, qty in (await db.execute(
        select(Orders.representative_id, func.sum(Order_items.quantity + func.coalesce(Order_items.gift_qty, 0))).join(Orders, Orders.id == Order_items.order_id).where(
            Orders.representative_id.in_(rep_ids or [-1]), Orders.status.in_(COUNTED_ORDER_STATUSES),
            Order_items.product_id.in_(product_ids or [-1]), _printed >= s, _printed < e,
        ).group_by(Orders.representative_id))).all():
        out[rid] = float(qty or 0)
    return out


async def sales_value(db: AsyncSession, rep_ids: List[int], s: datetime, e: datetime) -> Dict[int, float]:
    return {rid: float(v or 0) for rid, v in (await db.execute(
        select(Orders.representative_id, func.sum(Orders.total_amount)).where(
            Orders.representative_id.in_(rep_ids or [-1]), Orders.status.in_(COUNTED_ORDER_STATUSES), _printed >= s, _printed < e,
        ).group_by(Orders.representative_id))).all()}


async def collected(db: AsyncSession, reps: List[Representatives], s: datetime, e: datetime) -> Dict[int, float]:
    by_user = {r.user_id: r.id for r in reps}
    out: Dict[int, float] = {}
    for uid, amount in (await db.execute(
        select(Payments.user_id, func.sum(Payments.net_received)).where(
            Payments.user_id.in_(list(by_user) or ["-"]), Payments.created_at >= s, Payments.created_at < e,
            (Payments.status.is_(None)) | (Payments.status != "canceled"),
        ).group_by(Payments.user_id))).all():
        out[by_user[uid]] = float(amount or 0)
    return out


def quota_of(lines: List[Campaign_package_lines], prize_value: Optional[float], qtys: Dict[int, float]) -> dict:
    """One order's quota: {gift, quotas, missing}. qtys = {product_id: sold qty}."""
    missing = [l.product_id for l in lines if l.min_qty and qtys.get(l.product_id, 0) < l.min_qty]
    gift = sum(qtys.get(l.product_id, 0) * (l.gift_value or 0) for l in lines)
    quotas = int(gift // prize_value) if prize_value and not missing else 0
    return {"gift": gift, "quotas": quotas, "missing": missing}


async def packages_sold(db: AsyncSession, c: Campaigns, rep_ids: List[int], s: datetime, e: datetime) -> Dict[int, dict]:
    """{rep_id: {packages, gift}}: the quotas of his printed orders pinned to this campaign."""
    lines = list((await db.execute(select(Campaign_package_lines).where(Campaign_package_lines.campaign_id == c.id))).scalars().all())
    per_order: Dict[int, Dict[int, float]] = {}
    owner: Dict[int, int] = {}
    for oid, rid, pid, qty in (await db.execute(
        select(Orders.id, Orders.representative_id, Order_items.product_id, Order_items.quantity)
        .join(Orders, Orders.id == Order_items.order_id)
        .join(Campaign_order_picks, Campaign_order_picks.order_id == Orders.id).where(
            Campaign_order_picks.campaign_id == c.id,
            Orders.representative_id.in_(rep_ids or [-1]), Orders.status.in_(COUNTED_ORDER_STATUSES),
            Order_items.product_id.in_([l.product_id for l in lines] or [-1]), _printed >= s, _printed < e))).all():
        owner[oid] = rid
        per_order.setdefault(oid, {})
        per_order[oid][pid] = per_order[oid].get(pid, 0) + float(qty or 0)
    out: Dict[int, dict] = {}
    for oid, qtys in per_order.items():
        q = quota_of(lines, c.prize_value, qtys)
        if q["quotas"]:
            row = out.setdefault(owner[oid], {"packages": 0, "gift": 0.0})
            row["packages"] += q["quotas"]
            row["gift"] += q["gift"]
    return out


async def warehouses_of(db: AsyncSession, rep: Representatives) -> List[tuple]:
    """(id, name) of the warehouses lying in the rep's areas."""
    from routers.coaching import _rep_area_groups  # late: routers import this module

    area_ids = {a for g in await _rep_area_groups(db, rep.id) for a in g["area_ids"]}
    rows = (await db.execute(select(Pharmacies.id, Pharmacies.name).where(Pharmacies.area_id.in_(area_ids or {-1}), active_filter(Pharmacies)))).all()
    fixed = dict((await db.execute(select(Customer_types.pharmacy_id, Customer_types.customer_type).where(
        Customer_types.pharmacy_id.in_([r[0] for r in rows] or [-1])))).all())
    return [(pid, name) for pid, name in rows if (fixed.get(pid) or type_from_name(name)) == "warehouse"]


async def warehouse_sellout(db: AsyncSession, rep: Representatives, product_ids: List[int], s: datetime, e: datetime) -> dict:
    """What left the rep's warehouses in [s, e): per warehouse / product, a count near the start (the
    latest at or before it, else the first inside) + our deliveries until a later count inside the
    window - that count. Without such a pair the warehouse needs a count."""
    whs = await warehouses_of(db, rep)
    ids = [w[0] for w in whs]
    counts: Dict[tuple, list] = {}
    for pid, prod, qty, at in (await db.execute(select(
            Shelf_counts.pharmacy_id, Shelf_counts.product_id, Shelf_counts.quantity, Shelf_counts.counted_at).where(
            Shelf_counts.pharmacy_id.in_(ids or [-1]), Shelf_counts.product_id.in_(product_ids or [-1]), Shelf_counts.counted_at < e))).all():
        at = _as_utc(at)
        if at is not None:
            counts.setdefault((pid, prod), []).append((at, float(qty or 0)))
    dels = await deliveries(db, ids, s - timedelta(days=HISTORY_DAYS))
    total, rows = 0.0, []
    for wid, name in whs:
        out_w, needs = 0.0, False
        for prod in product_ids:
            cs = sorted(counts.get((wid, prod), []))
            before = [c for c in cs if c[0] <= s]
            inside = [c for c in cs if s < c[0] < e]
            a = before[-1] if before else (inside[0] if inside else None)
            later = [c for c in inside if a is not None and c[0] > a[0]]
            if a is None or not later:
                needs = True
                continue
            b = later[-1]
            got = sum(q for at, q in dels.get((wid, prod), []) if a[0] < at <= b[0])
            out_w += max(a[1] + got - b[1], 0.0)
        total += out_w
        rows.append({"pharmacy_id": wid, "name": name, "out": round(out_w, 2), "needs_count": needs})
    return {"value": round(total, 2), "warehouses": rows}


async def measure(db: AsyncSession, c: Campaigns, reps: List[Representatives], s: datetime, e: datetime,
                  leagues: Dict[int, str]) -> Dict[int, dict]:
    """{rep_id: {value, extra}} of the campaign's kind over [s, e)."""
    ids = [r.id for r in reps]
    out = {r.id: {"value": 0.0, "extra": {}} for r in reps}
    if c.kind == "item":
        products = list((await db.execute(select(Campaign_products.product_id).where(Campaign_products.campaign_id == c.id))).scalars().all())
        baghdad = [r.id for r in reps if leagues.get(r.id) != "province"]
        for rid, v in (await units_sold(db, baghdad, products, s, e)).items():
            out[rid]["value"] = v
        for r in reps:
            if leagues.get(r.id) == "province":
                so = await warehouse_sellout(db, r, products, s, e)
                out[r.id] = {"value": so["value"], "extra": {"warehouses": so["warehouses"]}}
    elif c.kind == "collection":
        for rid, v in (await collected(db, reps, s, e)).items():
            out[rid]["value"] = v
    else:
        for rid, v in (await packages_sold(db, c, ids, s, e)).items():
            out[rid] = {"value": float(v["packages"]), "extra": {"gift": v["gift"]}}
    return out


# ---------------------------------------------------------------- goals

async def suggest_goals(db: AsyncSession, c: Campaigns, reps: List[Representatives]) -> Dict[int, float]:
    """The goal the app proposes for each rep (the manager may change it)."""
    start = date.fromisoformat(c.start_date)
    days = days_of(c)
    share = days / monthrange(start.year, start.month)[1]
    ids = [r.id for r in reps]
    out: Dict[int, float] = {}
    hist_e = day_utc(start)
    hist_s = day_utc(start - timedelta(days=HISTORY_DAYS))
    if c.kind in ("item", "quota"):
        if c.kind == "item":
            products = list((await db.execute(select(Campaign_products.product_id).where(Campaign_products.campaign_id == c.id))).scalars().all())
        else:
            lines = list((await db.execute(select(Campaign_package_lines).where(Campaign_package_lines.campaign_id == c.id))).scalars().all())
            # the essential product with the largest minimum stands for the quota (its target / minimum)
            weak = max((l for l in lines if l.min_qty), key=lambda l: l.min_qty, default=None)
            products = [weak.product_id] if weak else []
        targets: Dict[int, float] = {}
        for rid, qty in (await db.execute(select(Rep_targets.representative_id, func.sum(Rep_targets.target_qty)).where(
                Rep_targets.representative_id.in_(ids or [-1]), Rep_targets.year == start.year, Rep_targets.month == start.month,
                Rep_targets.product_id.in_(products or [-1])).group_by(Rep_targets.representative_id))).all():
            if qty:
                targets[rid] = float(qty)
        if c.kind == "item":
            past = await units_sold(db, ids, products, hist_s, hist_e)
            for rid in ids:
                if rid in targets:
                    out[rid] = math.ceil(targets[rid] * share)
                else:
                    out[rid] = math.ceil(past.get(rid, 0) / HISTORY_DAYS * days * UPLIFT)
        else:
            for rid in ids:
                out[rid] = math.ceil(targets[rid] * share / weak.min_qty) if rid in targets and weak and weak.min_qty else DEFAULT_PACKAGES
    else:
        past = await collected(db, reps, hist_s, hist_e)
        for rid in ids:
            out[rid] = round(past.get(rid, 0) / HISTORY_DAYS * days * UPLIFT, -3)
    return {rid: max(v, 1) for rid, v in out.items()}


async def goals_of(db: AsyncSession, c: Campaigns, reps: List[Representatives]) -> Dict[int, dict]:
    """{rep_id: {goal, suggested}}: the manager's goal, else the suggestion."""
    set_ = dict((await db.execute(select(Campaign_goals.representative_id, Campaign_goals.goal).where(
        Campaign_goals.campaign_id == c.id))).all())
    sug = await suggest_goals(db, c, reps)
    return {r.id: {"goal": float(set_[r.id]) if r.id in set_ else sug[r.id], "suggested": sug[r.id], "set": r.id in set_} for r in reps}


# ---------------------------------------------------------------- ranking

async def standings(db: AsyncSession, c: Campaigns, reps: List[Representatives]) -> dict:
    """Every rep of the campaign with value / goal / % / lock, by league, best first; teams; awards."""
    s, e = window(c)
    leagues = await leagues_of(db, [r.id for r in reps])
    vals = await measure(db, c, reps, s, e, leagues)
    goals = await goals_of(db, c, reps)
    lock_on = c.kind in ("item", "quota") and c.min_collection_pct
    if lock_on:
        sold = await sales_value(db, [r.id for r in reps], s, e)
        got = await collected(db, reps, s, e)
    rows = []
    for r in reps:
        g = goals[r.id]["goal"]
        v = vals[r.id]["value"]
        row = {"representative_id": r.id, "name": r.name, "league": leagues[r.id], "value": round(v, 2), "goal": g,
               "suggested": goals[r.id]["suggested"], "goal_set": goals[r.id]["set"],
               "pct": round(v / g * 100, 1) if g else 0.0, "locked": False, "collect_pct": None, **vals[r.id]["extra"]}
        if lock_on:
            sold_r = sold.get(r.id, 0.0)
            pct = round(got.get(r.id, 0.0) / sold_r * 100, 1) if sold_r else None
            row["collect_pct"] = pct
            row["locked"] = pct is not None and pct < float(c.min_collection_pct)
        rows.append(row)
    rows.sort(key=lambda x: (x["locked"], -x["pct"], x["name"] or ""))
    by_league: Dict[str, list] = {}
    for row in rows:
        by_league.setdefault(row["league"], []).append(row)
    for lg_rows in by_league.values():
        rank = 0
        for row in lg_rows:
            if not row["locked"] and row["value"] > 0:  # nothing yet = no place (no medal at 0%)
                rank += 1
                row["rank"] = rank
            else:
                row["rank"] = None
    names, members = await teams_of(db)
    teams = {}
    for row in rows:
        t = members.get(row["representative_id"])
        if t is not None:
            teams.setdefault(t, []).append(row["pct"])
    team_rows = sorted(({"team_id": t, "name": names.get(t), "pct": round(sum(p) / len(p), 1), "members": len(p)}
                        for t, p in teams.items()), key=lambda x: -x["pct"])
    return {"rows": rows, "leagues": by_league, "teams": team_rows, "awards": await awards(db, c, reps, vals, leagues)}


async def awards(db: AsyncSession, c: Campaigns, reps: List[Representatives], vals: Dict[int, dict], leagues: Dict[int, str]) -> dict:
    """Best improvement (vs the same number of days just before) and the new pharmacies of each rep."""
    s, e = window(c)
    span = e - s
    before = await measure(db, c, reps, s - span, s, leagues)
    best = None
    for r in reps:
        prev, now = before[r.id]["value"], vals[r.id]["value"]
        if prev > 0 and now > prev:
            growth = round((now - prev) / prev * 100, 1)
            if best is None or growth > best["growth_pct"]:
                best = {"representative_id": r.id, "name": r.name, "growth_pct": growth}
    return {"improvement": best, "new_pharmacies": await new_pharmacies(db, c, reps)}


async def new_pharmacies(db: AsyncSession, c: Campaigns, reps: List[Representatives]) -> List[dict]:
    """Pharmacies whose first printed order ever falls in the window, credited to that order's rep."""
    s, e = window(c)
    first = select(Orders.pharmacy_id, func.min(_printed).label("first_at")).where(
        Orders.status.in_(COUNTED_ORDER_STATUSES), Orders.pharmacy_id.isnot(None)).group_by(Orders.pharmacy_id).subquery()
    rejected = set((await db.execute(select(Campaign_rejections.pharmacy_id).where(Campaign_rejections.campaign_id == c.id))).scalars().all())
    ids = [r.id for r in reps]
    names = {r.id: r.name for r in reps}
    out: Dict[int, list] = {}
    for pid, pname, rid in (await db.execute(
        select(Orders.pharmacy_id, Pharmacies.name, Orders.representative_id)
        .join(first, (first.c.pharmacy_id == Orders.pharmacy_id) & (first.c.first_at == _printed))
        .join(Pharmacies, Pharmacies.id == Orders.pharmacy_id)
        .where(Orders.status.in_(COUNTED_ORDER_STATUSES), first.c.first_at >= s, first.c.first_at < e,
               Orders.representative_id.in_(ids or [-1])))).all():
        if pid in rejected or any(p["id"] == pid for p in out.get(rid, [])):
            continue
        out.setdefault(rid, []).append({"id": pid, "name": pname})
    return sorted(({"representative_id": rid, "name": names.get(rid), "count": len(ps), "pharmacies": ps} for rid, ps in out.items()),
                  key=lambda x: -x["count"])


# ---------------------------------------------------------------- badges

async def badges(db: AsyncSession, rep: Representatives, month: str) -> List[dict]:
    """Sniper (Cycle Plan kept >= 95% two weeks running), retention hero (>= 3 at-risk pharmacies
    ordering twice this month), full coverage (every tier-A account of his areas visited)."""
    from routers.coaching import _rep_area_groups
    from services.customer_classification import pharmacy_auto
    from services.cycle_day import month_adherence
    from services.cycle_plan import get_settings

    y, m = (int(x) for x in month.split("-"))
    first = date(y, m, 1)
    last = min(date(y, m, monthrange(y, m)[1]), today_b())
    out = []

    # sniper: Saturday-to-Thursday weeks of the month that have ended
    weeks, sat = [], first - timedelta(days=(first.weekday() - 5) % 7)
    while sat + timedelta(days=5) <= last:
        if sat >= first - timedelta(days=5):
            adh = await month_adherence(db, rep.id, rep.user_id, sat, sat + timedelta(days=5))
            weeks.append(adh["adherence_pct"] if adh["planned"] else None)
        sat += timedelta(days=7)
    run = best = 0
    for w in weeks:
        run = run + 1 if w is not None and w >= 95 else 0
        best = max(best, run)
    out.append({"key": "sniper", "earned": best >= 2, "detail": {"weeks": weeks}})

    # retention hero
    credit = int((await get_settings(db))["credit_days"])
    at_start = await pharmacy_auto(db, first - timedelta(days=1), credit)
    at_risk = {pid for pid, v in at_start.items() if v["loyalty"] == "AR"}
    s, e = day_utc(first), day_utc(last + timedelta(days=1))
    orders = {pid: n for pid, n in (await db.execute(select(Orders.pharmacy_id, func.count(Orders.id)).where(
        Orders.representative_id == rep.id, Orders.status.in_(COUNTED_ORDER_STATUSES), _printed >= s, _printed < e,
        Orders.pharmacy_id.in_(at_risk or {-1})).group_by(Orders.pharmacy_id))).all()}
    saved = [pid for pid, n in orders.items() if n >= 2]
    out.append({"key": "retention", "earned": len(saved) >= 3, "detail": {"recovered": len(saved)}})

    # full coverage of tier-A accounts
    area_ids = {a for g in await _rep_area_groups(db, rep.id) for a in g["area_ids"]}
    now_cls = await pharmacy_auto(db, today_b(), credit)
    mine = [pid for pid in (await db.execute(select(Pharmacies.id).where(Pharmacies.area_id.in_(area_ids or {-1}), active_filter(Pharmacies)))).scalars().all()]
    a_accounts = {pid for pid in mine if now_cls.get(pid, {}).get("tier") == "A"}
    visited = set((await db.execute(select(Activity_logs.pharmacy_id).where(
        Activity_logs.user_id == rep.user_id, Activity_logs.type == "pharmacy_visit", Activity_logs.timestamp >= s,
        Activity_logs.timestamp < e, Activity_logs.pharmacy_id.in_(a_accounts or {-1})))).scalars().all())
    out.append({"key": "coverage", "earned": bool(a_accounts) and a_accounts <= visited,
                "detail": {"a_accounts": len(a_accounts), "visited": len(visited & a_accounts)}})
    return out
