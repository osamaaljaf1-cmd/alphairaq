import json
import logging
from typing import List, Optional

from datetime import date, datetime, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from services.activity_logs import Activity_logsService
from dependencies.auth import get_current_user
from schemas.auth import UserResponse
from services.access import require_view_any, visible_user_ids
from services.permission_check import require_permission
from services.customer_status import require_active

# Set up logging
logger = logging.getLogger(__name__)

from services.leave_days import require_not_on_leave

router = APIRouter(prefix="/api/v1/entities/activity_logs", tags=["activity_logs"])


def _require_location(lat: Optional[float], lng: Optional[float], accuracy: Optional[float]) -> None:
    """A visit proves the rep was at the customer: it needs a GPS fix read when it was saved."""
    from services.visit_integrity import MAX_ACCURACY_M

    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180) or (lat == 0 and lng == 0):
        raise HTTPException(status_code=422, detail="الموقع إلزامي لتسجيل الزيارة: شغّل GPS واسمح للموقع وحاول مرة ثانية")
    if accuracy is None:
        raise HTTPException(status_code=422, detail="حدّث الصفحة: نسخة التطبيق قديمة وما ترسل دقة الموقع")
    if accuracy > MAX_ACCURACY_M:
        raise HTTPException(status_code=422, detail=f"دقة الموقع ضعيفة ({round(accuracy)} متر): اطلع لمكان مفتوح وحاول مرة ثانية")


async def _check_visit(db: AsyncSession, log, accuracy: Optional[float], response: Response, propose: bool = False) -> None:
    """Distance to the customer / location proposal; the result goes back in a header for the toast."""
    from services.visit_integrity import record_visit

    try:
        check = await record_visit(db, log, accuracy, propose=propose)
        response.headers["X-Visit-Check"] = json.dumps(check)
    except Exception as e:  # the visit is saved; a failed check must not lose it
        await db.rollback()
        logger.error(f"visit check failed for log {log.id}: {e}", exc_info=True)


# ---------- Pydantic Schemas ----------
class Activity_logsData(BaseModel):
    """Entity data schema (for create/update)"""
    action: str
    page: str
    timestamp: Optional[datetime] = None
    type: Optional[str] = "general"
    doctor_id: Optional[int] = None
    doctor_name: Optional[str] = None
    pharmacy_id: Optional[int] = None
    pharmacy_name: Optional[str] = None
    rep_id: Optional[int] = None
    details: Optional[str] = None
    item_id: Optional[int] = None
    item_name: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    visit_type: Optional[str] = None
    collection_date: Optional[date] = None


class Activity_logsUpdateData(BaseModel):
    """Update entity data (partial updates allowed)"""
    action: Optional[str] = None
    page: Optional[str] = None
    timestamp: Optional[datetime] = None
    type: Optional[str] = None
    doctor_id: Optional[int] = None
    doctor_name: Optional[str] = None
    pharmacy_id: Optional[int] = None
    pharmacy_name: Optional[str] = None
    rep_id: Optional[int] = None
    details: Optional[str] = None
    item_id: Optional[int] = None
    item_name: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    visit_type: Optional[str] = None
    collection_date: Optional[date] = None


class Activity_logsResponse(BaseModel):
    """Entity response schema"""
    id: int
    user_id: str
    action: str
    page: str
    timestamp: Optional[datetime] = None
    type: Optional[str] = None
    doctor_id: Optional[int] = None
    doctor_name: Optional[str] = None
    pharmacy_id: Optional[int] = None
    pharmacy_name: Optional[str] = None
    rep_id: Optional[int] = None
    details: Optional[str] = None
    item_id: Optional[int] = None
    item_name: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    visit_type: Optional[str] = None
    collection_date: Optional[date] = None

    class Config:
        from_attributes = True


class Activity_logsListResponse(BaseModel):
    """List response schema"""
    items: List[Activity_logsResponse]
    total: int
    skip: int
    limit: int


class Activity_logsBatchCreateRequest(BaseModel):
    """Batch create request"""
    items: List[Activity_logsData]


class Activity_logsBatchUpdateItem(BaseModel):
    """Batch update item"""
    id: int
    updates: Activity_logsUpdateData


class Activity_logsBatchUpdateRequest(BaseModel):
    """Batch update request"""
    items: List[Activity_logsBatchUpdateItem]


class Activity_logsBatchDeleteRequest(BaseModel):
    """Batch delete request"""
    ids: List[int]


# ---------- Doctor Visit Schema ----------
class DoctorVisitRequest(BaseModel):
    """Schema for logging a doctor visit"""
    doctor_id: int
    doctor_name: Optional[str] = None
    pharmacy_id: Optional[int] = None
    pharmacy_name: Optional[str] = None
    item_id: Optional[int] = None
    item_name: Optional[str] = None
    visit_type: Optional[str] = None
    notes: Optional[str] = None
    rep_id: Optional[int] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    accuracy: Optional[float] = None  # GPS accuracy (metres) of the fix read at the moment of saving
    propose_location: bool = False  # the rep confirmed being at the customer: this fix may become its location


# ---------- Pharmacy Visit Schema ----------
class ShelfItem(BaseModel):
    """One product of the shelf count (جرد الرف) taken during the visit."""
    product_id: int
    quantity: float = Field(..., ge=0)


class AppointmentIn(BaseModel):
    """One collection appointment of a debt follow-up visit."""
    date: date
    invoices: List[str] = []  # the invoices it is for; none = the customer's debt as a whole
    amount: Optional[float] = None  # the amount promised (payment promise / partial collection)


MAX_APPOINTMENTS = 4


class PharmacyVisitRequest(BaseModel):
    """Schema for logging a pharmacy visit"""
    pharmacy_id: int
    pharmacy_name: Optional[str] = None
    visit_type: Optional[str] = None
    notes: Optional[str] = None
    rep_id: Optional[int] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    accuracy: Optional[float] = None  # GPS accuracy (metres) of the fix read at the moment of saving
    propose_location: bool = False  # the rep confirmed being at the customer: this fix may become its location
    collection_date: Optional[date] = None
    # a debt follow-up can take several appointments (different dates, each for some invoices);
    # collection_date is then the nearest of them
    appointments: Optional[List[AppointmentIn]] = None
    shelf: Optional[List[ShelfItem]] = None  # the shelf count, when the rep took one
    # «موعد الطلبية»: the pharmacy told the rep to come back on this day for its order (smart reports)
    order_date: Optional[date] = None
    # visit outcome (services/visit_outcomes.py) - every new visit from the form sends it
    outcome: Optional[str] = None
    no_order_reason: Optional[str] = None
    no_order_note: Optional[str] = None
    competitor_product: Optional[str] = None
    competitor_price: Optional[float] = None
    collection_kind: Optional[str] = None  # full | partial
    unplanned_reason: Optional[str] = None
    unplanned_note: Optional[str] = None
    started_at: Optional[datetime] = None  # the phone's clock when the pharmacy was chosen
    client_now: Optional[datetime] = None  # the phone's clock at the save (duration = client_now - started_at)
    start_lat: Optional[float] = None
    start_lng: Optional[float] = None


def _no_visit_writes(log_type: Optional[str]) -> None:
    from services.visit_integrity import VISIT_TYPES

    if log_type in VISIT_TYPES:
        raise HTTPException(status_code=403, detail="الزيارة تنسجل من فورمة الزيارة بس")


async def _safe_updates(db: AsyncSession, log_id: int, updates: dict) -> dict:
    """Nobody moves a log's time or GPS point afterwards, nor turns a log into a visit or back."""
    from models.activity_logs import Activity_logs
    from services.visit_integrity import VISIT_TYPES

    updates = {k: v for k, v in updates.items() if k not in ("timestamp", "latitude", "longitude", "user_id")}
    row = await db.get(Activity_logs, log_id)
    if "type" in updates and ((row is not None and row.type in VISIT_TYPES) or updates["type"] in VISIT_TYPES):
        if row is None or updates["type"] != row.type:
            raise HTTPException(status_code=403, detail="ما ينفع تغيير نوع الزيارة")
    return updates


# ---------- Routes ----------
@router.post("/doctor-visit", response_model=Activity_logsResponse, status_code=201)
async def log_doctor_visit(
    data: DoctorVisitRequest,
    response: Response,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Log a doctor visit as an activity log entry (requires can_add on the
    doctor_visits page — this endpoint previously had no permission check)"""
    await require_permission(db, current_user, "doctor_visits", "add")
    await require_not_on_leave(db, str(current_user.id))
    logger.debug(f"Logging doctor visit: doctor_id={data.doctor_id}, user={current_user.id}")
    await require_active(db, doctor_id=data.doctor_id, what="زيارة جديدة")
    _require_location(data.lat, data.lng, data.accuracy)

    service = Activity_logsService(db)
    try:
        visit_data = {
            "action": "doctor_visit",
            "page": "doctor_visits",
            "type": "doctor_visit",
            "doctor_id": data.doctor_id,
            "doctor_name": data.doctor_name or "",
            "pharmacy_id": data.pharmacy_id,
            "pharmacy_name": data.pharmacy_name or "",
            "item_id": data.item_id,
            "item_name": data.item_name or "",
            "visit_type": data.visit_type or "",
            "details": data.notes or "",
            "rep_id": data.rep_id,
            "latitude": data.lat,
            "longitude": data.lng,
            "timestamp": datetime.utcnow(),
        }
        result = await service.create(visit_data, user_id=str(current_user.id))
        if not result:
            raise HTTPException(status_code=400, detail="Failed to log doctor visit")

        await _check_visit(db, result, data.accuracy, response, data.propose_location)
        logger.info(f"Doctor visit logged successfully with id: {result.id}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error logging doctor visit: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/pharmacy-visit", response_model=Activity_logsResponse, status_code=201)
async def log_pharmacy_visit(
    data: PharmacyVisitRequest,
    response: Response,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Log a pharmacy visit as an activity log entry (requires can_add on
    the pharmacy_visits page — this endpoint previously had no permission
    check)"""
    await require_permission(db, current_user, "pharmacy_visits", "add")
    await require_not_on_leave(db, str(current_user.id))
    logger.debug(f"Logging pharmacy visit: pharmacy_id={data.pharmacy_id}, user={current_user.id}")
    # a closed pharmacy that still owes money is still followed up for its debt
    if (data.visit_type or "") != "debt_follow_up":
        await require_active(db, pharmacy_id=data.pharmacy_id, what="زيارة جديدة")
    _require_location(data.lat, data.lng, data.accuracy)
    if data.shelf:
        from sqlalchemy import select as _select
        from models.products import Products

        ids = {i.product_id for i in data.shelf}
        known = set((await db.execute(_select(Products.id).where(Products.id.in_(ids)))).scalars().all())
        if ids - known:
            raise HTTPException(status_code=422, detail="مادة غير معروفة في جرد الرف")
    outcome_fields = None
    if data.outcome is not None:
        from services import visit_outcomes as vo

        planned = await vo.planned_today(db, data.rep_id or await vo.rep_of_user(db, current_user.id), data.pharmacy_id)
        try:
            outcome_fields = vo.clean(data, planned)
        except vo.OutcomeError as e:
            raise HTTPException(status_code=422, detail=str(e))
        data.visit_type = vo.VISIT_TYPE[outcome_fields["outcome"]]
        promise = vo.needs_promise(outcome_fields["outcome"], outcome_fields["collection_kind"])
        dated = [a for a in (data.appointments or []) if a.date]
        if promise:
            if not dated:
                raise HTTPException(status_code=422, detail="حدد موعد الدفع")
            # the promised amount is optional; one that is written must be 1,000 or more (106 = a typo for 106,000)
            if any(a.amount not in (None, 0) and a.amount < vo.MIN_PROMISE_AMOUNT for a in dated):
                raise HTTPException(status_code=422, detail=vo.PROMISE_AMOUNT_ERROR)
            if any(a.date < vo.today_baghdad() for a in dated):
                raise HTTPException(status_code=422, detail="موعد الدفع لازم يكون اليوم أو بعده")
        elif outcome_fields["outcome"] not in vo.WITH_COLLECTION:
            data.appointments = None  # appointments belong to a collection / a promise only
        await vo.ensure_tables(db)

    appointments = []
    takes_appointments = data.visit_type == "debt_follow_up" or (outcome_fields is not None and outcome_fields["outcome"] in vo.WITH_COLLECTION)
    if data.appointments and takes_appointments:
        seen_dates, seen_invoices = set(), set()
        for a in data.appointments:
            invoices = sorted({i.strip() for i in a.invoices if i and i.strip()})
            if a.date in seen_dates:
                raise HTTPException(status_code=422, detail="كل موعد لازم يكون بتاريخ مختلف")
            if seen_invoices & set(invoices):
                raise HTTPException(status_code=422, detail="القائمة الوحدة تنحط بموعد واحد بس")
            seen_dates.add(a.date)
            seen_invoices |= set(invoices)
            appointments.append((a.date, invoices, a.amount if a.amount and a.amount > 0 else None))
        if len(appointments) > MAX_APPOINTMENTS:
            raise HTTPException(status_code=422, detail=f"أكثر شي {MAX_APPOINTMENTS} مواعيد بالزيارة")
        appointments.sort()
        data.collection_date = appointments[0][0]
        from routers.collections import ensure_appointments_table

        await ensure_appointments_table(db)

    order_date = data.order_date if data.visit_type != "new_order" else None
    if order_date is not None:
        from services.report_engine import ensure_tables as ensure_report_tables, today_baghdad

        if order_date < today_baghdad():
            raise HTTPException(status_code=422, detail="موعد الطلبية لازم يكون اليوم أو بعده")
        await ensure_report_tables(db)

    service = Activity_logsService(db)
    try:
        visit_data = {
            "action": "pharmacy_visit",
            "page": "pharmacy_visits",
            "type": "pharmacy_visit",
            "pharmacy_id": data.pharmacy_id,
            "pharmacy_name": data.pharmacy_name or "",
            "visit_type": data.visit_type or "",
            "details": data.notes or "",
            "rep_id": data.rep_id,
            "latitude": data.lat,
            "longitude": data.lng,
            "collection_date": data.collection_date,
            "timestamp": datetime.utcnow(),
        }
        result = await service.create(visit_data, user_id=str(current_user.id))
        if not result:
            raise HTTPException(status_code=400, detail="Failed to log pharmacy visit")
        if order_date is not None:
            from models.smart_alerts import OrderAppointments
            from models.representatives import Representatives as _Reps

            from sqlalchemy import select as _sel

            rep_row = (await db.execute(_sel(_Reps.id).where(_Reps.user_id == str(current_user.id)))).scalar()
            db.add(OrderAppointments(log_id=result.id, pharmacy_id=data.pharmacy_id, rep_id=data.rep_id or rep_row,
                                     user_id=str(current_user.id), order_date=order_date.isoformat(),
                                     created_at=datetime.now(timezone.utc)))
            await db.commit()
        if appointments:
            import json as _json
            from models.collection_appointments import CollectionAppointments

            made = []
            for d, invoices, amount in appointments:
                row = CollectionAppointments(
                    log_id=result.id, collection_date=d,
                    invoices=_json.dumps(invoices, ensure_ascii=False) if invoices else None,
                )
                db.add(row)
                made.append((row, amount))
            await db.flush()
            appointment_amounts = {row.id: amount for row, amount in made if amount}
            await db.commit()
        else:
            appointment_amounts = {}
        if data.shelf:
            from models.shelf import Shelf_counts

            last = {}
            for item in data.shelf:  # the same product twice: the last figure wins
                last[item.product_id] = item.quantity
            for product_id, quantity in last.items():
                db.add(Shelf_counts(
                    pharmacy_id=data.pharmacy_id, product_id=product_id, quantity=quantity,
                    counted_at=visit_data["timestamp"], activity_log_id=result.id,
                    user_id=str(current_user.id), rep_id=data.rep_id,
                ))
            await db.commit()

        await _check_visit(db, result, data.accuracy, response, data.propose_location)
        if outcome_fields is not None:
            from services import visit_outcomes as vo

            try:  # the visit is saved; a failed outcome row is logged, never loses the visit
                await vo.save(db, result, outcome_fields, started_at=data.started_at, start_lat=data.start_lat,
                              start_lng=data.start_lng, duration_s=vo.duration(data.started_at, data.client_now),
                              appointment_amounts=appointment_amounts)
            except Exception as e:
                await db.rollback()
                logger.error(f"visit outcome failed for log {result.id}: {e}", exc_info=True)
        logger.info(f"Pharmacy visit logged successfully with id: {result.id}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error logging pharmacy visit: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("", response_model=Activity_logsListResponse)
async def query_activity_logss(
    query: str = Query(None, description="Query conditions (JSON string)"),
    sort: str = Query(None, description="Sort field (prefix with '-' for descending)"),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(20, ge=1, le=2000, description="Max number of records to return"),
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Query activity_logss with filtering, sorting, and pagination (user can only see their own records)"""
    logger.debug(f"Querying activity_logss: query={query}, sort={sort}, skip={skip}, limit={limit}, fields={fields}")
    
    service = Activity_logsService(db)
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
        logger.debug(f"Found {result['total']} activity_logss")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying activity_logss: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/all", response_model=Activity_logsListResponse)
async def query_activity_logss_all(
    query: str = Query(None, description="Query conditions (JSON string)"),
    sort: str = Query(None, description="Sort field (prefix with '-' for descending)"),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(20, ge=1, le=2000, description="Max number of records to return"),
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await require_view_any(db, current_user, ("dashboard", "pharmacy_visits", "doctor_visits", "rep_activity_map", "rep_operations", "orders", "returns", "debts", "target"))
    user_ids = await visible_user_ids(db, current_user)
    # Query activity_logss with filtering, sorting, and pagination without user limitation
    # (any signed-in user; this used to be open to unauthenticated requests)
    logger.debug(f"Querying activity_logss: query={query}, sort={sort}, skip={skip}, limit={limit}, fields={fields}")

    service = Activity_logsService(db)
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
            skip=skip,
            limit=limit,
            query_dict=query_dict,
            sort=sort
        )
        logger.debug(f"Found {result['total']} activity_logss")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error querying activity_logss: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/{id}", response_model=Activity_logsResponse)
async def get_activity_logs(
    id: int,
    fields: str = Query(None, description="Comma-separated list of fields to return"),
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a single activity_logs by ID (user can only see their own records)"""
    logger.debug(f"Fetching activity_logs with id: {id}, fields={fields}")
    
    service = Activity_logsService(db)
    try:
        result = await service.get_by_id(id, user_id=str(current_user.id))
        if not result:
            logger.warning(f"Activity_logs with id {id} not found")
            raise HTTPException(status_code=404, detail="Activity_logs not found")
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching activity_logs {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("", response_model=Activity_logsResponse, status_code=201)
async def create_activity_logs(
    data: Activity_logsData,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new activity_logs (a usage / activity entry; visits go through their own forms)"""
    logger.debug(f"Creating new activity_logs with data: {data}")
    _no_visit_writes(data.type)

    service = Activity_logsService(db)
    try:
        result = await service.create({**data.model_dump(), "timestamp": datetime.utcnow()}, user_id=str(current_user.id))
        if not result:
            raise HTTPException(status_code=400, detail="Failed to create activity_logs")
        
        logger.info(f"Activity_logs created successfully with id: {result.id}")
        return result
    except ValueError as e:
        logger.error(f"Validation error creating activity_logs: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating activity_logs: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/batch", response_model=List[Activity_logsResponse], status_code=201)
async def create_activity_logss_batch(
    request: Activity_logsBatchCreateRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create multiple activity_logss in a single request"""
    logger.debug(f"Batch creating {len(request.items)} activity_logss")
    
    service = Activity_logsService(db)
    results = []
    
    try:
        for item_data in request.items:
            _no_visit_writes(item_data.type)
            result = await service.create({**item_data.model_dump(), "timestamp": datetime.utcnow()}, user_id=str(current_user.id))
            if result:
                results.append(result)
        
        logger.info(f"Batch created {len(results)} activity_logss successfully")
        return results
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch create: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch create failed")


@router.put("/batch", response_model=List[Activity_logsResponse])
async def update_activity_logss_batch(
    request: Activity_logsBatchUpdateRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update multiple activity_logss in a single request (requires ownership)"""
    logger.debug(f"Batch updating {len(request.items)} activity_logss")
    
    service = Activity_logsService(db)
    results = []
    
    try:
        for item in request.items:
            # Only include non-None values for partial updates
            update_dict = await _safe_updates(db, item.id, {k: v for k, v in item.updates.model_dump().items() if v is not None})
            result = await service.update(item.id, update_dict, user_id=str(current_user.id))
            if result:
                results.append(result)
        
        logger.info(f"Batch updated {len(results)} activity_logss successfully")
        return results
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch update: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch update failed")


@router.put("/{id}", response_model=Activity_logsResponse)
async def update_activity_logs(
    id: int,
    data: Activity_logsUpdateData,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update an existing activity_logs (requires ownership)"""
    logger.debug(f"Updating activity_logs {id} with data: {data}")

    service = Activity_logsService(db)
    try:
        # Only include non-None values for partial updates
        update_dict = await _safe_updates(db, id, {k: v for k, v in data.model_dump().items() if v is not None})
        result = await service.update(id, update_dict, user_id=str(current_user.id))
        if not result:
            logger.warning(f"Activity_logs with id {id} not found for update")
            raise HTTPException(status_code=404, detail="Activity_logs not found")
        
        logger.info(f"Activity_logs {id} updated successfully")
        return result
    except HTTPException:
        raise
    except ValueError as e:
        logger.error(f"Validation error updating activity_logs {id}: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating activity_logs {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/batch")
async def delete_activity_logss_batch(
    request: Activity_logsBatchDeleteRequest,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete multiple activity_logss by their IDs (requires ownership)"""
    logger.debug(f"Batch deleting {len(request.ids)} activity_logss")
    
    service = Activity_logsService(db)
    deleted_count = 0
    
    try:
        for item_id in request.ids:
            success = await service.delete(item_id, user_id=str(current_user.id))
            if success:
                deleted_count += 1
        
        logger.info(f"Batch deleted {deleted_count} activity_logss successfully")
        return {"message": f"Successfully deleted {deleted_count} activity_logss", "deleted_count": deleted_count}
    except Exception as e:
        await db.rollback()
        logger.error(f"Error in batch delete: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Batch delete failed")


@router.delete("/{id}")
async def delete_activity_logs(
    id: int,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a single activity_logs by ID (requires ownership)"""
    logger.debug(f"Deleting activity_logs with id: {id}")
    
    service = Activity_logsService(db)
    try:
        success = await service.delete(id, user_id=str(current_user.id))
        if not success:
            logger.warning(f"Activity_logs with id {id} not found for deletion")
            raise HTTPException(status_code=404, detail="Activity_logs not found")
        
        logger.info(f"Activity_logs {id} deleted successfully")
        return {"message": "Activity_logs deleted successfully", "id": id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting activity_logs {id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")