"""A sales rep who works two shifts a day (Cycle Plan): the manager ticks it in his profile with each
shift's number of calls and, optionally, its kind of customer (e.g. warehouses (مذاخر) in the morning,
pharmacies in the evening) (Rep_shift_splits). Each day of his weekly plan then has two areas: the
morning's (Cycle_week_days.area_id) and the evening's (Cycle_week_days.evening_area_id, empty = the
morning's).

A split is ``{"morning": {"type", "area_id", "visits"}, "evening": {...}}``: type warehouse |
pharmacy | pos | all. The stored split has no areas; day_split fills them in from the day."""
from datetime import date
from typing import Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.cycle import CUSTOMER_TYPES, DAILY_VISITS_RANGE, Cycle_week_days, Cycle_weeks, Rep_shift_splits

SHIFTS = ("morning", "evening")
SPLIT_TYPES = CUSTOMER_TYPES + ("all",)
TYPE_LABELS = {"warehouse": "مذاخر", "pharmacy": "صيدليات", "pos": "نقاط بيع", "all": "كل الزبائن"}


def validate(split: dict) -> dict:
    """The split cleaned, or ValueError with the reason (Arabic, shown to the manager)."""
    if not isinstance(split, dict):
        raise ValueError("التقسيم غير صحيح")
    out = {}
    hi = DAILY_VISITS_RANGE[1]
    for s in SHIFTS:
        part = split.get(s)
        if not isinstance(part, dict):
            raise ValueError("حدّد الصباحي والمسائي")
        t = part.get("type")
        if t not in SPLIT_TYPES:
            raise ValueError("اختار نوع الزبائن لكل فترة")
        try:
            visits = int(part.get("visits"))
        except (TypeError, ValueError):
            raise ValueError("اكتب عدد زيارات كل فترة")
        if not 1 <= visits <= hi:
            raise ValueError(f"زيارات الفترة من 1 إلى {hi}")
        out[s] = {"type": t, "area_id": None, "visits": visits}
    if out["morning"]["visits"] + out["evening"]["visits"] > hi:
        raise ValueError(f"مجموع زيارات اليوم لازم ما يتجاوز {hi}")
    return out


def total(split: dict) -> int:
    return sum(split[s]["visits"] for s in SHIFTS)


def area_ids(split: dict) -> set:
    return {split[s]["area_id"] for s in SHIFTS if split[s]["area_id"] is not None}


def _from_row(r: Rep_shift_splits) -> dict:
    return {"morning": {"type": r.morning_type, "area_id": None, "visits": r.morning_visits},
            "evening": {"type": r.evening_type, "area_id": None, "visits": r.evening_visits}}


async def rep_splits(db: AsyncSession, rep_ids: Optional[Iterable[int]] = None) -> Dict[int, dict]:
    """rep id -> his standing split."""
    q = select(Rep_shift_splits)
    if rep_ids is not None:
        q = q.where(Rep_shift_splits.representative_id.in_(list(rep_ids) or [-1]))
    return {r.representative_id: _from_row(r) for r in (await db.execute(q)).scalars().all()}


async def save_rep_split(db: AsyncSession, rep_id: int, split: Optional[dict], user_id: str, now) -> None:
    row = await db.get(Rep_shift_splits, rep_id)
    if split is None:
        if row is not None:
            await db.delete(row)
        return
    if row is None:
        row = Rep_shift_splits(representative_id=rep_id)
        db.add(row)
    for s in SHIFTS:
        setattr(row, f"{s}_type", split[s]["type"])
        setattr(row, f"{s}_area_id", split[s]["area_id"])
        setattr(row, f"{s}_visits", split[s]["visits"])
    row.set_by, row.set_at = user_id, now


async def day_split(db: AsyncSession, rep_id: int, d: date) -> tuple[Optional[dict], Optional[str]]:
    """The rep's split with the day's two areas filled in (the morning's from the weekly plan, the
    evening's, else the morning's), and "rep"; (None, None) when he works one shift. A day not in
    the weekly plan keeps both areas empty."""
    rule = (await rep_splits(db, [rep_id])).get(rep_id)
    if not rule:
        return None, None
    row = (await db.execute(
        select(Cycle_week_days.area_id, Cycle_week_days.evening_area_id).join(Cycle_weeks, Cycle_weeks.id == Cycle_week_days.week_id)
        .where(Cycle_weeks.representative_id == rep_id, Cycle_week_days.plan_date == d.isoformat())
    )).first()
    if row is not None:
        rule["morning"]["area_id"] = row[0]
        rule["evening"]["area_id"] = row[1] or row[0]
    return rule, "rep"


def type_fits(split_type: str, customer_type: Optional[str]) -> bool:
    return split_type == "all" or split_type == customer_type


def shift_of(split: dict, customer_type: Optional[str], area_id: Optional[int] = None,
             area_sets: Optional[Dict[str, List[int]]] = None) -> str:
    """The shift a customer belongs to: the one whose type (and area, when known) fits, the type
    first; else the evening."""
    fits = [s for s in SHIFTS if type_fits(split[s]["type"], customer_type)]
    if len(fits) > 1 and area_id is not None and area_sets:
        inside = [s for s in fits if area_id in (area_sets.get(s) or [])]
        if inside:
            return inside[0]
    return fits[0] if fits else "evening"


def describe(split: dict, area_names: Dict[int, str]) -> dict:
    """The split with labels for the screens."""
    return {s: dict(split[s], type_label=TYPE_LABELS[split[s]["type"]],
                    area_name=area_names.get(split[s]["area_id"]) if split[s]["area_id"] else None) for s in SHIFTS}
