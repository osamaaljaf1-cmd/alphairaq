"""Sample stock rules (models/samples.py has the flow).

* stock(rep, ...) = the sum of his sample_transactions, per lot;
* settle_call(call, samples): the call's net dispense becomes exactly its sample rows, by adding
  dispense (-) / reverse (+) rows for the difference. Called on submit (the rows) and on cancel (none),
  so a call unlocked and sent again, or cancelled, never double counts and never edits a row;
* a call may not give more of a lot than the rep holds (counting what this call already took), nor a
  lot that has expired by the call's day, nor a lot of another item."""
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.samples import SampleLots, SampleTransactions

MAX_SIGNATURE_BYTES = 200 * 1024


def now() -> datetime:
    return datetime.now(timezone.utc)


async def stock(db: AsyncSession, rep_ids: Optional[Iterable[int]] = None) -> Dict[Tuple[int, int], int]:
    """{(rep_id, lot_id): quantity held} for the reps given (None = every rep); zero rows left out."""
    q = select(SampleTransactions.rep_id, SampleTransactions.lot_id, func.sum(SampleTransactions.quantity)).group_by(
        SampleTransactions.rep_id, SampleTransactions.lot_id)
    if rep_ids is not None:
        q = q.where(SampleTransactions.rep_id.in_(set(rep_ids) or {-1}))
    return {(r, l): int(n) for r, l, n in (await db.execute(q)).all() if n}


async def lots(db: AsyncSession, lot_ids: Iterable[int]) -> Dict[int, SampleLots]:
    ids = set(lot_ids)
    if not ids:
        return {}
    return {x.id: x for x in (await db.execute(select(SampleLots).where(SampleLots.id.in_(ids)))).scalars().all()}


async def add(db: AsyncSession, *, rep_id: int, lot: SampleLots, kind: str, quantity: int, by_user_id: Optional[str],
              by_name: Optional[str], call_id: Optional[int] = None, request_id: Optional[int] = None,
              return_id: Optional[int] = None, reason: Optional[str] = None) -> None:
    if quantity == 0:
        return
    db.add(SampleTransactions(rep_id=rep_id, item_id=lot.item_id, lot_id=lot.id, kind=kind, quantity=quantity, call_id=call_id,
                              request_id=request_id, return_id=return_id, reason=reason, by_user_id=by_user_id,
                              by_name=by_name, at=now()))


async def check_call_samples(db: AsyncSession, rep_id: int, call_id: Optional[int], day: date,
                             samples: List[Tuple[int, Optional[int], int]]) -> Dict[int, SampleLots]:
    """samples: [(item_id, lot_id, quantity)]. 422 unless every row names a lot of its item, not
    expired on `day`, and the rep holds enough (with what this call already took back in)."""
    if any(lot_id is None for _, lot_id, _ in samples):
        raise HTTPException(status_code=422, detail="اختر الوجبة (Lot) لكل عينة من رصيدك")
    found = await lots(db, {lot_id for _, lot_id, _ in samples})
    need: Dict[int, int] = defaultdict(int)
    for item_id, lot_id, qty in samples:
        lot = found.get(lot_id)
        if lot is None or lot.item_id != item_id:
            raise HTTPException(status_code=422, detail="الوجبة مو لهذا الصنف")
        if lot.expiry_date < day:
            raise HTTPException(status_code=422, detail=f"الوجبة {lot.lot_no} منتهية ({lot.expiry_date.isoformat()})")
        need[lot_id] += qty
    held = await stock(db, [rep_id])
    taken = await _taken_by_call(db, call_id) if call_id else {}
    for lot_id, qty in need.items():
        have = held.get((rep_id, lot_id), 0) + taken.get(lot_id, 0)
        if qty > have:
            lot = found[lot_id]
            raise HTTPException(status_code=422, detail=f"رصيدك من الوجبة {lot.lot_no} هو {have}، وطلبت {qty}")
    return found


async def _taken_by_call(db: AsyncSession, call_id: int) -> Dict[int, int]:
    """{lot_id: how many the call holds out of stock now} (dispense - reverse)."""
    rows = (await db.execute(select(SampleTransactions.lot_id, func.sum(SampleTransactions.quantity)).where(
        SampleTransactions.call_id == call_id).group_by(SampleTransactions.lot_id))).all()
    return {l: -int(n) for l, n in rows if n}


async def settle_call(db: AsyncSession, *, rep_id: int, call_id: int, samples: List[Tuple[int, Optional[int], int]],
                      by_user_id: Optional[str], by_name: Optional[str]) -> None:
    """Make the call's net take equal `samples` (see the module doc). Call check_call_samples first."""
    want: Dict[int, int] = defaultdict(int)
    for _, lot_id, qty in samples:
        want[lot_id] += qty
    taken = await _taken_by_call(db, call_id)
    found = await lots(db, set(want) | set(taken))
    for lot_id in set(want) | set(taken):
        diff = want.get(lot_id, 0) - taken.get(lot_id, 0)
        if diff > 0:
            await add(db, rep_id=rep_id, lot=found[lot_id], kind="dispense", quantity=-diff, call_id=call_id,
                      by_user_id=by_user_id, by_name=by_name)
        elif diff < 0:
            await add(db, rep_id=rep_id, lot=found[lot_id], kind="reverse", quantity=-diff, call_id=call_id,
                      by_user_id=by_user_id, by_name=by_name)
    await db.flush()


def month_bounds(month: str) -> Tuple[datetime, datetime]:
    """UTC bounds of a Baghdad month 'YYYY-MM'."""
    from services.coaching_brief import BAGHDAD

    y, m = (int(x) for x in month.split("-"))
    start = datetime(y, m, 1, tzinfo=BAGHDAD)
    end = datetime(y + (m == 12), 1 if m == 12 else m + 1, 1, tzinfo=BAGHDAD)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)
