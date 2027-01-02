import json
import logging
from typing import List, Optional

from datetime import datetime, date, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text, select

from core.database import get_db
from services.returns import ReturnsService
from dependencies.auth import get_current_user
from schemas.auth import UserResponse
from models.returns import Returns
from services.access import require_view_any, visible_records, visible_user_ids
from models.representatives import Representatives
from models.debts import Debts
from models.debt_return_applications import Debt_return_applications
from services.permission_check import require_permission
from services.return_undo import ReturnInUse

# Set up logging
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/entities/returns", tags=["returns"])


async def _delete_owner_filter(db: AsyncSession, current_user: UserResponse) -> Optional[str]:
    """Resolve the user_id to pass to ReturnsService.delete(): None lets a
    privileged caller delete any return, a string restricts to their own.

    Reps may only delete their own returns. Everyone else (admin, accounting,
    manager, delivery, or any account with no representative row at all,
    e.g. an app_user-only account) can delete any return — mirrors the
    same split used for orders in routers/orders.py."""
    rep_result = await db.execute(
        select(Representatives).where(Representatives.user_id == current_user.id)
    )
    rep = rep_result.scalar_one_or_none()
    if rep and rep.role == "rep":
        return str(current_user.id)
    return None


# ---------- Pydantic Schemas ----------
class ReturnsData(BaseModel):
    """Entity data schema (for create/update)"""
    order_id: Optional[int] = None
    pharmacy_id: Optional[int] = None
    doctor_id: Optional[int] = None
    representative_id: Optional[int] = None
    product_id: Optional[int] = None
    quantity: Optional[int] = None
    reason: str
    status: Optional[str] = None
    whatsapp_sent: Optional[bool] = None
    invoice_number: Optional[str] = None
    created_at: Optional[datetime] = None


class ReturnsUpdateData(BaseModel):
    """Update entity data (partial updates allowed)"""
    order_id: Optional[int] = None
    pharmacy_id: Optional[int] = None
    doctor_id: Optional[int] = None
    representative_id: Optional[int] = None
    product_id: Optional[int] = None
    quantity: Optional[int] = None
    reason: Optional[str] = None
    status: Optional[str] = None
    whatsapp_sent: Optional[bool] = None
    invoice_number: Optional[str] = None
    created_at: Optional[datetime] = None


class ReturnsResponse(BaseModel):
    """Entity response schema"""
    id: int
    user_id: str
    order_id: Optional[int] = None
    pharmacy_id: Optional[int] = None
    doctor_id: Optional[int] = None
    representative_id: Optional[int] = None
    product_id: Optional[int] = None
    quantity: Optional[int] = None
    reason: str
    status: Optional[str] = None
    whatsapp_sent: Optional[bool] = None
    invoice_number: Optional[str] = None
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ReturnsListResponse(BaseModel):
    """List response schema"""
    items: List[ReturnsResponse]
    total: int
    skip: int
    limit: int


class ReturnsBatchCreateRequest(BaseModel):
    """Batch create request"""
    items: List[ReturnsData]


class ReturnsBatchUpdateItem(BaseModel):
    """Batch update item"""
    id: int
    updates: ReturnsUpdateData


class ReturnsBatchUpdateRequest(BaseModel):
    """Batch update request"""
    items: List[ReturnsBatchUpdateItem]


class ReturnsBatchDeleteRequest(BaseModel):
    """Batch delete request"""
    ids: List[int]


# ---------- Routes ----------
@router.get("", response_model=ReturnsListResponse)
async def query_returnss(
    query: str = Query(None, description="Query conditions (JSON string)"),
    sort: str = Query(None, description="Sort field (prefix with '-' for descending)"),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(20, ge=1, le=2000, description="Max number of records to return"),
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Query returnss with filtering, sorting, and pagination (user can only see their own records)"""
    logger.debug(f"Querying returnss: query={query}, sort={sort}, skip={skip}, limit={limit}, fields={fields}")
    
    service = ReturnsService(db)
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
        logger.debug(f"Found {result['total']} returnss")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying returnss: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/all", response_model=ReturnsListResponse)
async def query_returnss_all(
    query: str = Query(None, description="Query conditions (JSON string)"),
    sort: str = Query(None, description="Sort field (prefix with '-' for descending)"),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(20, ge=1, le=2000, description="Max number of records to return"),
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await require_view_any(db, current_user, ("returns", "orders", "dashboard", "target", "rep_operations"))
    user_ids, where = await visible_records(db, current_user, Returns)
    # Query returnss with filtering, sorting, and pagination without user limitation
    logger.debug(f"Querying returnss: query={query}, sort={sort}, skip={skip}, limit={limit}, fields={fields}")

    service = ReturnsService(db)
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
        logger.debug(f"Found {result['total']} returnss")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying returnss: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/ledger")
async def returns_ledger(
    ids: str = Query(..., description="Comma-separated return ids"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Where each return's value went: the invoices it was deducted from, and what is left on the
    customer's account (services/return_ledger.py). Declared before /{id} so the path is not an id."""
    from services.return_ledger import return_ledger

    await require_view_any(db, current_user, ("returns",))
    try:
        wanted = [int(i) for i in ids.split(",") if i.strip()][:500]
    except ValueError:
        raise HTTPException(status_code=422, detail="ids must be numbers")
    return {str(k): v for k, v in (await return_ledger(db, wanted)).items()}


@router.get("/entered-by")
async def returns_entered_by(
    ids: str = Query(..., description="Comma-separated return ids"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Who entered each return (its rep, or the account's name): {return id: {user_id, name}}, for the
    rep filter of the returns page. Declared before /{id} so the path is not an id."""
    from models.app_users import App_users

    await require_view_any(db, current_user, ("returns",))
    try:
        wanted = [int(i) for i in ids.split(",") if i.strip()][:500]
    except ValueError:
        raise HTTPException(status_code=422, detail="ids must be numbers")
    rows = (await db.execute(select(Returns.id, Returns.user_id).where(Returns.id.in_(wanted or [-1])))).all()
    uids = {u for _, u in rows if u}
    reps = dict((await db.execute(select(Representatives.user_id, Representatives.name).where(Representatives.user_id.in_(uids or {""})))).all())
    users = dict((await db.execute(select(App_users.user_id, App_users.name).where(App_users.user_id.in_(uids or {""})))).all())
    return {str(i): {"user_id": u, "name": (reps.get(u) or users.get(u) or "").strip() or None} for i, u in rows}


@router.get("/{id}", response_model=ReturnsResponse)
async def get_returns(
    id: int,
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a single returns by ID (user can only see their own records)"""
    logger.debug(f"Fetching returns with id: {id}, fields={fields}")
    
    service = ReturnsService(db)
    try:
        result = await service.get_by_id(id, user_id=str(current_user.id))
        if not result:
            logger.warning(f"Returns with id {id} not found")
            raise HTTPException(status_code=404, detail="Returns not found")
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching returns {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("", response_model=ReturnsResponse, status_code=201)
async def create_returns(
    data: ReturnsData,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new returns"""
    logger.debug(f"Creating new returns with data: {data}")
    
    if not (data.invoice_number or "").strip():
        raise HTTPException(status_code=400, detail="رقم الفاتورة مطلوب للمرتجع")
    service = ReturnsService(db)
    try:
        payload = data.model_dump()
        payload["invoice_number"] = data.invoice_number.strip()
        result = await service.create(payload, user_id=str(current_user.id))
        if not result:
            raise HTTPException(status_code=400, detail="Failed to create returns")
        
        logger.info(f"Returns created successfully with id: {result.id}")
        return result
    except ValueError as e:
        logger.error(f"Validation error creating returns: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating returns: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/batch", response_model=List[ReturnsResponse], status_code=201)
async def create_returnss_batch(
    request: ReturnsBatchCreateRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create multiple returnss in a single request"""
    logger.debug(f"Batch creating {len(request.items)} returnss")
    
    service = ReturnsService(db)
    results = []
    
    try:
        for item_data in request.items:
            result = await service.create(item_data.model_dump(), user_id=str(current_user.id))
            if result:
                results.append(result)
        
        logger.info(f"Batch created {len(results)} returnss successfully")
        return results
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch create: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch create failed")


@router.put("/batch", response_model=List[ReturnsResponse])
async def update_returnss_batch(
    request: ReturnsBatchUpdateRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update multiple returnss in a single request (requires ownership)"""
    logger.debug(f"Batch updating {len(request.items)} returnss")
    
    service = ReturnsService(db)
    results = []
    
    try:
        for item in request.items:
            # Only include non-None values for partial updates
            update_dict = {k: v for k, v in item.updates.model_dump().items() if v is not None}
            result = await service.update(item.id, update_dict, user_id=str(current_user.id))
            if result:
                results.append(result)
        
        logger.info(f"Batch updated {len(results)} returnss successfully")
        return results
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch update: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch update failed")


@router.put("/{id}", response_model=ReturnsResponse)
async def update_returns(
    id: int,
    data: ReturnsUpdateData,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update an existing returns (requires ownership)"""
    logger.debug(f"Updating returns {id} with data: {data}")

    service = ReturnsService(db)
    try:
        # Only include non-None values for partial updates
        update_dict = {k: v for k, v in data.model_dump().items() if v is not None}
        result = await service.update(id, update_dict, user_id=str(current_user.id))
        if not result:
            logger.warning(f"Returns with id {id} not found for update")
            raise HTTPException(status_code=404, detail="Returns not found")
        
        logger.info(f"Returns {id} updated successfully")
        return result
    except HTTPException:
        raise
    except ValueError as e:
        logger.error(f"Validation error updating returns {id}: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating returns {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/batch")
async def delete_returnss_batch(
    request: ReturnsBatchDeleteRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete multiple returnss by their IDs. Requires can_delete permission
    on the returns page; reps are further restricted to their own returns
    (see _delete_owner_filter)."""
    await require_permission(db, current_user, "returns", "delete")
    logger.debug(f"Batch deleting {len(request.ids)} returnss")

    service = ReturnsService(db)
    deleted_count = 0
    owner_filter = await _delete_owner_filter(db, current_user)

    try:
        for item_id in request.ids:
            try:
                success = await service.delete(item_id, user_id=owner_filter)
            except ReturnInUse as e:
                raise HTTPException(status_code=409, detail=f"#{item_id}: {e}")
            if success:
                deleted_count += 1
        
        logger.info(f"Batch deleted {deleted_count} returnss successfully")
        return {"message": f"Successfully deleted {deleted_count} returnss", "deleted_count": deleted_count}
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch delete: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch delete failed")


@router.delete("/{id}")
async def delete_returns(
    id: int,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a single returns by ID. Requires can_delete permission on the
    returns page; reps are further restricted to their own returns (see
    _delete_owner_filter)."""
    await require_permission(db, current_user, "returns", "delete")
    logger.debug(f"Deleting returns with id: {id}")

    service = ReturnsService(db)
    try:
        owner_filter = await _delete_owner_filter(db, current_user)
        try:
            success = await service.delete(id, user_id=owner_filter)
        except ReturnInUse as e:
            raise HTTPException(status_code=409, detail=str(e))
        if not success:
            logger.warning(f"Returns with id {id} not found for deletion")
            raise HTTPException(status_code=404, detail="Returns not found")
        
        logger.info(f"Returns {id} deleted successfully")
        return {"message": "Returns deleted successfully", "id": id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting returns {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------- Approve / reject (the printing user: approved = entered in Phenix) ----------
class ReturnStatusIn(BaseModel):
    status: str  # approved | rejected


@router.post("/{id}/status")
async def set_return_status(
    id: int,
    data: ReturnStatusIn,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Approve or reject any return (not only one's own): needs «تعديل» on the returns page. The time is
    kept (return_approvals): the Phenix sync keeps the app's deduction of a return not approved yet."""
    from models.return_approvals import ReturnApprovals

    if data.status not in ("approved", "rejected"):
        raise HTTPException(status_code=422, detail="الحالة لازم تكون اعتماد أو رفض")
    await require_permission(db, current_user, "returns", "edit")
    ret = (await db.execute(select(Returns).where(Returns.id == id))).scalars().first()
    if ret is None:
        raise HTTPException(status_code=404, detail="المرتجع غير موجود")
    conn = await db.connection()
    await conn.run_sync(lambda c: ReturnApprovals.__table__.create(c, checkfirst=True))
    was = ret.status or "pending"
    if was == "rejected" and data.status != "rejected":
        raise HTTPException(status_code=409, detail="المرتجع مرفوض ورجع مبلغه للقائمة؛ إذا لازم سجّله من جديد")
    if data.status == "rejected" and was != "rejected":
        from services.return_undo import ReturnInUse, check_not_used, give_back_deductions

        try:
            await check_not_used(db, id, "ارفضه")
        except ReturnInUse as e:
            raise HTTPException(status_code=409, detail=str(e))
        await give_back_deductions(db, id)
    ret.status = data.status
    row = (await db.execute(select(ReturnApprovals).where(ReturnApprovals.return_id == id))).scalars().first()
    now = datetime.now(timezone.utc)
    if row is None:
        db.add(ReturnApprovals(return_id=id, status=data.status, decided_at=now, decided_by=str(current_user.id)))
    else:
        row.status, row.decided_at, row.decided_by = data.status, now, str(current_user.id)
    await db.commit()
    return {"id": id, "status": data.status}



# ---------- The admin corrects a return, even approved (services/return_edit.py) ----------
class ReturnEditItem(BaseModel):
    id: Optional[int] = None
    product_id: int
    quantity: int = 0
    bonus_quantity: Optional[int] = None
    unit_price: Optional[float] = None


class ReturnEditApplication(BaseModel):
    debt_id: int
    amount: float


class ReturnEditIn(BaseModel):
    reason: str
    items: List[ReturnEditItem]
    applications: List[ReturnEditApplication] = []
    invoice_number: Optional[str] = None


async def _require_admin(db: AsyncSession, current_user: UserResponse) -> None:
    from services.permission_check import resolve_user_role

    if (await resolve_user_role(db, current_user)) != "admin":
        raise HTTPException(status_code=403, detail="تعديل المرتجع للمسؤول فقط")


@router.get("/{id}/edit-options")
async def return_edit_options(
    id: int,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The items and the customer\x27s invoices (what this return takes from each, and the most it can take)."""
    from services.return_edit import ReturnEditError, edit_options

    await _require_admin(db, current_user)
    try:
        return await edit_options(db, id)
    except ReturnEditError as e:
        raise HTTPException(status_code=e.status, detail=e.message)


@router.post("/{id}/edit")
async def edit_return(
    id: int,
    data: ReturnEditIn,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Admin only: change the items, the invoice number and the deductions of a return (the status is kept)."""
    from core.data_guard import current_actor
    from services.return_edit import ReturnEditError, edit_return as do_edit

    await _require_admin(db, current_user)
    uid, name = current_actor()
    try:
        ledger = await do_edit(db, id, data.model_dump(), uid if uid != "system" else str(current_user.id), name)
        await db.commit()
    except ReturnEditError as e:
        await db.rollback()
        raise HTTPException(status_code=e.status, detail=e.message)
    except Exception as e:
        await db.rollback()
        logger.error(f"Error editing return {id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    return {"id": id, "ledger": ledger}


# ---------- Apply return to customer debts ----------
class ApplyToDebtItem(BaseModel):
    debt_id: int
    amount_applied: float


class ApplyToDebtsRequest(BaseModel):
    applications: List[ApplyToDebtItem]


class ApplyToDebtsResponse(BaseModel):
    applied_count: int
    total_applied: float


@router.post("/{id}/apply-to-debts", response_model=ApplyToDebtsResponse)
async def apply_return_to_debts(
    id: int,
    request: ApplyToDebtsRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply a return's value against one or more of the same customer's
    outstanding debt invoices, reducing each debt's remaining_amount —
    mirrors how a cash payment applies against debts (routers/debts.py
    process_payment's debt_objects loop), except the credit comes from
    returned goods rather than cash, so there's no net_received/payment
    record involved. Requires can_add on the returns page — applying a
    return to debt is part of creating the return, not a separate
    debts-management action."""
    await require_permission(db, current_user, "returns", "add")

    if not request.applications:
        raise HTTPException(status_code=400, detail="يرجى تحديد قائمة دين واحدة على الأقل")

    ret_result = await db.execute(text("SELECT id, pharmacy_id FROM returns WHERE id = :id"), {"id": id})
    ret = ret_result.fetchone()
    if not ret:
        raise HTTPException(status_code=404, detail="المرتجع غير موجود")

    customer_name = None
    if ret.pharmacy_id:
        pharm_result = await db.execute(
            text("SELECT name FROM pharmacies WHERE id = :id"), {"id": ret.pharmacy_id}
        )
        pharm_row = pharm_result.fetchone()
        if pharm_row:
            customer_name = (pharm_row.name or "").strip().lower()

    # never more than the return is worth: its value (items) less what it already took off invoices or
    # gave to payments — a return with no items is worth nothing here
    from services.return_ledger import return_ledger

    led = (await return_ledger(db, [id])).get(id) or {}
    left = float(led.get("on_account") or 0.0)

    applied_count = 0
    total_applied = 0.0
    try:
        for app in request.applications:
            if app.amount_applied <= 0 or left <= 0.005:
                continue
            debt_result = await db.execute(select(Debts).where(Debts.id == app.debt_id))
            debt = debt_result.scalar_one_or_none()
            if not debt:
                raise HTTPException(status_code=404, detail=f"الدين رقم {app.debt_id} غير موجود")
            if customer_name and (debt.customer_name or "").strip().lower() != customer_name:
                raise HTTPException(
                    status_code=400,
                    detail=f"القائمة {debt.invoice_number} لا تخص نفس زبون المرتجع",
                )

            applied = round(min(app.amount_applied, debt.remaining_amount, left), 2)
            if applied <= 0:
                continue
            left -= applied
            new_remaining = round(debt.remaining_amount - applied, 2)
            debt.remaining_amount = max(new_remaining, 0)
            if debt.remaining_amount <= 0.01:
                debt.status = "paid"
            elif debt.remaining_amount < debt.amount - 0.01:
                debt.status = "partial"

            db.add(Debt_return_applications(
                user_id=str(current_user.id),
                return_id=id,
                debt_id=app.debt_id,
                amount_applied=applied,
            ))
            applied_count += 1
            total_applied += applied

        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error applying return {id} to debts: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")

    logger.info(f"Return {id} applied to {applied_count} debt(s), total {total_applied}")
    return ApplyToDebtsResponse(applied_count=applied_count, total_applied=total_applied)


# ---------- Agreement WhatsApp Message Endpoint ----------
class AgreementMessageResponse(BaseModel):
    """Response for agreement-based WhatsApp message"""
    has_agreement: bool = False
    doctor_id: int | None = None
    doctor_name: str | None = None
    doctor_phone: str | None = None
    pharmacy_name: str | None = None
    product_names: List[str] = []
    message_content: str | None = None
    whatsapp_url: str | None = None
    message_id: int | None = None


@router.post("/{id}/agreement-message", response_model=AgreementMessageResponse)
async def process_agreement_message(
    id: int,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Check if a return has items linked to agreements.
    If so, fetch the doctor's phone from the database, build a WhatsApp message,
    save it to the messages table, and return the WhatsApp URL.
    """
    try:
        # 1. Get the return record
        ret_result = await db.execute(
            text("SELECT * FROM returns WHERE id = :id"),
            {"id": id},
        )
        ret = ret_result.fetchone()
        if not ret:
            raise HTTPException(status_code=404, detail="المرتجع غير موجود")

        # 2. Get return items that have an agreement_id
        items_result = await db.execute(
            text("""
                SELECT ri.*, a.doctor_id as agr_doctor_id, a.pharmacy_id as agr_pharmacy_id
                FROM return_items ri
                LEFT JOIN agreements a ON ri.agreement_id = a.id
                WHERE ri.return_id = :return_id AND ri.agreement_id IS NOT NULL
            """),
            {"return_id": id},
        )
        agreement_items = items_result.fetchall()

        if not agreement_items:
            return AgreementMessageResponse(has_agreement=False)

        # 3. Get the doctor_id from the first agreement item
        doctor_id = agreement_items[0].agr_doctor_id
        if not doctor_id:
            # Fallback: use doctor_id from the return record itself
            doctor_id = ret.doctor_id

        if not doctor_id:
            return AgreementMessageResponse(
                has_agreement=True,
                doctor_id=None,
                message_content="لا يوجد طبيب مرتبط بالاتفاقية",
            )

        # 4. Fetch doctor info from the database
        doc_result = await db.execute(
            text("SELECT id, name, phone FROM doctors WHERE id = :id"),
            {"id": doctor_id},
        )
        doctor = doc_result.fetchone()

        if not doctor:
            return AgreementMessageResponse(
                has_agreement=True,
                doctor_id=doctor_id,
                message_content="الطبيب غير موجود في قاعدة البيانات",
            )

        # 5. Get pharmacy name
        pharmacy_name = "-"
        pharmacy_id = ret.pharmacy_id
        if pharmacy_id:
            pharma_result = await db.execute(
                text("SELECT name FROM pharmacies WHERE id = :id"),
                {"id": pharmacy_id},
            )
            pharma_row = pharma_result.fetchone()
            if pharma_row:
                pharmacy_name = pharma_row.name

        # 6. Get product names for agreement items
        product_ids = [item.product_id for item in agreement_items]
        product_names = []
        product_details = []
        if product_ids:
            # Use ANY(:ids) with array cast to avoid dynamic SQL interpolation
            prod_result = await db.execute(
                text("SELECT id, name FROM products WHERE id = ANY(:ids)"),
                {"ids": product_ids},
            )
            prod_map = {row.id: row.name for row in prod_result.fetchall()}
            for item in agreement_items:
                pname = prod_map.get(item.product_id, "-")
                product_names.append(pname)
                product_details.append(f"- {pname} (الكمية: {item.quantity})")

        # 7. Get representative name (current user)
        rep_name = ""
        try:
            user_result = await db.execute(
                text("SELECT name FROM app_users WHERE user_id = :uid"),
                {"uid": current_user.id},
            )
            user_row = user_result.fetchone()
            if user_row:
                rep_name = user_row.name
        except Exception:
            pass

        # 8. Build the WhatsApp message
        items_list = "\n".join(product_details)
        message_content = (
            f"السلام عليكم دكتور {doctor.name},\n"
            f"تم استرجاع المواد التالية ضمن الاتفاقية:\n"
            f"{items_list}\n"
            f"من قبل الصيدلية: {pharmacy_name}\n"
        )
        if rep_name:
            message_content += f"المندوب: {rep_name}\n"
        if ret.invoice_number:
            message_content += f"رقم الفاتورة: {ret.invoice_number}\n"
        message_content += f"السبب: {ret.reason}\n"
        message_content += "نرجو التواصل معنا لمتابعة الإجراءات."

        # 9. Build WhatsApp URL
        whatsapp_url = None
        if doctor.phone:
            encoded_msg = message_content.replace("\n", "%0A")
            # URL-encode Arabic text properly
            import urllib.parse
            encoded_msg = urllib.parse.quote(message_content)
            whatsapp_url = f"https://wa.me/{doctor.phone}?text={encoded_msg}"

        # 10. Save message to database
        message_id = None
        try:
            msg_result = await db.execute(
                text("""
                    INSERT INTO messages (user_id, doctor_id, pharmacy_id, product_id, return_id,
                        message_type, message_content, doctor_phone, status, created_at)
                    VALUES (:user_id, :doctor_id, :pharmacy_id, :product_id, :return_id,
                        :message_type, :message_content, :doctor_phone, :status, :created_at)
                    RETURNING id
                """),
                {
                    "user_id": current_user.id,
                    "doctor_id": doctor.id,
                    "pharmacy_id": pharmacy_id,
                    "product_id": agreement_items[0].product_id,
                    "return_id": id,
                    "message_type": "whatsapp",
                    "message_content": message_content,
                    "doctor_phone": doctor.phone or "",
                    "status": "sent",
                    "created_at": datetime.now(timezone.utc),
                },
            )
            await db.commit()
            msg_row = msg_result.fetchone()
            if msg_row:
                message_id = msg_row.id
        except Exception as msg_err:
            logger.error(f"Error saving message: {msg_err}")
            await db.rollback()

        # 11. Update return record: mark whatsapp_sent = true
        try:
            await db.execute(
                text("UPDATE returns SET whatsapp_sent = true WHERE id = :id"),
                {"id": id},
            )
            await db.commit()
        except Exception:
            await db.rollback()

        return AgreementMessageResponse(
            has_agreement=True,
            doctor_id=doctor.id,
            doctor_name=doctor.name,
            doctor_phone=doctor.phone,
            pharmacy_name=pharmacy_name,
            product_names=product_names,
            message_content=message_content,
            whatsapp_url=whatsapp_url,
            message_id=message_id,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error processing agreement message for return {id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="خطأ في معالجة رسالة الاتفاقية")