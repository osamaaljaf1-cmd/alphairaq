"""Server-side pages for the long lists (orders, pharmacy visits).

The Orders and pharmacy-visits pages used to download every order / visit (plus every order line and
every pharmacy) and filter them in the browser: fine with a few hundred rows, slow on an iPad once the
data grows, and orders past the first 500 silently never showed. These endpoints take the same filters
the pages offer, filter and count in SQL, and return one page (25 / 50 rows) with what a row needs.

Visibility is the same as the existing list endpoints: ``mine`` = the caller's own records (what a rep
gets from GET /entities/orders), otherwise ``visible_records`` / ``visible_user_ids`` as in /all. The
page-level narrowing the screen applies on top (a manager's assigned reps, the delivery statuses) is
sent by the page as ``rep_ids`` / ``statuses``: it can only narrow what the caller may already see."""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, and_, case, cast, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.activity_logs import Activity_logs
from models.areas import Areas
from models.doctors import Doctors
from models.order_items import Order_items
from models.orders import Orders
from models.pharmacies import Pharmacies
from routers.activity_logs import Activity_logsResponse
from routers.order_items import Order_itemsResponse
from routers.orders import OrdersResponse
from schemas.auth import UserResponse
from services.access import require_view_any, visible_records, visible_user_ids

router = APIRouter(prefix="/api/v1/list-pages", tags=["list-pages"])

ORDER_VIEW_PAGES = ("orders", "dashboard", "target", "returns", "pharmacy_visits", "doctor_visits", "rep_operations")
VISIT_VIEW_PAGES = ("dashboard", "pharmacy_visits", "doctor_visits", "rep_activity_map", "rep_operations", "orders", "returns", "debts", "target")

# ---------- Arabic folding (the same as foldArabic in the Orders page) ----------
_SPACES = [" ", "​", "‌", "‍", "‎", "‏", "‪", "‫", "‬", "‭",
           "‮", "⁦", "⁧", "⁨", "⁩", "﻿", "\t", "\n", "\r"]
_DROP = [chr(c) for c in range(0x064B, 0x0660)] + ["ٰ", "ـ"]
_SWAP = [("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"),
         ("ى", "ي"), ("ة", "ه")]


def fold_text(value: Optional[str]) -> str:
    """A name as the search compares it: letter forms folded, diacritics / tatweel / hidden spaces dropped,
    spaces collapsed, lower case."""
    s = value or ""
    for ch in _SPACES:
        s = s.replace(ch, " ")
    for ch in _DROP:
        s = s.replace(ch, "")
    for a, b in _SWAP:
        s = s.replace(a, b)
    return " ".join(s.split()).lower()


def fold_sql(column):
    """SQL twin of fold_text (portable: plain replace() calls, so SQLite tests run it too)."""
    expr = func.coalesce(cast(column, String), "")
    for ch in _SPACES:
        expr = func.replace(expr, ch, " ")
    for ch in _DROP:
        expr = func.replace(expr, ch, "")
    for a, b in _SWAP:
        expr = func.replace(expr, a, b)
    for _ in range(3):
        expr = func.replace(expr, "  ", " ")
    return func.lower(func.trim(expr))


def _ids(raw: Optional[str]) -> Optional[list[int]]:
    if raw is None or raw == "":
        return None
    try:
        return [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail="قائمة أرقام غير صحيحة")


def _words(raw: Optional[str]) -> Optional[list[str]]:
    if not raw:
        return None
    return [x.strip() for x in raw.split(",") if x.strip()]


def _dt(raw: Optional[str], name: str) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"تاريخ غير صحيح: {name}")


async def _order_scope(db: AsyncSession, current_user: UserResponse, mine: bool) -> list:
    if mine:
        return [Orders.user_id == str(current_user.id)]
    await require_view_any(db, current_user, ORDER_VIEW_PAGES)
    user_ids, where = await visible_records(db, current_user, Orders)
    conds = []
    if user_ids is not None:
        conds.append(Orders.user_id.in_(user_ids))
    if where is not None:
        conds.append(where)
    return conds


# ---------- Orders ----------
@router.get("/orders")
async def orders_page(
    mine: bool = Query(False, description="only the caller's own orders (a rep)"),
    statuses: Optional[str] = Query(None, description="comma list: only these statuses"),
    status: Optional[str] = Query(None, description="one status ('all' / empty = any)"),
    rep_ids: Optional[str] = Query(None, description="comma list: only these reps' orders"),
    rep_id: Optional[int] = Query(None),
    area_id: Optional[str] = Query(None, description="an area id, or 'none' = pharmacy without an area"),
    q: Optional[str] = Query(None, description="customer name / number, or #order"),
    order_id: Optional[int] = Query(None, description="just this order (a link from a notification)"),
    skip: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    conds = await _order_scope(db, current_user, mine)
    if order_id is not None:
        conds.append(Orders.id == order_id)
    status_list = _words(statuses)
    if status_list is not None:
        conds.append(Orders.status.in_(status_list))
    if status and status != "all":
        conds.append(Orders.status == status)
    rep_list = _ids(rep_ids)
    if rep_list is not None:
        conds.append(Orders.representative_id.in_(rep_list or [-1]))
    if rep_id is not None:
        conds.append(Orders.representative_id == rep_id)
    if area_id and area_id != "all":
        if area_id == "none":
            in_area = select(Pharmacies.id).where(Pharmacies.area_id.is_(None))
        else:
            try:
                in_area = select(Pharmacies.id).where(Pharmacies.area_id == int(area_id))
            except ValueError:
                raise HTTPException(status_code=400, detail="منطقة غير صحيحة")
        conds.append(Orders.pharmacy_id.in_(in_area))
    term = fold_text(q)
    if term:
        order_no = term.lstrip("#")
        ph = select(Pharmacies.id).where(or_(fold_sql(Pharmacies.name).contains(term, autoescape=True),
                                             fold_sql(Pharmacies.customer_number).contains(term, autoescape=True)))
        dr = select(Doctors.id).where(or_(fold_sql(Doctors.name).contains(term, autoescape=True),
                                          fold_sql(Doctors.customer_number).contains(term, autoescape=True)))
        hits = [Orders.pharmacy_id.in_(ph), Orders.doctor_id.in_(dr)]
        if order_no.isdigit():
            hits.append(Orders.id == int(order_no))
        conds.append(or_(*hits))

    where = and_(*conds) if conds else true()
    total = (await db.execute(select(func.count(Orders.id)).where(where))).scalar() or 0
    rows = (await db.execute(
        select(Orders).where(where).order_by(Orders.created_at.desc().nullslast(), Orders.id.desc()).offset(skip).limit(limit)
    )).scalars().all()

    ids = [o.id for o in rows]
    lines = []
    if ids:
        lines = (await db.execute(select(Order_items).where(Order_items.order_id.in_(ids)).order_by(Order_items.id))).scalars().all()
    ph_ids = {o.pharmacy_id for o in rows if o.pharmacy_id}
    dr_ids = {o.doctor_id for o in rows if o.doctor_id}
    ph_rows = (await db.execute(select(Pharmacies.id, Pharmacies.name, Pharmacies.area_id).where(Pharmacies.id.in_(ph_ids)))).all() if ph_ids else []
    dr_names = dict((await db.execute(select(Doctors.id, Doctors.name).where(Doctors.id.in_(dr_ids)))).all()) if dr_ids else {}
    ph_info = {r[0]: (r[1], r[2]) for r in ph_rows}

    items = []
    for o in rows:
        d = OrdersResponse.model_validate(o).model_dump()
        name, area = ph_info.get(o.pharmacy_id, (None, None))
        d.update(pharmacy_name=name, pharmacy_area_id=area, doctor_name=dr_names.get(o.doctor_id) if o.doctor_id else None)
        items.append(d)
    return {
        "items": items,
        "lines": [Order_itemsResponse.model_validate(li).model_dump() for li in lines],
        "total": total,
        "skip": skip,
        "limit": limit,
    }


@router.get("/orders/delivery-summary")
async def delivery_summary(
    rep_ids: Optional[str] = Query(None, description="comma list: only these reps' orders"),
    today_start: Optional[str] = Query(None, description="ISO start of the caller's today"),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """The delivery account's lists per area: ready (printed), out (delivering), the amount still to
    deliver, and how many were delivered today. Area = the order's pharmacy area (null = none)."""
    conds = await _order_scope(db, current_user, False)
    rep_list = _ids(rep_ids)
    if rep_list is not None:
        conds.append(Orders.representative_id.in_(rep_list or [-1]))
    since = _dt(today_start, "today_start")
    delivered_today = and_(Orders.status == "delivered", Orders.delivered_at >= since) if since else False
    conds.append(or_(Orders.status.in_(["printed", "delivering"]), delivered_today))
    is_ready = case((Orders.status == "printed", 1), else_=0)
    is_out = case((Orders.status == "delivering", 1), else_=0)
    is_done = case((Orders.status == "delivered", 1), else_=0)
    open_amount = case((Orders.status.in_(["printed", "delivering"]), func.coalesce(Orders.total_amount, 0)), else_=0)
    rows = (await db.execute(
        select(Pharmacies.area_id, func.sum(is_ready), func.sum(is_out), func.sum(open_amount), func.sum(is_done))
        .select_from(Orders)
        .outerjoin(Pharmacies, Pharmacies.id == Orders.pharmacy_id)
        .where(and_(*conds))
        .group_by(Pharmacies.area_id)
    )).all()
    return {"areas": [
        {"area_id": r[0], "ready": int(r[1] or 0), "out": int(r[2] or 0), "amount": float(r[3] or 0), "delivered_today": int(r[4] or 0)}
        for r in rows
    ]}


# ---------- Pharmacy visits ----------
@router.get("/pharmacy-visits")
async def pharmacy_visits_page(
    mine: bool = Query(False, description="only the caller's own visits"),
    since: Optional[str] = Query(None, description="ISO: visits at or after"),
    until: Optional[str] = Query(None, description="ISO: visits before"),
    area_id: Optional[int] = Query(None),
    pharmacy_id: Optional[int] = Query(None),
    rep_id: Optional[int] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    conds = [Activity_logs.type == "pharmacy_visit"]
    if mine:
        conds.append(Activity_logs.user_id == str(current_user.id))
    else:
        await require_view_any(db, current_user, VISIT_VIEW_PAGES)
        user_ids = await visible_user_ids(db, current_user)
        if user_ids is not None:
            conds.append(Activity_logs.user_id.in_(user_ids))
    start, end = _dt(since, "since"), _dt(until, "until")
    if start:
        conds.append(Activity_logs.timestamp >= start)
    if end:
        conds.append(Activity_logs.timestamp < end)
    if area_id is not None:
        # a pharmacy is in the area by its area_id, or (older rows) by the area name typed on it
        area_name = (await db.execute(select(Areas.name).where(Areas.id == area_id))).scalar()
        by_name = []
        if area_name and area_name.strip():
            by_name = [func.lower(func.trim(Pharmacies.area)) == area_name.strip().lower()]
        conds.append(Activity_logs.pharmacy_id.in_(select(Pharmacies.id).where(or_(Pharmacies.area_id == area_id, *by_name))))
    if pharmacy_id is not None:
        conds.append(Activity_logs.pharmacy_id == pharmacy_id)
    if rep_id is not None:
        conds.append(Activity_logs.rep_id == rep_id)

    where = and_(*conds)
    total = (await db.execute(select(func.count(Activity_logs.id)).where(where))).scalar() or 0
    rows = (await db.execute(
        select(Activity_logs).where(where).order_by(Activity_logs.timestamp.desc().nullslast(), Activity_logs.id.desc()).offset(skip).limit(limit)
    )).scalars().all()
    from services.visit_outcomes import outcome_labels

    labels = await outcome_labels(db, [r.id for r in rows])  # the visit's result (none for older visits)
    return {
        "items": [{**Activity_logsResponse.model_validate(r).model_dump(), "outcome_label": labels.get(r.id)} for r in rows],
        "total": total,
        "skip": skip,
        "limit": limit,
    }
