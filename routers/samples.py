"""Medical samples (instruction 7; the flow is in models/samples.py).

Who does what (checked here):
* feature samples_request (manager, admin): write / cancel a request for a rep, record a stock count,
  see every rep's stock and the monthly summary;
* feature samples_print (print desk, admin): approve a request with lots and expiry, or refuse it;
  confirm or refuse a rep's return;
* the medical rep (role scientific): his stock, «استلمت» on an approved request, send samples back."""
import logging
from collections import defaultdict
from datetime import date
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.products import Products
from models.representatives import Representatives
from models.samples import (
    SampleLots, SampleRequestLines, SampleRequestLots, SampleRequests, SampleReturnLines, SampleReturns, SampleTransactions,
)
from schemas.auth import UserResponse
from services import samples as rules
from services.feature_permissions import has_feature
from services.permission_check import resolve_user_role

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/samples", tags=["samples"])

REP_ROLE = "scientific"
MONTH = r"^\d{4}-(0[1-9]|1[0-2])$"


# ---------------------------------------------------------------- who

async def _who(db: AsyncSession, user: UserResponse) -> dict:
    """What the caller may do here. An account with no role row is unrestricted (the app's rule)."""
    role = await resolve_user_role(db, user)
    me = (await db.execute(select(Representatives).where(Representatives.user_id == str(user.id)))).scalars().first()
    unrestricted = role is None
    return {
        "role": role,
        "lead": unrestricted or await has_feature(db, role, "samples_request"),
        "desk": unrestricted or await has_feature(db, role, "samples_print"),
        "rep": me if role == REP_ROLE and me is not None else None,
    }


async def _need(db: AsyncSession, user: UserResponse, *what: str) -> dict:
    who = await _who(db, user)
    if not any(who[w] for w in what):
        raise HTTPException(status_code=403, detail="ليس لديك صلاحية لتنفيذ هذا الإجراء")
    return who


async def _names(db: AsyncSession, item_ids) -> Dict[int, str]:
    ids = set(item_ids)
    return dict((await db.execute(select(Products.id, Products.name).where(Products.id.in_(ids or {-1})))).all())


async def _rep_names(db: AsyncSession, rep_ids) -> Dict[int, str]:
    ids = set(rep_ids)
    return dict((await db.execute(select(Representatives.id, Representatives.name).where(Representatives.id.in_(ids or {-1})))).all())


def _today() -> date:
    from services.doctor_calls import local_date

    return local_date(rules.now())


# ---------------------------------------------------------------- read

async def _stock_rows(db: AsyncSession, rep_ids: Optional[List[int]]) -> List[dict]:
    held = await rules.stock(db, rep_ids)
    lots = await rules.lots(db, {l for _, l in held})
    names = await _names(db, {x.item_id for x in lots.values()})
    reps = await _rep_names(db, {r for r, _ in held})
    today = _today()
    rows = [{"rep_id": r, "rep_name": reps.get(r), "lot_id": l, "item_id": lots[l].item_id, "item_name": names.get(lots[l].item_id),
             "lot_no": lots[l].lot_no, "expiry_date": lots[l].expiry_date, "expired": lots[l].expiry_date < today, "quantity": q}
            for (r, l), q in held.items()]
    return sorted(rows, key=lambda x: (x["rep_name"] or "", x["item_name"] or "", x["expiry_date"]))


async def _requests_out(db: AsyncSession, reqs: List[SampleRequests]) -> List[dict]:
    if not reqs:
        return []
    lines = (await db.execute(select(SampleRequestLines).where(SampleRequestLines.request_id.in_({r.id for r in reqs})).order_by(
        SampleRequestLines.id))).scalars().all()
    split = (await db.execute(select(SampleRequestLots).where(SampleRequestLots.line_id.in_({l.id for l in lines} or {-1})).order_by(
        SampleRequestLots.id))).scalars().all()
    lots = await rules.lots(db, {s.lot_id for s in split})
    names = await _names(db, {l.item_id for l in lines})
    reps = await _rep_names(db, {r.rep_id for r in reqs})
    by_line = defaultdict(list)
    for s in split:
        by_line[s.line_id].append({"lot_id": s.lot_id, "lot_no": lots[s.lot_id].lot_no, "expiry_date": lots[s.lot_id].expiry_date,
                                   "quantity": s.quantity})
    by_req = defaultdict(list)
    for l in lines:
        given = by_line.get(l.id, [])
        by_req[l.request_id].append({"line_id": l.id, "item_id": l.item_id, "item_name": names.get(l.item_id), "quantity": l.quantity,
                                     "approved_quantity": sum(x["quantity"] for x in given) if given else None, "lots": given})
    return [{"id": r.id, "rep_id": r.rep_id, "rep_name": reps.get(r.rep_id), "month": r.month, "status": r.status, "note": r.note,
             "created_by_name": r.created_by_name, "created_at": r.created_at, "decided_by_name": r.decided_by_name,
             "decided_at": r.decided_at, "reject_reason": r.reject_reason, "received_at": r.received_at,
             "cancel_reason": r.cancel_reason, "lines": by_req.get(r.id, [])} for r in reqs]


async def _returns_out(db: AsyncSession, rets: List[SampleReturns]) -> List[dict]:
    if not rets:
        return []
    lines = (await db.execute(select(SampleReturnLines).where(SampleReturnLines.return_id.in_({r.id for r in rets})).order_by(
        SampleReturnLines.id))).scalars().all()
    lots = await rules.lots(db, {l.lot_id for l in lines})
    names = await _names(db, {x.item_id for x in lots.values()})
    reps = await _rep_names(db, {r.rep_id for r in rets})
    by_ret = defaultdict(list)
    for l in lines:
        lot = lots[l.lot_id]
        by_ret[l.return_id].append({"lot_id": l.lot_id, "item_id": lot.item_id, "item_name": names.get(lot.item_id), "lot_no": lot.lot_no,
                                    "expiry_date": lot.expiry_date, "quantity": l.quantity})
    return [{"id": r.id, "rep_id": r.rep_id, "rep_name": reps.get(r.rep_id), "status": r.status, "note": r.note, "created_at": r.created_at,
             "decided_by_name": r.decided_by_name, "decided_at": r.decided_at, "reject_reason": r.reject_reason,
             "lines": by_ret.get(r.id, [])} for r in rets]


@router.get("/me")
async def me(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """What the caller may do, and for a medical rep his stock, requests and returns (the iPad keeps a copy)."""
    who = await _who(db, current_user)
    out = {"lead": who["lead"], "desk": who["desk"], "rep": who["rep"] is not None, "today": _today()}
    if who["rep"] is not None:
        rid = who["rep"].id
        out["stock"] = await _stock_rows(db, [rid])
        out["requests"] = await _requests_out(db, (await db.execute(select(SampleRequests).where(
            SampleRequests.rep_id == rid, SampleRequests.status != "cancelled").order_by(SampleRequests.id.desc()).limit(30))).scalars().all())
        out["returns"] = await _returns_out(db, (await db.execute(select(SampleReturns).where(
            SampleReturns.rep_id == rid).order_by(SampleReturns.id.desc()).limit(30))).scalars().all())
    counts = {}
    if who["desk"]:
        counts["requests_pending"] = (await db.execute(select(func.count()).select_from(SampleRequests).where(SampleRequests.status == "pending"))).scalar()
        counts["returns_pending"] = (await db.execute(select(func.count()).select_from(SampleReturns).where(SampleReturns.status == "pending"))).scalar()
    if who["rep"] is not None:
        counts["to_receive"] = sum(1 for r in out["requests"] if r["status"] == "approved")
    out["counts"] = counts
    return out


@router.get("/reps")
async def reps(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _need(db, current_user, "lead", "desk")
    rows = (await db.execute(select(Representatives.id, Representatives.name).where(Representatives.role == REP_ROLE).order_by(
        Representatives.name))).all()
    return [{"id": i, "name": n} for i, n in rows]


@router.get("/requests")
async def list_requests(status: Optional[str] = None, rep_id: Optional[int] = None, month: Optional[str] = Query(None, pattern=MONTH),
                        db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    who = await _need(db, current_user, "lead", "desk", "rep")
    q = select(SampleRequests)
    if not (who["lead"] or who["desk"]):
        q = q.where(SampleRequests.rep_id == who["rep"].id)
    elif rep_id:
        q = q.where(SampleRequests.rep_id == rep_id)
    if status:
        q = q.where(SampleRequests.status == status)
    if month:
        q = q.where(SampleRequests.month == month)
    return await _requests_out(db, (await db.execute(q.order_by(SampleRequests.id.desc()).limit(300))).scalars().all())


@router.get("/returns")
async def list_returns(status: Optional[str] = None, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    who = await _need(db, current_user, "lead", "desk", "rep")
    q = select(SampleReturns)
    if not (who["lead"] or who["desk"]):
        q = q.where(SampleReturns.rep_id == who["rep"].id)
    if status:
        q = q.where(SampleReturns.status == status)
    return await _returns_out(db, (await db.execute(q.order_by(SampleReturns.id.desc()).limit(300))).scalars().all())


@router.get("/stock")
async def stock(rep_id: Optional[int] = None, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _need(db, current_user, "lead", "desk")
    return await _stock_rows(db, [rep_id] if rep_id else None)


@router.get("/lots")
async def known_lots(item_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Lots of an item handed out before (the print desk picks one or types a new one)."""
    await _need(db, current_user, "desk", "lead")
    rows = (await db.execute(select(SampleLots).where(SampleLots.item_id == item_id).order_by(SampleLots.expiry_date.desc()))).scalars().all()
    return [{"id": x.id, "lot_no": x.lot_no, "expiry_date": x.expiry_date} for x in rows]


@router.get("/summary")
async def summary(month: str = Query(..., pattern=MONTH), db: AsyncSession = Depends(get_db),
                  current_user: UserResponse = Depends(get_current_user)):
    """Per rep and item for the month: received, given to doctors, returned, counted (adjustments),
    and what he holds now."""
    await _need(db, current_user, "lead", "desk")
    start, end = rules.month_bounds(month)
    rows = (await db.execute(select(SampleTransactions.rep_id, SampleTransactions.item_id, SampleTransactions.kind,
                                    func.sum(SampleTransactions.quantity)).where(
        SampleTransactions.at >= start, SampleTransactions.at < end).group_by(
        SampleTransactions.rep_id, SampleTransactions.item_id, SampleTransactions.kind))).all()
    held = await rules.stock(db)
    lots = await rules.lots(db, {l for _, l in held})
    now_by = defaultdict(int)
    for (r, l), q in held.items():
        now_by[(r, lots[l].item_id)] += q
    table: Dict[tuple, dict] = {}

    def cell(r, i):
        return table.setdefault((r, i), {"rep_id": r, "item_id": i, "received": 0, "given": 0, "returned": 0, "adjusted": 0})
    for r, i, kind, q in rows:
        c = cell(r, i)
        q = int(q or 0)
        if kind == "receive":
            c["received"] += q
        elif kind in ("dispense", "reverse"):
            c["given"] -= q
        elif kind == "return":
            c["returned"] -= q
        else:
            c["adjusted"] += q
    for (r, i) in now_by:
        cell(r, i)
    names = await _names(db, {i for _, i in table})
    reps = await _rep_names(db, {r for r, _ in table})
    out = [dict(c, rep_name=reps.get(c["rep_id"]), item_name=names.get(c["item_id"]), balance=now_by.get((c["rep_id"], c["item_id"]), 0))
           for c in table.values()]
    return sorted(out, key=lambda x: (x["rep_name"] or "", x["item_name"] or ""))


# ---------------------------------------------------------------- requests

class LineIn(BaseModel):
    item_id: int
    quantity: int = Field(..., ge=1, le=100000)


class RequestIn(BaseModel):
    rep_id: int
    month: str = Field(..., pattern=MONTH)
    note: Optional[str] = Field(None, max_length=500)
    lines: List[LineIn] = Field(..., min_length=1, max_length=60)


@router.post("/requests", status_code=201)
async def create_request(data: RequestIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _need(db, current_user, "lead")
    rep = await db.get(Representatives, data.rep_id)
    if rep is None or rep.role != REP_ROLE:
        raise HTTPException(status_code=422, detail="العينات لمندوب الإعلام الطبي")
    items = [l.item_id for l in data.lines]
    if len(set(items)) != len(items):
        raise HTTPException(status_code=422, detail="كل صنف مرة وحدة بالطلب")
    if set(items) - set(await _names(db, items)):
        raise HTTPException(status_code=422, detail="صنف غير معروف")
    r = SampleRequests(rep_id=rep.id, rep_user_id=rep.user_id, month=data.month, status="pending", note=(data.note or "").strip() or None,
                       created_by=str(current_user.id), created_by_name=current_user.name, created_at=rules.now(), updated_at=rules.now())
    db.add(r)
    await db.flush()
    for l in data.lines:
        db.add(SampleRequestLines(request_id=r.id, item_id=l.item_id, quantity=l.quantity))
    await db.commit()
    return (await _requests_out(db, [r]))[0]


async def _request(db: AsyncSession, request_id: int) -> SampleRequests:
    r = await db.get(SampleRequests, request_id)
    if r is None:
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    return r


class LotIn(BaseModel):
    lot_no: str = Field(..., min_length=1, max_length=60)
    expiry_date: date
    quantity: int = Field(..., ge=1, le=100000)


class ApproveLineIn(BaseModel):
    line_id: int
    lots: List[LotIn] = Field(default_factory=list, max_length=10)


class ApproveIn(BaseModel):
    lines: List[ApproveLineIn]


@router.post("/requests/{request_id}/approve")
async def approve_request(request_id: int, data: ApproveIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The print desk hands it out: each line over one or more lots (up to what was asked; a line may
    get none when there is no stock)."""
    await _need(db, current_user, "desk")
    r = await _request(db, request_id)
    if r.status != "pending":
        raise HTTPException(status_code=409, detail="الطلب مو بانتظار الموافقة")
    lines = {l.id: l for l in (await db.execute(select(SampleRequestLines).where(SampleRequestLines.request_id == r.id))).scalars().all()}
    if {a.line_id for a in data.lines} - set(lines) or len({a.line_id for a in data.lines}) != len(data.lines):
        raise HTTPException(status_code=422, detail="سطر غير معروف بالطلب")
    today = _today()
    total = 0
    for a in data.lines:
        line = lines[a.line_id]
        if sum(x.quantity for x in a.lots) > line.quantity:
            raise HTTPException(status_code=422, detail="الكمية أكثر من المطلوب")
        if len({x.lot_no.strip() for x in a.lots}) != len(a.lots):
            raise HTTPException(status_code=422, detail="كل وجبة مرة وحدة بالسطر")
        for x in a.lots:
            if x.expiry_date < today:
                raise HTTPException(status_code=422, detail=f"الوجبة {x.lot_no} منتهية")
            total += x.quantity
    if total == 0:
        raise HTTPException(status_code=422, detail="ما انصرف شي؛ ارفض الطلب بسبب بدل الموافقة")
    for a in data.lines:
        item = lines[a.line_id].item_id
        for x in a.lots:
            no = x.lot_no.strip()
            lot = (await db.execute(select(SampleLots).where(SampleLots.item_id == item, SampleLots.lot_no == no))).scalars().first()
            if lot is None:
                lot = SampleLots(item_id=item, lot_no=no, expiry_date=x.expiry_date, created_by=str(current_user.id), created_at=rules.now())
                db.add(lot)
                await db.flush()
            elif lot.expiry_date != x.expiry_date:
                raise HTTPException(status_code=422, detail=f"الوجبة {no} مسجلة بانتهاء {lot.expiry_date.isoformat()}")
            db.add(SampleRequestLots(line_id=a.line_id, lot_id=lot.id, quantity=x.quantity))
    r.status, r.decided_by, r.decided_by_name, r.decided_at, r.updated_at = "approved", str(current_user.id), current_user.name, rules.now(), rules.now()
    await db.commit()
    return (await _requests_out(db, [r]))[0]


class ReasonIn(BaseModel):
    reason: str = Field(..., min_length=2, max_length=500)


@router.post("/requests/{request_id}/reject")
async def reject_request(request_id: int, data: ReasonIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _need(db, current_user, "desk")
    r = await _request(db, request_id)
    if r.status != "pending":
        raise HTTPException(status_code=409, detail="الطلب مو بانتظار الموافقة")
    r.status, r.reject_reason = "rejected", data.reason.strip()
    r.decided_by, r.decided_by_name, r.decided_at, r.updated_at = str(current_user.id), current_user.name, rules.now(), rules.now()
    await db.commit()
    return (await _requests_out(db, [r]))[0]


@router.post("/requests/{request_id}/cancel")
async def cancel_request(request_id: int, data: ReasonIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The manager takes back a request the print desk has not handled yet."""
    await _need(db, current_user, "lead")
    r = await _request(db, request_id)
    if r.status != "pending":
        raise HTTPException(status_code=409, detail="ينلغى الطلب بس قبل موافقة الطباعة")
    r.status, r.cancel_reason = "cancelled", data.reason.strip()
    r.cancelled_by, r.cancelled_at, r.updated_at = str(current_user.id), rules.now(), rules.now()
    await db.commit()
    return (await _requests_out(db, [r]))[0]


@router.post("/requests/{request_id}/receive")
async def receive_request(request_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """«استلمت»: the samples join the rep's stock now."""
    who = await _need(db, current_user, "rep")
    r = await _request(db, request_id)
    if r.rep_id != who["rep"].id:
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    if r.status == "received":
        return (await _requests_out(db, [r]))[0]  # pressed twice (or resent): once only
    if r.status != "approved":
        raise HTTPException(status_code=409, detail="الطلب بعده ما توافق عليه الطباعة")
    split = (await db.execute(select(SampleRequestLots).join(SampleRequestLines, SampleRequestLines.id == SampleRequestLots.line_id).where(
        SampleRequestLines.request_id == r.id))).scalars().all()
    lots = await rules.lots(db, {s.lot_id for s in split})
    for s in split:
        await rules.add(db, rep_id=r.rep_id, lot=lots[s.lot_id], kind="receive", quantity=s.quantity, request_id=r.id,
                        by_user_id=str(current_user.id), by_name=current_user.name)
    r.status, r.received_at, r.updated_at = "received", rules.now(), rules.now()
    await db.commit()
    return (await _requests_out(db, [r]))[0]


# ---------------------------------------------------------------- returns and counts

class ReturnLineIn(BaseModel):
    lot_id: int
    quantity: int = Field(..., ge=1, le=100000)


class ReturnIn(BaseModel):
    note: Optional[str] = Field(None, max_length=500)
    lines: List[ReturnLineIn] = Field(..., min_length=1, max_length=60)


async def _pending_returns(db: AsyncSession, rep_id: int, skip: Optional[int] = None) -> Dict[int, int]:
    q = select(SampleReturnLines.lot_id, func.sum(SampleReturnLines.quantity)).join(
        SampleReturns, SampleReturns.id == SampleReturnLines.return_id).where(
        SampleReturns.rep_id == rep_id, SampleReturns.status == "pending")
    if skip:
        q = q.where(SampleReturns.id != skip)
    return {l: int(n) for l, n in (await db.execute(q.group_by(SampleReturnLines.lot_id))).all()}


async def _check_return(db: AsyncSession, rep_id: int, lines: List, skip: Optional[int] = None) -> None:
    held = await rules.stock(db, [rep_id])
    out = await _pending_returns(db, rep_id, skip)
    want = defaultdict(int)
    for l in lines:
        want[l.lot_id] += l.quantity
    for lot_id, q in want.items():
        have = held.get((rep_id, lot_id), 0) - out.get(lot_id, 0)
        if q > have:
            raise HTTPException(status_code=422, detail=f"رصيدك من هاي الوجبة {max(have, 0)}، وترجع {q}")


@router.post("/returns", status_code=201)
async def create_return(data: ReturnIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    who = await _need(db, current_user, "rep")
    rep = who["rep"]
    await _check_return(db, rep.id, data.lines)
    r = SampleReturns(rep_id=rep.id, rep_user_id=rep.user_id, status="pending", note=(data.note or "").strip() or None, created_at=rules.now())
    db.add(r)
    await db.flush()
    for l in data.lines:
        db.add(SampleReturnLines(return_id=r.id, lot_id=l.lot_id, quantity=l.quantity))
    await db.commit()
    return (await _returns_out(db, [r]))[0]


async def _return(db: AsyncSession, return_id: int) -> SampleReturns:
    r = await db.get(SampleReturns, return_id)
    if r is None:
        raise HTTPException(status_code=404, detail="الإرجاع غير موجود")
    if r.status != "pending":
        raise HTTPException(status_code=409, detail="الإرجاع مو بالانتظار")
    return r


@router.post("/returns/{return_id}/confirm")
async def confirm_return(return_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The print desk has the samples back: they leave the rep's stock."""
    await _need(db, current_user, "desk")
    r = await _return(db, return_id)
    lines = (await db.execute(select(SampleReturnLines).where(SampleReturnLines.return_id == r.id))).scalars().all()
    await _check_return(db, r.rep_id, lines, skip=r.id)
    lots = await rules.lots(db, {l.lot_id for l in lines})
    for l in lines:
        await rules.add(db, rep_id=r.rep_id, lot=lots[l.lot_id], kind="return", quantity=-l.quantity, return_id=r.id,
                        by_user_id=str(current_user.id), by_name=current_user.name)
    r.status, r.decided_by, r.decided_by_name, r.decided_at = "confirmed", str(current_user.id), current_user.name, rules.now()
    await db.commit()
    return (await _returns_out(db, [r]))[0]


@router.post("/returns/{return_id}/reject")
async def reject_return(return_id: int, data: ReasonIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _need(db, current_user, "desk")
    r = await _return(db, return_id)
    r.status, r.reject_reason = "rejected", data.reason.strip()
    r.decided_by, r.decided_by_name, r.decided_at = str(current_user.id), current_user.name, rules.now()
    await db.commit()
    return (await _returns_out(db, [r]))[0]


class CountIn(BaseModel):
    rep_id: int
    lot_id: int
    counted: int = Field(..., ge=0, le=1000000)
    reason: str = Field(..., min_length=2, max_length=500)


@router.post("/count")
async def record_count(data: CountIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """A stock count: what the rep really holds of a lot. The difference becomes an adjustment."""
    await _need(db, current_user, "lead")
    rep = await db.get(Representatives, data.rep_id)
    lot = await db.get(SampleLots, data.lot_id)
    if rep is None or rep.role != REP_ROLE or lot is None:
        raise HTTPException(status_code=422, detail="المندوب أو الوجبة غير معروفة")
    held = (await rules.stock(db, [rep.id])).get((rep.id, lot.id), 0)
    diff = data.counted - held
    if diff:
        await rules.add(db, rep_id=rep.id, lot=lot, kind="adjust", quantity=diff, reason=data.reason.strip(),
                        by_user_id=str(current_user.id), by_name=current_user.name)
        await db.commit()
    return {"rep_id": rep.id, "lot_id": lot.id, "before": held, "after": data.counted, "difference": diff}


@router.get("/ledger")
async def ledger(rep_id: int, item_id: Optional[int] = None, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Every movement of a rep's stock, newest first (the rep may read his own)."""
    who = await _need(db, current_user, "lead", "desk", "rep")
    if not (who["lead"] or who["desk"]) and who["rep"].id != rep_id:
        raise HTTPException(status_code=403, detail="ليس لديك صلاحية لتنفيذ هذا الإجراء")
    q = select(SampleTransactions).where(SampleTransactions.rep_id == rep_id)
    if item_id:
        q = q.where(SampleTransactions.item_id == item_id)
    rows = (await db.execute(q.order_by(SampleTransactions.id.desc()).limit(500))).scalars().all()
    lots = await rules.lots(db, {t.lot_id for t in rows})
    names = await _names(db, {t.item_id for t in rows})
    return [{"id": t.id, "at": t.at, "kind": t.kind, "item_id": t.item_id, "item_name": names.get(t.item_id), "lot_no": lots[t.lot_id].lot_no,
             "quantity": t.quantity, "call_id": t.call_id, "request_id": t.request_id, "return_id": t.return_id, "reason": t.reason,
             "by_name": t.by_name} for t in rows]
