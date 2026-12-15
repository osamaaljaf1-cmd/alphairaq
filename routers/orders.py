import json
import logging
from typing import List, Optional

from datetime import datetime, date, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.data_guard import actor_label
from core.database import get_db
from services.orders import OrderLocked, OrdersService
from dependencies.auth import get_current_user
from schemas.auth import UserResponse
from models.orders import Orders
from services.access import require_view_any, visible_records, visible_user_ids
from models.representatives import Representatives
from services.feature_permissions import require_feature
from services.permission_check import require_permission, resolve_user_role

# Set up logging
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/entities/orders", tags=["orders"])


async def _owner_filter(db: AsyncSession, current_user: UserResponse) -> Optional[str]:
    """Resolve the user_id to pass to OrdersService.get_by_id/update/delete():
    None lets a privileged caller act on any order, a string restricts to
    their own.

    Reps may only act on their own orders. Everyone else (admin, accounting,
    manager, delivery, or any account with no representative row at all,
    e.g. an app_user-only account) can act on any order — mirrors the
    role split used for customer visibility in services/area_scope.py.
    Without this, a manager/accounting approval on another rep's order
    would look up the order filtered to the approver's own user_id, find
    nothing, and 404 instead of advancing the workflow."""
    rep_result = await db.execute(
        select(Representatives).where(Representatives.user_id == current_user.id)
    )
    rep = rep_result.scalar_one_or_none()
    if rep and rep.role == "rep":
        return str(current_user.id)
    return None


# Which action permission each workflow stage needs (see services/feature_permissions)
_STAGE_FEATURE = {
    "manager_approved": "orders_manager_approval",
    "accounting_approved": "orders_accounting_approval",
    "printed": "orders_printing",
    "delivering": "orders_delivery",
    "delivered": "orders_delivery",
}
# Fields a workflow step writes along with the status; anything else is an ordinary edit
_WORKFLOW_FIELDS = {
    "status", "approved_at", "approved_by", "manager_approved_at", "manager_approved_by",
    "accounting_approved_at", "accounting_approved_by", "printed_at", "printed_by",
    "delivered_at", "delivered_by",
}


async def _authorize_order_update(db: AsyncSession, current_user: UserResponse, current_status: Optional[str], update_dict: dict) -> None:
    """Changing an order's status is a workflow step with its own permission
    (manager approval / accounting approval / printing / delivery); rejecting
    belongs to whoever holds the order at that stage. Any other change to an order
    (its lines, totals, customer, notes) is an edit, and edits go through
    /api/v1/order-edits, which knows who may change what at which stage and keeps a
    log; this endpoint refuses them. Without this every logged-in account could push
    any order to any status, and a rep could rewrite an order that was already approved."""
    new_status = update_dict.get("status")
    is_transition = bool(new_status) and new_status != current_status
    if current_status == "canceled":
        raise HTTPException(status_code=409, detail="الطلب ملغي، ما يتغيّر")
    if is_transition:
        if new_status == "rejected":
            feature = "orders_manager_approval" if current_status == "pending" else "orders_accounting_approval"
        else:
            feature = _STAGE_FEATURE.get(new_status)
        if feature:
            await require_feature(db, current_user, feature)
            if set(update_dict) <= _WORKFLOW_FIELDS:
                return
    raise HTTPException(status_code=409, detail="تعديل الطلب يتم من زر «تعديل الطلب» حسب مرحلة الطلب")


# ---------- Pydantic Schemas ----------
class OrdersData(BaseModel):
    """Entity data schema (for create/update)"""
    representative_id: Optional[int] = None
    pharmacy_id: int
    doctor_id: Optional[int] = None
    status: str
    total_amount: Optional[float] = None
    bonus_total: Optional[float] = None
    notes: Optional[str] = None
    created_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    approved_by: Optional[str] = None
    manager_approved_at: Optional[datetime] = None
    manager_approved_by: Optional[str] = None
    accounting_approved_at: Optional[datetime] = None
    accounting_approved_by: Optional[str] = None
    printed_at: Optional[datetime] = None
    printed_by: Optional[str] = None
    delivered_at: Optional[datetime] = None
    delivered_by: Optional[str] = None


class OrdersUpdateData(BaseModel):
    """Update entity data (partial updates allowed)"""
    representative_id: Optional[int] = None
    pharmacy_id: Optional[int] = None
    doctor_id: Optional[int] = None
    status: Optional[str] = None
    total_amount: Optional[float] = None
    bonus_total: Optional[float] = None
    notes: Optional[str] = None
    created_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    approved_by: Optional[str] = None
    manager_approved_at: Optional[datetime] = None
    manager_approved_by: Optional[str] = None
    accounting_approved_at: Optional[datetime] = None
    accounting_approved_by: Optional[str] = None
    printed_at: Optional[datetime] = None
    printed_by: Optional[str] = None
    delivered_at: Optional[datetime] = None
    delivered_by: Optional[str] = None


class OrdersResponse(BaseModel):
    """Entity response schema"""
    id: int
    user_id: str
    representative_id: Optional[int] = None
    pharmacy_id: int
    doctor_id: Optional[int] = None
    status: str
    total_amount: Optional[float] = None
    bonus_total: Optional[float] = None
    notes: Optional[str] = None
    created_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    approved_by: Optional[str] = None
    manager_approved_at: Optional[datetime] = None
    manager_approved_by: Optional[str] = None
    accounting_approved_at: Optional[datetime] = None
    accounting_approved_by: Optional[str] = None
    printed_at: Optional[datetime] = None
    printed_by: Optional[str] = None
    delivered_at: Optional[datetime] = None
    delivered_by: Optional[str] = None
    canceled_at: Optional[datetime] = None
    canceled_by: Optional[str] = None
    cancel_reason: Optional[str] = None

    class Config:
        from_attributes = True


class OrdersListResponse(BaseModel):
    """List response schema"""
    items: List[OrdersResponse]
    total: int
    skip: int
    limit: int


class OrdersBatchCreateRequest(BaseModel):
    """Batch create request"""
    items: List[OrdersData]


class OrdersBatchUpdateItem(BaseModel):
    """Batch update item"""
    id: int
    updates: OrdersUpdateData


class OrdersBatchUpdateRequest(BaseModel):
    """Batch update request"""
    items: List[OrdersBatchUpdateItem]


class OrdersBatchDeleteRequest(BaseModel):
    """Batch delete request"""
    ids: List[int]


# ---------- Routes ----------
@router.get("", response_model=OrdersListResponse)
async def query_orderss(
    query: str = Query(None, description="Query conditions (JSON string)"),
    sort: str = Query(None, description="Sort field (prefix with '-' for descending)"),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(20, ge=1, le=2000, description="Max number of records to return"),
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Query orderss with filtering, sorting, and pagination (user can only see their own records)"""
    logger.debug(f"Querying orderss: query={query}, sort={sort}, skip={skip}, limit={limit}, fields={fields}")
    
    service = OrdersService(db)
    try:
        # Parse query JSON if provided
        query_dict = None
        if query:
            try:
                query_dict = json.loads(query)
            except json.JSONDecodeError:
                raise HTTPException(status_code=400, detail="Invalid query JSON format")
        
        result = await service.get_list(
            skip=skip, 
            limit=limit,
            query_dict=query_dict,
            sort=sort,
            user_id=str(current_user.id),
        )
        logger.debug(f"Found {result['total']} orderss")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying orderss: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/all", response_model=OrdersListResponse)
async def query_orderss_all(
    query: str = Query(None, description="Query conditions (JSON string)"),
    sort: str = Query(None, description="Sort field (prefix with '-' for descending)"),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(20, ge=1, le=2000, description="Max number of records to return"),
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await require_view_any(db, current_user, ("orders", "dashboard", "target", "returns", "pharmacy_visits", "doctor_visits", "rep_operations"))
    user_ids, where = await visible_records(db, current_user, Orders)
    # Query orderss with filtering, sorting, and pagination without user limitation
    logger.debug(f"Querying orderss: query={query}, sort={sort}, skip={skip}, limit={limit}, fields={fields}")

    service = OrdersService(db)
    try:
        # Parse query JSON if provided
        query_dict = None
        if query:
            try:
                query_dict = json.loads(query)
            except json.JSONDecodeError:
                raise HTTPException(status_code=400, detail="Invalid query JSON format")

        result = await service.get_list(
            user_ids=user_ids,
            where=where,
            skip=skip,
            limit=limit,
            query_dict=query_dict,
            sort=sort
        )
        logger.debug(f"Found {result['total']} orderss")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying orderss: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/{id}", response_model=OrdersResponse)
async def get_orders(
    id: int,
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a single orders by ID. Reps are restricted to their own orders;
    other roles can fetch any order (see _owner_filter)."""
    logger.debug(f"Fetching orders with id: {id}, fields={fields}")

    service = OrdersService(db)
    try:
        owner_filter = await _owner_filter(db, current_user)
        result = await service.get_by_id(id, user_id=owner_filter)
        if not result:
            logger.warning(f"Orders with id {id} not found")
            raise HTTPException(status_code=404, detail="Orders not found")
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching orders {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("", response_model=OrdersResponse, status_code=201)
async def create_orders(
    data: OrdersData,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new orders (needs add on the orders page)"""
    await require_permission(db, current_user, "orders", "add")
    logger.debug(f"Creating new orders with data: {data}")
    
    service = OrdersService(db)
    try:
        result = await service.create(data.model_dump(), user_id=str(current_user.id))
        if not result:
            raise HTTPException(status_code=400, detail="Failed to create orders")
        
        logger.info(f"Orders created successfully with id: {result.id}")
        return result
    except ValueError as e:
        logger.error(f"Validation error creating orders: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating orders: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/batch", response_model=List[OrdersResponse], status_code=201)
async def create_orderss_batch(
    request: OrdersBatchCreateRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create multiple orderss in a single request (needs add on the orders page)"""
    await require_permission(db, current_user, "orders", "add")
    logger.debug(f"Batch creating {len(request.items)} orderss")
    
    service = OrdersService(db)
    results = []
    
    try:
        for item_data in request.items:
            result = await service.create(item_data.model_dump(), user_id=str(current_user.id))
            if result:
                results.append(result)
        
        logger.info(f"Batch created {len(results)} orderss successfully")
        return results
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch create: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch create failed")


@router.put("/batch", response_model=List[OrdersResponse])
async def update_orderss_batch(
    request: OrdersBatchUpdateRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update multiple orderss in a single request (requires ownership)"""
    logger.debug(f"Batch updating {len(request.items)} orderss")
    
    service = OrdersService(db)
    results = []
    
    try:
        for item in request.items:
            # Only include non-None values for partial updates
            update_dict = {k: v for k, v in item.updates.model_dump().items() if v is not None}
            current = await service.get_by_id(item.id, user_id=str(current_user.id))
            if current is None:
                continue
            await _authorize_order_update(db, current_user, current.status, update_dict)
            result = await service.update(item.id, update_dict, user_id=str(current_user.id))
            if result:
                results.append(result)
                if update_dict.get("status") == "printed":
                    from services.report_engine import refresh_pharmacy_alerts

                    await refresh_pharmacy_alerts(db, result.pharmacy_id)
        
        logger.info(f"Batch updated {len(results)} orderss successfully")
        return results
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch update: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch update failed")


@router.put("/{id}", response_model=OrdersResponse)
async def update_orders(
    id: int,
    data: OrdersUpdateData,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update an existing orders. Reps are restricted to their own orders;
    other roles (manager/accounting approving another rep's order, etc.)
    can update any order (see _owner_filter)."""
    logger.debug(f"Updating orders {id} with data: {data}")

    service = OrdersService(db)
    try:
        # Only include non-None values for partial updates
        update_dict = {k: v for k, v in data.model_dump().items() if v is not None}
        owner_filter = await _owner_filter(db, current_user)
        current = await service.get_by_id(id, user_id=owner_filter)
        if current is None:
            raise HTTPException(status_code=404, detail="Orders not found")
        await _authorize_order_update(db, current_user, current.status, update_dict)
        result = await service.update(id, update_dict, user_id=owner_filter)
        if not result:
            logger.warning(f"Orders with id {id} not found for update")
            raise HTTPException(status_code=404, detail="Orders not found")
        if update_dict.get("status") == "printed":  # a sale now: the pharmacy's smart alerts may close
            from services.report_engine import refresh_pharmacy_alerts

            await refresh_pharmacy_alerts(db, result.pharmacy_id)
        
        logger.info(f"Orders {id} updated successfully")
        return result
    except HTTPException:
        raise
    except ValueError as e:
        logger.error(f"Validation error updating orders {id}: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating orders {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


# an order is cancelled (never deleted once accounting has it) by these roles, with a reason
_CANCEL_ROLES = {"admin", "accounting"}


async def _can_cancel(db: AsyncSession, current_user: UserResponse) -> bool:
    role = await resolve_user_role(db, current_user)
    return role is None or role in _CANCEL_ROLES  # None: a bootstrap account outside the role system


class CancelOrderRequest(BaseModel):
    reason: str


@router.post("/{id}/cancel", response_model=OrdersResponse)
async def cancel_order(
    id: int,
    data: CancelOrderRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cancel an order: status canceled with who, when and the (mandatory) reason. The order stays
    in every list as «ملغي» and leaves the sales figures (they count printed/delivering/delivered)."""
    if not await _can_cancel(db, current_user):
        raise HTTPException(status_code=403, detail="إلغاء الطلب للمدير والحسابات فقط")
    reason = (data.reason or "").strip()
    if len(reason) < 3:
        raise HTTPException(status_code=422, detail="اكتب سبب الإلغاء")
    if len(reason) > 500:
        raise HTTPException(status_code=422, detail="سبب الإلغاء طويل")
    order = await OrdersService(db).get_by_id(id)
    if not order:
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    if order.status == "canceled":
        raise HTTPException(status_code=409, detail=f"الطلب #{id} ملغي من قبل")
    order.status = "canceled"
    order.canceled_at = datetime.now(timezone.utc)
    order.canceled_by = actor_label()
    order.cancel_reason = reason
    await db.commit()
    await db.refresh(order)
    logger.info("Order %s canceled by %s: %s", id, current_user.id, reason)
    return order


@router.delete("/batch")
async def delete_orderss_batch(
    request: OrdersBatchDeleteRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Soft-delete several orders. Requires can_delete on the orders page; reps only their own
    orders (see _owner_filter). Orders past accounting are skipped (listed in `locked`): they are
    cancelled with a reason instead."""
    await require_permission(db, current_user, "orders", "delete")
    service = OrdersService(db)
    deleted_count = 0
    locked: List[int] = []
    owner_filter = await _owner_filter(db, current_user)

    try:
        for item_id in request.ids:
            try:
                if await service.delete(item_id, user_id=owner_filter):
                    deleted_count += 1
            except OrderLocked:
                locked.append(item_id)
        message = f"تم حذف {deleted_count} طلب"
        if locked:
            message += f"، وما انحذف {len(locked)} لأنها بعد الحسابات (تُلغى مع سبب)"
        return {"message": message, "deleted_count": deleted_count, "locked": locked}
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch delete: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch delete failed")


@router.delete("/{id}")
async def delete_orders(
    id: int,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a single orders by ID. Requires can_delete permission on the
    orders page; reps are further restricted to their own orders (see
    _owner_filter)."""
    await require_permission(db, current_user, "orders", "delete")
    logger.debug(f"Deleting orders with id: {id}")

    service = OrdersService(db)
    try:
        owner_filter = await _owner_filter(db, current_user)
        try:
            success = await service.delete(id, user_id=owner_filter)
        except OrderLocked as locked:
            raise HTTPException(status_code=409, detail=str(locked))
        if not success:
            logger.warning(f"Orders with id {id} not found for deletion")
            raise HTTPException(status_code=404, detail="Orders not found")
        
        logger.info(f"Orders {id} deleted successfully")
        return {"message": "Orders deleted successfully", "id": id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting orders {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")