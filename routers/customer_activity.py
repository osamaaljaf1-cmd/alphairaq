import logging
from datetime import date as date_type, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from schemas.auth import UserResponse
from models.activity_logs import Activity_logs
from models.orders import Orders
from models.payments import Payments
from models.returns import Returns
from models.debts import Debts
from models.pharmacies import Pharmacies
from models.doctors import Doctors
from models.products import Products
from models.representatives import Representatives
from models.order_items import Order_items
from models.collection_appointments import CollectionAppointments
from services.access import require_view_any
from services.area_scope import get_customer_scope
from services.customer_names import name_sql, normalize_name

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/customer-activity", tags=["customer-activity"])


class ActivityEvent(BaseModel):
    type: str  # "sale" | "return" | "payment" | "debt" | "visit" | "appointment"
    id: int
    date: Optional[datetime] = None
    status: Optional[str] = None
    amount: Optional[float] = None
    rep_name: Optional[str] = None
    product_name: Optional[str] = None
    quantity: Optional[int] = None
    reason: Optional[str] = None
    notes: Optional[str] = None
    reference: Optional[str] = None  # invoice number for debts
    invoice_date: Optional[str] = None  # a debt: the invoice's own date (the event's date = when it was uploaded)
    remaining_amount: Optional[float] = None
    visit_type: Optional[str] = None
    outcome_label: Optional[str] = None  # a pharmacy visit's result (services/visit_outcomes.py); none for older visits
    collection_date: Optional[date_type] = None
    # visit reports: the pharmacy the doctor was visited about and the item presented
    pharmacy_name: Optional[str] = None
    item_name: Optional[str] = None
    # a visit report: where it was written, and a debt follow-up's appointments (several dates,
    # each for some invoices; none: the debt as a whole)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    appointments: List["AppointmentOut"] = []
    # a return: the invoices its value was deducted from, and what is left on the customer's account
    applications: List[dict] = []
    on_account: Optional[float] = None

    class Config:
        from_attributes = True


class AppointmentOut(BaseModel):
    date: date_type
    invoices: List[str] = []


ActivityEvent.model_rebuild()


class DebtSummary(BaseModel):
    has_debt: bool
    total_remaining: float
    unpaid_count: int


class CustomerActivityResponse(BaseModel):
    customer_name: str
    debt_summary: DebtSummary
    events: List[ActivityEvent]


async def _ensure_in_scope(db: AsyncSession, current_user: UserResponse, area_id, representative_id) -> None:
    """A rep/manager may only open the activity log of a customer in their own
    scope (assigned areas or reps) — the same rule the customer lists use."""
    scope = await get_customer_scope(db, current_user)
    if scope.covers(area_id, representative_id):
        return
    raise HTTPException(status_code=403, detail="هذا الزبون خارج نطاق صلاحياتك")


async def _debt_summary(db: AsyncSession, customer_name: str) -> DebtSummary:
    result = await db.execute(
        select(
            func.coalesce(func.sum(Debts.remaining_amount), 0.0),
            func.count(Debts.id).filter(Debts.status != "paid"),
        ).where(name_sql(Debts.customer_name) == normalize_name(customer_name))
    )
    total_remaining, unpaid_count = result.one()
    total_remaining = float(total_remaining or 0)
    return DebtSummary(
        has_debt=total_remaining > 0.01,
        total_remaining=round(total_remaining, 2),
        unpaid_count=unpaid_count or 0,
    )


def _sort_key(e: "ActivityEvent") -> float:
    return e.date.timestamp() if e.date else 0.0


async def _build_timeline(
    db: AsyncSession,
    customer_name: str,
    pharmacy_id: Optional[int] = None,
    doctor_id: Optional[int] = None,
) -> List[ActivityEvent]:
    """Everything recorded against one customer: sales, returns, payments,
    debt invoices, visit reports and collection appointments."""
    order_q = select(Orders)
    return_q = select(Returns)
    if pharmacy_id is not None:
        order_q = order_q.where(Orders.pharmacy_id == pharmacy_id)
        return_q = return_q.where(Returns.pharmacy_id == pharmacy_id)
        log_q = select(Activity_logs).where(
            Activity_logs.type == "pharmacy_visit",
            or_(
                Activity_logs.pharmacy_id == pharmacy_id,
                func.lower(func.trim(Activity_logs.pharmacy_name)) == customer_name.strip().lower(),
            ),
        )
    else:
        order_q = order_q.where(Orders.doctor_id == doctor_id)
        return_q = return_q.where(Returns.doctor_id == doctor_id)
        log_q = select(Activity_logs).where(
            Activity_logs.type == "doctor_visit",
            Activity_logs.doctor_id == doctor_id,
        )

    name_key = normalize_name(customer_name)
    payment_q = select(Payments).where(name_sql(Payments.customer_name) == name_key)
    debt_q = select(Debts).where(name_sql(Debts.customer_name) == name_key)

    orders = (await db.execute(order_q.order_by(Orders.created_at.desc()).limit(300))).scalars().all()
    returns = (await db.execute(return_q.order_by(Returns.created_at.desc()).limit(300))).scalars().all()
    logs = (await db.execute(log_q.order_by(Activity_logs.timestamp.desc()).limit(300))).scalars().all()
    payments = (await db.execute(payment_q.order_by(Payments.created_at.desc()).limit(300))).scalars().all()
    debts = (await db.execute(debt_q.order_by(Debts.created_at.desc()).limit(300))).scalars().all()

    rep_ids = {o.representative_id for o in orders if o.representative_id}
    rep_ids |= {r.representative_id for r in returns if r.representative_id}
    rep_ids |= {l.rep_id for l in logs if l.rep_id}
    rep_map = {}
    if rep_ids:
        rep_result = await db.execute(select(Representatives).where(Representatives.id.in_(rep_ids)))
        rep_map = {r.id: r.name for r in rep_result.scalars().all()}

    product_ids = {r.product_id for r in returns if r.product_id}
    product_map = {}
    if product_ids:
        prod_result = await db.execute(select(Products).where(Products.id.in_(product_ids)))
        product_map = {p.id: p.name for p in prod_result.scalars().all()}

    events: List[ActivityEvent] = []
    for o in orders:
        events.append(ActivityEvent(
            type="sale",
            id=o.id,
            date=o.created_at,
            status=o.status,
            amount=o.total_amount,
            rep_name=rep_map.get(o.representative_id),
            notes=o.notes,
        ))
    from services.return_ledger import return_ledger

    ledger = await return_ledger(db, [r.id for r in returns])
    for r in returns:
        led = ledger.get(r.id, {})
        events.append(ActivityEvent(
            type="return",
            id=r.id,
            date=r.created_at,
            status=r.status,
            amount=led.get("value"),
            rep_name=rep_map.get(r.representative_id),
            product_name=product_map.get(r.product_id),
            quantity=r.quantity,
            reason=r.reason,
            reference=r.invoice_number,
            applications=led.get("applications", []),
            on_account=led.get("on_account"),
        ))
    for p in payments:
        events.append(ActivityEvent(
            type="payment",
            id=p.id,
            date=p.created_at,
            status="canceled" if p.status == "canceled" else "active",
            amount=p.net_received,
            rep_name=p.rep_name,
            notes=p.notes,
        ))
    def _invoice_day(d) -> Optional[datetime]:
        """An invoice sits in the log on its own date (midday Baghdad), not when it was uploaded."""
        try:
            day = date_type.fromisoformat((d.invoice_date or "")[:10])
        except ValueError:
            return d.created_at
        return datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone(timedelta(hours=3)))

    for d in debts:
        events.append(ActivityEvent(
            type="debt",
            id=d.id,
            date=_invoice_day(d),
            status=d.status,
            amount=d.amount,
            remaining_amount=d.remaining_amount,
            reference=d.invoice_number,
            invoice_date=d.invoice_date,
            notes=d.notes,
        ))
    # the appointments of the debt follow-ups (one row per date); older visits have none and
    # keep their single collection_date
    appts: dict = {}
    follow_ups = [l.id for l in logs if l.visit_type == "debt_follow_up"]
    if follow_ups:
        from routers.collections import _invoice_list, ensure_appointments_table

        await ensure_appointments_table(db)
        rows = await db.execute(
            select(CollectionAppointments)
            .where(CollectionAppointments.log_id.in_(follow_ups))
            .order_by(CollectionAppointments.collection_date, CollectionAppointments.id)
        )
        for a in rows.scalars():
            appts.setdefault(a.log_id, []).append(AppointmentOut(date=a.collection_date, invoices=_invoice_list(a.invoices)))
    from services.visit_outcomes import outcome_labels

    labels = await outcome_labels(db, [l.id for l in logs if l.type == "pharmacy_visit"])
    for l in logs:
        is_appointment = l.visit_type == "debt_follow_up" and l.collection_date is not None
        events.append(ActivityEvent(
            type="appointment" if is_appointment else "visit",
            id=l.id,
            date=l.timestamp,
            rep_name=rep_map.get(l.rep_id),
            notes=l.details,
            visit_type=l.visit_type,
            outcome_label=labels.get(l.id),
            collection_date=l.collection_date,
            pharmacy_name=(l.pharmacy_name or None),
            item_name=(l.item_name or None),
            latitude=l.latitude,
            longitude=l.longitude,
            appointments=appts.get(l.id) or (
                [AppointmentOut(date=l.collection_date)] if is_appointment else []
            ),
        ))

    events.sort(key=_sort_key, reverse=True)
    return events


@router.get("/pharmacy/{pharmacy_id}", response_model=CustomerActivityResponse)
async def get_pharmacy_activity(
    pharmacy_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Chronological timeline for one pharmacy (sales, returns, payments, debts, visit reports,
    collection appointments), with its current debt total. Also the rep operations page's
    "previous visits" of the chosen pharmacy."""
    pharmacy = await _scoped_pharmacy(db, current_user, pharmacy_id)

    events = await _build_timeline(db, pharmacy.name, pharmacy_id=pharmacy_id)
    debt = await _debt_summary(db, pharmacy.name)
    return CustomerActivityResponse(customer_name=pharmacy.name, debt_summary=debt, events=events)


async def _scoped_pharmacy(db: AsyncSession, current_user: UserResponse, pharmacy_id: int) -> Pharmacies:
    await require_view_any(db, current_user, ("customers", "pharmacy_visits"))
    result = await db.execute(select(Pharmacies).where(Pharmacies.id == pharmacy_id))
    pharmacy = result.scalar_one_or_none()
    if not pharmacy:
        raise HTTPException(status_code=404, detail="الصيدلية غير موجودة")
    await _ensure_in_scope(db, current_user, pharmacy.area_id, pharmacy.representative_id)
    return pharmacy


class HistoryOrderItem(BaseModel):
    product_name: str
    quantity: int
    gift_qty: int = 0
    unit_price: float
    has_deal: bool = False


class HistoryOrder(BaseModel):
    id: int
    status: str
    total_amount: Optional[float] = None
    bonus_total: Optional[float] = None
    notes: Optional[str] = None
    rep_name: Optional[str] = None
    doctor_name: Optional[str] = None
    created_at: Optional[datetime] = None
    manager_approved_at: Optional[datetime] = None
    manager_approved_by: Optional[str] = None
    accounting_approved_at: Optional[datetime] = None
    accounting_approved_by: Optional[str] = None
    printed_at: Optional[datetime] = None
    printed_by: Optional[str] = None
    delivered_at: Optional[datetime] = None
    delivered_by: Optional[str] = None
    items: List[HistoryOrderItem] = []


@router.get("/pharmacy/{pharmacy_id}/orders/{order_id}", response_model=HistoryOrder)
async def get_pharmacy_order(
    pharmacy_id: int,
    order_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """One order of the pharmacy, with its items: the details of a sale in its timeline (the
    caller may see the pharmacy, so its orders, whoever wrote them)."""
    await _scoped_pharmacy(db, current_user, pharmacy_id)
    order = (
        await db.execute(select(Orders).where(Orders.id == order_id, Orders.pharmacy_id == pharmacy_id))
    ).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="الطلبية غير موجودة")
    rows = (
        await db.execute(
            select(Order_items, Products.name)
            .outerjoin(Products, Products.id == Order_items.product_id)
            .where(Order_items.order_id == order.id)
            .order_by(Order_items.id)
        )
    ).all()
    rep_name = None
    if order.representative_id:
        rep_name = (
            await db.execute(select(Representatives.name).where(Representatives.id == order.representative_id))
        ).scalar_one_or_none()
    doctor_name = None
    if order.doctor_id:
        doctor_name = (await db.execute(select(Doctors.name).where(Doctors.id == order.doctor_id))).scalar_one_or_none()
    return HistoryOrder(
        id=order.id,
        status=order.status,
        total_amount=order.total_amount,
        bonus_total=order.bonus_total,
        notes=order.notes,
        rep_name=rep_name,
        doctor_name=doctor_name,
        created_at=order.created_at,
        manager_approved_at=order.manager_approved_at,
        manager_approved_by=order.manager_approved_by,
        accounting_approved_at=order.accounting_approved_at,
        accounting_approved_by=order.accounting_approved_by,
        printed_at=order.printed_at,
        printed_by=order.printed_by,
        delivered_at=order.delivered_at,
        delivered_by=order.delivered_by,
        items=[
            HistoryOrderItem(
                product_name=name or f"صنف #{it.product_id}",
                quantity=it.quantity or 0,
                gift_qty=it.gift_qty or 0,
                unit_price=it.unit_price or 0,
                has_deal=bool(it.has_deal),
            )
            for it, name in rows
        ],
    )


@router.get("/doctor/{doctor_id}", response_model=CustomerActivityResponse)
async def get_doctor_activity(
    doctor_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Chronological timeline for one doctor (sales, returns, payments, debts, visit reports),
    with its current debt total."""
    await require_view_any(db, current_user, ("customers",))
    result = await db.execute(select(Doctors).where(Doctors.id == doctor_id))
    doctor = result.scalar_one_or_none()
    if not doctor:
        raise HTTPException(status_code=404, detail="الطبيب غير موجود")
    await _ensure_in_scope(db, current_user, doctor.area_id, doctor.representative_id)

    events = await _build_timeline(db, doctor.name, doctor_id=doctor_id)
    debt = await _debt_summary(db, doctor.name)
    return CustomerActivityResponse(customer_name=doctor.name, debt_summary=debt, events=events)
