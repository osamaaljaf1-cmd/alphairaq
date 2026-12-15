import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from schemas.auth import UserResponse
from models.rep_targets import RepTargets
from services.permission_check import require_permission

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/rep-targets", tags=["rep-targets"])


class RepTargetsResponse(BaseModel):
    representative_id: int
    year: int
    month: int
    overall_target_amount: Optional[float] = None
    product_targets: Dict[int, float] = {}


class SetRepTargetsRequest(BaseModel):
    representative_id: int
    year: int
    month: int
    overall_target_amount: Optional[float] = None
    product_targets: Dict[int, float] = {}


async def _load_targets(db: AsyncSession, representative_id: int, year: int, month: int) -> RepTargetsResponse:
    result = await db.execute(
        select(RepTargets).where(
            RepTargets.representative_id == representative_id,
            RepTargets.year == year,
            RepTargets.month == month,
        )
    )
    overall = None
    products: Dict[int, float] = {}
    for row in result.scalars().all():
        if row.product_id is None:
            overall = row.target_amount
        else:
            products[row.product_id] = row.target_qty or 0
    return RepTargetsResponse(
        representative_id=representative_id, year=year, month=month,
        overall_target_amount=overall, product_targets=products,
    )


@router.get("", response_model=RepTargetsResponse)
async def get_rep_targets(
    representative_id: int = Query(...),
    year: int = Query(...),
    month: int = Query(..., ge=1, le=12),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """The saved sales target (overall amount + per-product quantities) for one
    representative in one calendar month."""
    return await _load_targets(db, representative_id, year, month)


@router.put("", response_model=RepTargetsResponse)
async def set_rep_targets(
    data: SetRepTargetsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Replace the target for one rep/month: deletes whatever was saved for
    that rep+year+month and inserts the new overall amount + product rows.
    Requires can_edit permission on the target page — this endpoint
    previously had no permission check at all."""
    await require_permission(db, current_user, "target", "edit")

    await db.execute(
        delete(RepTargets).where(
            RepTargets.representative_id == data.representative_id,
            RepTargets.year == data.year,
            RepTargets.month == data.month,
        )
    )

    if data.overall_target_amount is not None:
        db.add(RepTargets(
            representative_id=data.representative_id,
            year=data.year,
            month=data.month,
            product_id=None,
            target_amount=data.overall_target_amount,
        ))

    for product_id, qty in data.product_targets.items():
        if qty and qty > 0:
            db.add(RepTargets(
                representative_id=data.representative_id,
                year=data.year,
                month=data.month,
                product_id=int(product_id),
                target_qty=qty,
            ))

    await db.commit()
    logger.info(f"Targets saved for rep {data.representative_id} {data.year}-{data.month}")
    return await _load_targets(db, data.representative_id, data.year, data.month)


class BulkTargetItem(BaseModel):
    representative_id: int
    product_id: int
    target_qty: float


class BulkSetTargetsRequest(BaseModel):
    year: int
    month: int
    items: List[BulkTargetItem]


class BulkSetTargetsResponse(BaseModel):
    inserted: int
    updated: int
    removed: int = 0


@router.put("/bulk", response_model=BulkSetTargetsResponse)
async def bulk_set_rep_targets(
    data: BulkSetTargetsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Upsert per-rep per-product target quantities for many reps at once
    (e.g. an Excel import with rep name + product name + quantity columns
    covering several representatives). Unlike PUT /rep-targets, this only
    touches the (rep, product) rows given here and leaves every other
    product target already saved for those reps/month untouched. A row
    with a zero quantity means "not required" and removes an existing
    target for that rep/product. Requires
    can_import permission on the target page, matching the frontend's
    canImport('target') gate on the Excel-import trigger."""
    await require_permission(db, current_user, "target", "import")

    inserted = 0
    updated = 0
    removed = 0
    for item in data.items:
        result = await db.execute(
            select(RepTargets).where(
                RepTargets.representative_id == item.representative_id,
                RepTargets.year == data.year,
                RepTargets.month == data.month,
                RepTargets.product_id == item.product_id,
            )
        )
        row = result.scalar_one_or_none()
        if item.target_qty <= 0:
            # no quantity = the item is not required for this rep
            if row:
                await db.delete(row)
                removed += 1
            continue
        if row:
            row.target_qty = item.target_qty
            updated += 1
        else:
            db.add(RepTargets(
                representative_id=item.representative_id,
                year=data.year,
                month=data.month,
                product_id=item.product_id,
                target_qty=item.target_qty,
            ))
            inserted += 1

    await db.commit()
    logger.info(
        f"Bulk rep targets for {data.year}-{data.month}: {inserted} inserted, {updated} updated, {removed} removed"
    )
    return BulkSetTargetsResponse(inserted=inserted, updated=updated, removed=removed)


# ---------------------------------------------------------------- names remembered from Excel imports
from models.target_import_aliases import Target_import_aliases  # noqa: E402


class AliasItem(BaseModel):
    kind: str  # product | rep
    alias: str  # the name as written in the file, normalized by the app
    target_id: Optional[int] = None  # None = forget this name


class SetAliasesRequest(BaseModel):
    items: List[AliasItem]


@router.get("/aliases")
async def get_import_aliases(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The names linked by hand in earlier target imports: {product: {name: id}, rep: {name: id}}."""
    await require_permission(db, current_user, "target", "view")
    out: Dict[str, Dict[str, int]] = {"product": {}, "rep": {}}
    for kind, alias, target_id in (await db.execute(select(Target_import_aliases.kind, Target_import_aliases.alias, Target_import_aliases.target_id))).all():
        out.setdefault(kind, {})[alias] = target_id
    return out


@router.put("/aliases")
async def set_import_aliases(data: SetAliasesRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Remember (or forget) how a name in a target file maps to a product / representative."""
    await require_permission(db, current_user, "target", "import")
    saved = removed = 0
    for item in data.items:
        alias = " ".join((item.alias or "").split()).lower()
        if item.kind not in ("product", "rep") or not alias:
            continue
        row = (await db.execute(select(Target_import_aliases).where(Target_import_aliases.kind == item.kind, Target_import_aliases.alias == alias))).scalar_one_or_none()
        if item.target_id is None:
            if row:
                await db.delete(row)
                removed += 1
        elif row:
            row.target_id = item.target_id
            saved += 1
        else:
            db.add(Target_import_aliases(kind=item.kind, alias=alias, target_id=item.target_id))
            saved += 1
    await db.commit()
    return {"saved": saved, "removed": removed}


# ---------- Achievement: what was sold in a month / quarter, counted on the server ----------
# The Target page used to download the latest 500 orders / 2000 order lines and add them up in the
# browser, which silently undercounts once the history grows past those caps. This adds up every
# order of the period in the database instead:
#   * a sale is an order once it is printed (printed / delivering / delivered), and it belongs to the
#     day it was printed (Baghdad time): created 30/10, printed 1/11 = a November sale;
#   * the order count and the active pharmacies still go by the day the order was created (rejected
#     and cancelled orders left out);
#   * approved returns of the period are taken off, valued at the item's current price, and belong to
#     the rep who entered them (services.metrics: the same rule on every screen).
COUNTED_ORDER_STATUSES = ("printed", "delivering", "delivered")
_BAGHDAD = timezone(timedelta(hours=3))


class ProductAchievement(BaseModel):
    sold_qty: float = 0
    sold_amount: float = 0
    returned_qty: float = 0


class AchievementBucket(BaseModel):
    count: int = 0
    total: float = 0


class AchievementResponse(BaseModel):
    year: int
    months: List[int]
    orders_count: int  # orders entered in the period, rejected / cancelled left out
    counted_orders_count: int
    gross_total: float  # sum of the counted orders' totals
    returns_count: int
    returns_total: float
    active_pharmacy_ids: List[int]  # pharmacies with any order in the period
    products: Dict[int, ProductAchievement]
    buckets: List[AchievementBucket]  # a month: 4 weeks (1-7, 8-14, 15-21, 22-end); a quarter: its months


@router.get("/achievement", response_model=AchievementResponse)
async def get_achievement(
    year: int = Query(..., ge=2000, le=2100),
    months: str = Query(..., description="One month (11) or a quarter's months (10,11,12)"),
    representative_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    from fastapi import HTTPException
    from sqlalchemy import func
    from models.orders import Orders
    from models.order_items import Order_items
    from models.products import Products
    from models.representatives import Representatives
    from models.returns import Returns
    from services.access import require_view_any, visible_records
    from services.permission_check import resolve_user_role
    from services.metrics import NOT_ENTERED_STATUSES

    try:
        month_list = sorted({int(m) for m in months.split(",") if m.strip()})
    except ValueError:
        raise HTTPException(status_code=400, detail="months must be numbers")
    if not month_list or any(m < 1 or m > 12 for m in month_list) or month_list[-1] - month_list[0] != len(month_list) - 1:
        raise HTTPException(status_code=400, detail="months must be consecutive numbers 1-12")

    await require_view_any(db, current_user, ("target",))
    role = await resolve_user_role(db, current_user)

    start = datetime(year, month_list[0], 1, tzinfo=_BAGHDAD)
    end_y, end_m = (year + 1, 1) if month_list[-1] == 12 else (year, month_list[-1] + 1)
    end = datetime(end_y, end_m, 1, tzinfo=_BAGHDAD).astimezone(timezone.utc)
    start = start.astimezone(timezone.utc)

    rep_user_id = None
    if representative_id is not None and role != "rep":
        rep_user_id = (await db.execute(select(Representatives.user_id).where(Representatives.id == representative_id))).scalar()

    def scoped(model, user_ids, where, day=None):
        day = model.created_at if day is None else day
        conds = [day >= start, day < end]
        if role == "rep":  # a rep: only what they entered themselves, as the page always showed
            conds.append(model.user_id == str(current_user.id))
        else:
            if where is not None:
                conds.append(where)
            elif user_ids is not None:
                conds.append(model.user_id.in_(user_ids or {""}))
            if representative_id is not None:
                if model is Returns:  # a return comes off the sales of the rep who entered it
                    conds.append(model.user_id == (rep_user_id or ""))
                else:
                    conds.append(model.representative_id == representative_id)
        return conds

    o_ids, o_where = await visible_records(db, current_user, Orders)
    order_rows = (await db.execute(
        select(Orders.id, Orders.pharmacy_id).where(*scoped(Orders, o_ids, o_where), Orders.status.notin_(NOT_ENTERED_STATUSES))
    )).all()
    active = {pharmacy_id for _, pharmacy_id in order_rows if pharmacy_id is not None}

    printed_day = func.coalesce(Orders.printed_at, Orders.created_at)  # every printed order has printed_at; just in case
    sale_rows = (await db.execute(
        select(Orders.id, Orders.total_amount, printed_day)
        .where(Orders.status.in_(COUNTED_ORDER_STATUSES), *scoped(Orders, o_ids, o_where, printed_day))
    )).all()

    buckets = [AchievementBucket() for _ in (range(4) if len(month_list) == 1 else month_list)]
    counted_ids: List[int] = []
    gross = 0.0
    for oid, total, day in sale_rows:
        counted_ids.append(oid)
        gross += total or 0
        if isinstance(day, str):  # SQLite hands coalesce() back as text
            day = datetime.fromisoformat(day)
        local = (day if day.tzinfo else day.replace(tzinfo=timezone.utc)).astimezone(_BAGHDAD)
        idx = min((local.day - 1) // 7, 3) if len(month_list) == 1 else month_list.index(local.month)
        buckets[idx].count += 1
        buckets[idx].total += total or 0

    products: Dict[int, ProductAchievement] = {}
    if counted_ids:
        for pid, qty, amount in (await db.execute(
            # pieces toward the target = sold + free bonus; the amount stays the sold pieces x price
            select(Order_items.product_id, func.sum(Order_items.quantity + func.coalesce(Order_items.gift_qty, 0)),
                   func.sum(Order_items.quantity * Order_items.unit_price))
            .where(Order_items.order_id.in_(counted_ids))
            .group_by(Order_items.product_id)
        )).all():
            products[pid] = ProductAchievement(sold_qty=qty or 0, sold_amount=amount or 0)

    r_ids, r_where = await visible_records(db, current_user, Returns)
    return_rows = (await db.execute(
        select(Returns.product_id, Returns.quantity, Products.price)
        .outerjoin(Products, Products.id == Returns.product_id)
        .where(Returns.status == "approved", *scoped(Returns, r_ids, r_where))
    )).all()
    returns_total = 0.0
    for pid, qty, price in return_rows:
        returns_total += (price or 0) * (qty or 0)
        if pid is not None:
            products.setdefault(pid, ProductAchievement()).returned_qty += qty or 0

    return AchievementResponse(
        year=year, months=month_list,
        orders_count=len(order_rows), counted_orders_count=len(counted_ids), gross_total=gross,
        returns_count=len(return_rows), returns_total=returns_total,
        active_pharmacy_ids=sorted(active), products=products, buckets=buckets,
    )
