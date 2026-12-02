"""Rep scorecard: settings (company + per-rep overrides), the month's card for every sales rep, and
frozen month snapshots. The arithmetic lives in services/scorecard_math.py.
Spec: docs/superpowers/specs/2026-12-02-rep-scorecard-design.md."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.areas import Areas
from models.products import Products
from models.rep_scorecard import AreaDifficulty, RepScorecardOverrides, RepScorecards, RepScorecardSettingLog, RepScorecardSettings
from models.representative_areas import Representative_areas
from models.representatives import Representatives
from services import cycle_plan
from services.coaching_brief import month_bounds
from services.coaching_insights import month_achievement
from services.customer_classification import classify, pharmacy_auto
from services.cycle_day import month_adherence
from services.scorecard_math import DEFAULTS, OVERRIDABLE, coerce, effective, multiplier, score_card

_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    global _ready
    if _ready:
        return
    conn = await db.connection()
    for t in (RepScorecards, RepScorecardSettings, RepScorecardOverrides, RepScorecardSettingLog, AreaDifficulty):
        await conn.run_sync(lambda c, t=t: t.__table__.create(c, checkfirst=True))
    await db.commit()
    _ready = True


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def show(value) -> Optional[str]:
    """A setting as text for storage and the change log (30.0 -> "30")."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


async def company_settings(db: AsyncSession) -> dict:
    await ensure_tables(db)
    out = dict(DEFAULTS)
    for k, v in (await db.execute(select(RepScorecardSettings.key, RepScorecardSettings.value))).all():
        if k in out and v is not None:
            try:
                out[k] = coerce(k, v)
            except ValueError:
                pass
    return out


async def rep_overrides(db: AsyncSession, rep_ids: Optional[Iterable[int]] = None) -> Dict[int, dict]:
    await ensure_tables(db)
    q = select(RepScorecardOverrides)
    if rep_ids is not None:
        q = q.where(RepScorecardOverrides.representative_id.in_(list(rep_ids) or [-1]))
    out: Dict[int, dict] = {}
    for o in (await db.execute(q)).scalars().all():
        if o.key in OVERRIDABLE:
            out.setdefault(o.representative_id, {})[o.key] = coerce(o.key, o.value)
    return out


async def settings_for(db: AsyncSession, rep_ids: Iterable[int]) -> Dict[int, dict]:
    """Each rep's effective settings: the company's, with his overrides."""
    ids = list(rep_ids)
    company = await company_settings(db)
    overrides = await rep_overrides(db, ids)
    return {rid: effective(company, overrides.get(rid, {})) for rid in ids}


async def area_levels(db: AsyncSession, area_ids: Optional[Iterable[int]] = None) -> Dict[int, str]:
    await ensure_tables(db)
    q = select(AreaDifficulty.area_id, AreaDifficulty.level)
    if area_ids is not None:
        q = q.where(AreaDifficulty.area_id.in_(list(area_ids) or [-1]))
    return dict((await db.execute(q)).all())


SALES_ROLES = ("rep", "sales")
SCORED_ROLES = SALES_ROLES + ("scientific",)
SUBS = ("target", "focus", "collection", "reach", "frequency", "adherence", "dv", "gps", "shelf", "returns")


def month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def month_days(year: int, month: int) -> tuple[date, date]:
    first = date(year, month, 1)
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


async def scored_reps(db: AsyncSession, rep_ids: Optional[Iterable[int]] = None) -> List[Representatives]:
    q = select(Representatives).where(Representatives.role.in_(SCORED_ROLES))
    if rep_ids is not None:
        q = q.where(Representatives.id.in_(list(rep_ids) or [-1]))
    return list((await db.execute(q.order_by(Representatives.id))).scalars().all())


async def _commercial(db: AsyncSession, reps: List[Representatives], year: int, month: int) -> Dict[int, dict]:
    """Per rep: raw target / focus / collection and what they came from."""
    from routers.reports import _appointments_kept  # the Smart Report's own measure

    ach = await month_achievement(db, year, month)
    pids = {p for t in ach["qty_targets"].values() for p in t}
    products = {pid: (name, price or 0.0) for pid, name, price in (await db.execute(
        select(Products.id, Products.name, Products.price).where(Products.id.in_(pids or {-1})))).all()}
    first, last = month_days(year, month)
    out: Dict[int, dict] = {}
    for r in reps:
        a = ach["reps"].get(r.id, {})
        targets = ach["qty_targets"].get(r.id, {})
        value = sum(q * products.get(p, ("", 0.0))[1] for p, q in targets.items())
        focus = None
        if targets and value > 0:
            focus = sum((ach["products"].get(p, {}).get(r.id) or 0.0) * q * products.get(p, ("", 0.0))[1]
                        for p, q in targets.items()) / value
        appts = await _appointments_kept(db, r, first, last)
        out[r.id] = {
            "raw": {"target": a.get("target_pct"), "focus": focus, "collection": appts["pct"]},
            "inputs": {
                "target_amount": a.get("target_amount"), "net_sales": round(a.get("net_sales") or 0.0, 2),
                "products": [{"id": p, "name": products.get(p, ("", 0))[0], "target_qty": q,
                              "pct": ach["products"].get(p, {}).get(r.id)} for p, q in targets.items()],
                "appointments": {"due": appts["due"], "kept": appts["kept"]},
            },
        }
    return out


async def _field(db: AsyncSession, reps: List[Representatives], year: int, month: int, today: date,
                 settings: Dict[int, dict]) -> Dict[int, dict]:
    """Per rep: raw reach / frequency / adherence over his targeted pharmacies, and his territory
    difficulty. One pass for every rep: areas, pharmacies, classes and visits are read once."""
    if not reps:
        return {}
    first, last = month_days(year, month)
    start, end = month_bounds(year, month)
    cyc = await cycle_plan.get_settings(db)
    areas_of: Dict[int, set] = {}
    for rid, aid in (await db.execute(select(Representative_areas.representative_id, Representative_areas.area_id).where(
            Representative_areas.representative_id.in_([r.id for r in reps])))).all():
        areas_of.setdefault(rid, set()).add(aid)
    all_areas = {a for s in areas_of.values() for a in s}
    pharmacies, _ = await cycle_plan.territory_accounts(db, all_areas)
    area_names = dict((await db.execute(select(Areas.id, Areas.name).where(Areas.id.in_(all_areas or {-1})))).all())
    levels = await area_levels(db, all_areas)
    tiers: Dict[int, str] = {}
    if pharmacies:
        credit = int(cyc["credit_days"])
        auto = await pharmacy_auto(db, today, credit)
        tiers = {pid: c["tier"] for pid, c in (await classify(db, "pharmacy", [p[0] for p in pharmacies], today, credit, auto)).items()}
    visits: Dict[tuple, int] = {}
    users = {r.user_id: r.id for r in reps if r.user_id}
    for uid, pid in (await db.execute(select(Activity_logs.user_id, Activity_logs.pharmacy_id).where(
            Activity_logs.type == "pharmacy_visit", Activity_logs.user_id.in_(list(users) or ["-"]),
            Activity_logs.pharmacy_id.isnot(None), Activity_logs.timestamp >= start, Activity_logs.timestamp < end))).all():
        key = (users[uid], pid)
        visits[key] = visits.get(key, 0) + 1
    out: Dict[int, dict] = {}
    for r in reps:
        s = settings[r.id]
        wanted = {t for t in str(s["reach_tiers"]).split(",") if t}
        mine = areas_of.get(r.id, set())
        targeted = [(pid, area) for pid, _, area in pharmacies if area in mine and tiers.get(pid) in wanted]
        per_area: Dict[int, int] = {}
        for _, area in targeted:
            per_area[area] = per_area.get(area, 0) + 1
        visited = sum(1 for pid, _ in targeted if visits.get((r.id, pid)))
        required = sum(cycle_plan.required_per_month(cyc, tiers[pid]) for pid, _ in targeted)
        done = sum(min(visits.get((r.id, pid), 0), cycle_plan.required_per_month(cyc, tiers[pid])) for pid, _ in targeted)
        adh = await month_adherence(db, r.id, r.user_id, first, min(last, today))
        out[r.id] = {
            "raw": {"reach": visited / len(targeted) * 100 if targeted else None,
                    "frequency": done / required * 100 if required else None,
                    "adherence": adh["adherence_pct"] if adh["planned"] else 0.0},
            "multiplier": multiplier({a: levels.get(a, "mature") for a in per_area}, per_area, s),
            "inputs": {"targeted": len(targeted), "visited": visited, "required": required, "done": done,
                       "tiers": sorted(wanted), "planned": adh["planned"], "adherence_pct": adh["adherence_pct"],
                       "areas": [{"id": a, "name": area_names.get(a, ""), "level": levels.get(a, "mature"),
                                  "accounts": per_area.get(a, 0)} for a in sorted(mine)]},
        }
    return out


async def compute_month(db: AsyncSession, year: int, month: int, rep_ids: Optional[Iterable[int]], today: date) -> Dict[int, dict]:
    """The live card of every scored rep for the month (nothing is stored here)."""
    reps = await scored_reps(db, rep_ids)
    settings = await settings_for(db, [r.id for r in reps])
    overrides = await rep_overrides(db, [r.id for r in reps])
    sales = [r for r in reps if r.role in SALES_ROLES]
    commercial = await _commercial(db, sales, year, month)
    field = await _field(db, sales, year, month, today, settings)
    out: Dict[int, dict] = {}
    for r in reps:
        base = {"representative_id": r.id, "rep_name": r.name, "role": r.role, "month": month_key(year, month),
                "overridden": bool(overrides.get(r.id)), "live": True}
        if r.role not in SALES_ROLES:
            out[r.id] = {**base, "status": "excluded", "total": None, "pillars": {}, "subs": {}, "inputs": {},
                         "multiplier": 1.0, "gate_applied": False, "weight_present": 0.0}
            continue
        raw = {k: None for k in SUBS}
        raw.update(commercial[r.id]["raw"])
        raw.update(field[r.id]["raw"])
        mult = field[r.id]["multiplier"]
        card = score_card(raw, mult, settings[r.id])
        out[r.id] = {**base, **card, "multiplier": mult,
                     "inputs": {"commercial": commercial[r.id]["inputs"], "field": field[r.id]["inputs"]}}
    return out


def log_change(db: AsyncSession, rep_id: Optional[int], key: str, old, new, user_id: str, user_name: str) -> None:
    db.add(RepScorecardSettingLog(representative_id=rep_id, key=key, old=show(old), new=show(new),
                                  user_id=user_id, user_name=user_name, at=now_utc()))
