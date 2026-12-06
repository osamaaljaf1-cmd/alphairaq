import json
import logging
from typing import List, Optional


from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from services.order_items import Order_itemsService
from dependencies.auth import get_current_user
from schemas.auth import UserResponse
from models.order_items import Order_items
from services.access import require_view_any, visible_records, visible_user_ids
from models.orders import Orders
from services.permission_check import require_permission

# Set up logging
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/entities/order_items", tags=["order_items"])

EDIT_VIA_ORDER = "أصناف الطلب تُعدَّل من زر «تعديل الطلب» حسب مرحلة الطلب"


async def _ensure_may_add_items(db: AsyncSession, current_user: UserResponse, order_ids) -> None:
    """Lines are added only while a new order is being made: to an order that is still pending, that
    the caller made, by someone who may add (or edit) orders. Changing or removing lines of an order
    that exists is an edit and goes through /api/v1/order-edits, which knows the stage rules."""
    try:
        await require_permission(db, current_user, "orders", "add")
    except HTTPException:
        await require_permission(db, current_user, "orders", "edit")
    for order_id in set(order_ids):
        order = (await db.execute(select(Orders).where(Orders.id == order_id))).scalar_one_or_none()
        if order is None:
            raise HTTPException(status_code=404, detail="الطلب غير موجود")
        if order.user_id != str(current_user.id):
            raise HTTPException(status_code=403, detail="لا يمكنك إضافة أصناف إلى طلب غيرك")
        if order.status != "pending":
            raise HTTPException(status_code=409, detail=EDIT_VIA_ORDER)


# ---------- Pydantic Schemas ----------
class Order_itemsData(BaseModel):
    """Entity data schema (for create/update)"""
    order_id: int
    product_id: int
    quantity: int
    unit_price: float
    bonus_amount: Optional[float] = None
    agreement_id: Optional[int] = None
    gift_qty: Optional[int] = None
    has_deal: Optional[bool] = None


class Order_itemsUpdateData(BaseModel):
    """Update entity data (partial updates allowed)"""
    order_id: Optional[int] = None
    product_id: Optional[int] = None
    quantity: Optional[int] = None
    unit_price: Optional[float] = None
    bonus_amount: Optional[float] = None
    agreement_id: Optional[int] = None
    gift_qty: Optional[int] = None
    has_deal: Optional[bool] = None


class Order_itemsResponse(BaseModel):
    """Entity response schema"""
    id: int
    user_id: str
    order_id: int
    product_id: int
    quantity: int
    unit_price: float
    bonus_amount: Optional[float] = None
    agreement_id: Optional[int] = None
    gift_qty: Optional[int] = None
    has_deal: Optional[bool] = None

    class Config:
        from_attributes = True


class Order_itemsListResponse(BaseModel):
    """List response schema"""
    items: List[Order_itemsResponse]
    total: int
    skip: int
    limit: int


class Order_itemsBatchCreateRequest(BaseModel):
    """Batch create request"""
    items: List[Order_itemsData]


class Order_itemsBatchUpdateItem(BaseModel):
    """Batch update item"""
    id: int
    updates: Order_itemsUpdateData


class Order_itemsBatchUpdateRequest(BaseModel):
    """Batch update request"""
    items: List[Order_itemsBatchUpdateItem]


class Order_itemsBatchDeleteRequest(BaseModel):
    """Batch delete request"""
    ids: List[int]


# ---------- Routes ----------
@router.get("", response_model=Order_itemsListResponse)
async def query_order_itemss(
    query: str = Query(None, description="Query conditions (JSON string)"),
    sort: str = Query(None, description="Sort field (prefix with '-' for descending)"),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(20, ge=1, le=2000, description="Max number of records to return"),
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Query order_itemss with filtering, sorting, and pagination (user can only see their own records)"""
    logger.debug(f"Querying order_itemss: query={query}, sort={sort}, skip={skip}, limit={limit}, fields={fields}")
    
    service = Order_itemsService(db)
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
        logger.debug(f"Found {result['total']} order_itemss")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying order_itemss: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/all", response_model=Order_itemsListResponse)
async def query_order_itemss_all(
    query: str = Query(None, description="Query conditions (JSON string)"),
    sort: str = Query(None, description="Sort field (prefix with '-' for descending)"),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(20, ge=1, le=2000, description="Max number of records to return"),
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await require_view_any(db, current_user, ("orders", "dashboard", "target", "returns", "pharmacy_visits", "doctor_visits", "rep_operations"))
    user_ids, where = await visible_records(db, current_user, Order_items)
    # Query order_itemss with filtering, sorting, and pagination without user limitation
    logger.debug(f"Querying order_itemss: query={query}, sort={sort}, skip={skip}, limit={limit}, fields={fields}")

    service = Order_itemsService(db)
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
        logger.debug(f"Found {result['total']} order_itemss")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying order_itemss: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/{id}", response_model=Order_itemsResponse)
async def get_order_items(
    id: int,
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a single order_items by ID (user can only see their own records)"""
    logger.debug(f"Fetching order_items with id: {id}, fields={fields}")
    
    service = Order_itemsService(db)
    try:
        result = await service.get_by_id(id, user_id=str(current_user.id))
        if not result:
            logger.warning(f"Order_items with id {id} not found")
            raise HTTPException(status_code=404, detail="Order_items not found")
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching order_items {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("", response_model=Order_itemsResponse, status_code=201)
async def create_order_items(
    data: Order_itemsData,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new order_items (only while the caller is making the order)"""
    logger.debug(f"Creating new order_items with data: {data}")
    await _ensure_may_add_items(db, current_user, [data.order_id])

    service = Order_itemsService(db)
    try:
        result = await service.create(data.model_dump(), user_id=str(current_user.id))
        if not result:
            raise HTTPException(status_code=400, detail="Failed to create order_items")
        
        logger.info(f"Order_items created successfully with id: {result.id}")
        return result
    except ValueError as e:
        logger.error(f"Validation error creating order_items: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating order_items: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/batch", response_model=List[Order_itemsResponse], status_code=201)
async def create_order_itemss_batch(
    request: Order_itemsBatchCreateRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create multiple order_itemss in a single request"""
    logger.debug(f"Batch creating {len(request.items)} order_itemss")
    await _ensure_may_add_items(db, current_user, [i.order_id for i in request.items])

    service = Order_itemsService(db)
    results = []
    
    try:
        for item_data in request.items:
            result = await service.create(item_data.model_dump(), user_id=str(current_user.id))
            if result:
                results.append(result)
        
        logger.info(f"Batch created {len(results)} order_itemss successfully")
        return results
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch create: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch create failed")


@router.put("/batch", response_model=List[Order_itemsResponse])
async def update_order_itemss_batch(
    request: Order_itemsBatchUpdateRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update multiple order_itemss in a single request (requires ownership)"""
    logger.debug(f"Batch updating {len(request.items)} order_itemss")
    raise HTTPException(status_code=409, detail=EDIT_VIA_ORDER)

    service = Order_itemsService(db)
    results = []
    
    try:
        for item in request.items:
            # Only include non-None values for partial updates
            update_dict = {k: v for k, v in item.updates.model_dump().items() if v is not None}
            result = await service.update(item.id, update_dict, user_id=str(current_user.id))
            if result:
                results.append(result)
        
        logger.info(f"Batch updated {len(results)} order_itemss successfully")
        return results
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch update: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch update failed")


@router.put("/{id}", response_model=Order_itemsResponse)
async def update_order_items(
    id: int,
    data: Order_itemsUpdateData,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update an existing order_items (requires ownership)"""
    logger.debug(f"Updating order_items {id} with data: {data}")
    raise HTTPException(status_code=409, detail=EDIT_VIA_ORDER)

    service = Order_itemsService(db)
    try:
        # Only include non-None values for partial updates
        update_dict = {k: v for k, v in data.model_dump().items() if v is not None}
        result = await service.update(id, update_dict, user_id=str(current_user.id))
        if not result:
            logger.warning(f"Order_items with id {id} not found for update")
            raise HTTPException(status_code=404, detail="Order_items not found")
        
        logger.info(f"Order_items {id} updated successfully")
        return result
    except HTTPException:
        raise
    except ValueError as e:
        logger.error(f"Validation error updating order_items {id}: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating order_items {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/batch")
async def delete_order_itemss_batch(
    request: Order_itemsBatchDeleteRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete multiple order_itemss by their IDs (requires ownership)"""
    logger.debug(f"Batch deleting {len(request.ids)} order_itemss")
    raise HTTPException(status_code=409, detail=EDIT_VIA_ORDER)

    service = Order_itemsService(db)
    deleted_count = 0
    
    try:
        for item_id in request.ids:
            success = await service.delete(item_id, user_id=str(current_user.id))
            if success:
                deleted_count += 1
        
        logger.info(f"Batch deleted {deleted_count} order_itemss successfully")
        return {"message": f"Successfully deleted {deleted_count} order_itemss", "deleted_count": deleted_count}
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch delete: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch delete failed")


@router.delete("/{id}")
async def delete_order_items(
    id: int,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a single order_items by ID (requires ownership)"""
    logger.debug(f"Deleting order_items with id: {id}")
    raise HTTPException(status_code=409, detail=EDIT_VIA_ORDER)

    service = Order_itemsService(db)
    try:
        success = await service.delete(id, user_id=str(current_user.id))
        if not success:
            logger.warning(f"Order_items with id {id} not found for deletion")
            raise HTTPException(status_code=404, detail="Order_items not found")
        
        logger.info(f"Order_items {id} deleted successfully")
        return {"message": "Order_items deleted successfully", "id": id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting order_items {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")