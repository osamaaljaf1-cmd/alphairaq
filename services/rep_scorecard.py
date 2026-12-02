"""Rep scorecard: settings (company + per-rep overrides), the month's card for every sales rep, and
frozen month snapshots. The arithmetic lives in services/scorecard_math.py.
Spec: docs/superpowers/specs/2026-12-02-rep-scorecard-design.md."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.rep_scorecard import AreaDifficulty, RepScorecardOverrides, RepScorecards, RepScorecardSettingLog, RepScorecardSettings
from services.scorecard_math import DEFAULTS, OVERRIDABLE, coerce, effective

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


def log_change(db: AsyncSession, rep_id: Optional[int], key: str, old, new, user_id: str, user_name: str) -> None:
    db.add(RepScorecardSettingLog(representative_id=rep_id, key=key, old=show(old), new=show(new),
                                  user_id=user_id, user_name=user_name, at=now_utc()))
