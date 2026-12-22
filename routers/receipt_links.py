"""QR link on the payment receipt.

Two routes:
- POST /api/v1/debts/payments/{id}/receipt-link  (logged in) creates / returns the
  random token of a payment's receipt and records which print template it uses.
- POST /api/v1/debts/payments/{id}/prints        (logged in) records one print of the receipt;
  GET  /api/v1/debts/payments/{id}/prints        how many times it was printed, by whom, when.
- GET  /api/v1/public/receipts/{token}           (public, read-only) returns what is
  printed on the receipt — customer, invoices, amounts, the customer-facing note —
  and nothing internal: no internal note, no representative, no ids besides the
  receipt number, no customer balance, phone or address.
"""
import logging
import re
import secrets
import time
from collections import deque
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.app_users import App_users
from models.debts import Debts
from models.payment_details import PaymentDetails
from models.payment_receipt_links import PaymentReceiptLinks
from models.payment_receipt_notes import PaymentReceiptNotes
from models.payment_receipt_prints import PaymentReceiptPrints
from models.payments import Payments
from schemas.auth import UserResponse
from services.area_scope import get_customer_scope, get_scoped_pharmacy_names
from services.customer_names import normalize_name

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["receipt_links"])

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_TEMPLATE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

# Sent on every answer of the public endpoint, errors included
_PRIVATE_HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}

# Public endpoint: at most this many requests per client address per window
_RATE_LIMIT = 40
_RATE_WINDOW_SECONDS = 60
_hits: Dict[str, deque] = {}


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate_limit(request: Request) -> None:
    now = time.monotonic()
    ip = _client_ip(request)
    window = _hits.setdefault(ip, deque())
    while window and now - window[0] > _RATE_WINDOW_SECONDS:
        window.popleft()
    if len(window) >= _RATE_LIMIT:
        raise HTTPException(status_code=429, detail="طلبات كثيرة، حاول بعد قليل", headers=_PRIVATE_HEADERS)
    window.append(now)
    if len(_hits) > 5000:  # keep the table bounded
        stale = [k for k, v in _hits.items() if not v or now - v[-1] > _RATE_WINDOW_SECONDS]
        for key in stale[:2500]:
            _hits.pop(key, None)


_links_table_ready = False


async def _ensure_links_table(db: AsyncSession) -> None:
    """Create the links table on first use (idempotent); never touches payments."""
    global _links_table_ready
    if _links_table_ready:
        return
    conn = await db.connection()
    await conn.run_sync(lambda c: PaymentReceiptLinks.__table__.create(c, checkfirst=True))
    await db.commit()
    _links_table_ready = True


class ReceiptLinkRequest(BaseModel):
    template_id: Optional[str] = None


class ReceiptLinkResponse(BaseModel):
    token: str


class PublicReceiptItem(BaseModel):
    invoice_number: str
    original_amount: float
    amount_applied: float
    returns_applied: float = 0  # returns deducted from this invoice before (rejected ones left out)


class PublicReceipt(BaseModel):
    receipt_number: str
    template_id: Optional[str] = None
    customer_name: str
    date: Optional[str] = None
    items: List[PublicReceiptItem]
    total_selected: float
    discount: float
    returns_amount: float
    net_received: float
    receipt_notes: Optional[str] = None
    canceled: bool = False


@router.post("/debts/payments/{payment_id}/receipt-link", response_model=ReceiptLinkResponse)
async def create_receipt_link(
    payment_id: int,
    data: ReceiptLinkRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """The receipt's public token (created on first call). The caller must be
    allowed to see the payment's customer, like everywhere else for reps/managers."""
    payment = (await db.execute(select(Payments).where(Payments.id == payment_id))).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="الدفعة غير موجودة")

    scope = await get_customer_scope(db, current_user)
    names = await get_scoped_pharmacy_names(db, scope)
    if names is not None and normalize_name(payment.customer_name) not in names:
        raise HTTPException(status_code=403, detail="هذا الزبون خارج نطاق صلاحياتك")

    template_id = data.template_id if data.template_id and _TEMPLATE_RE.match(data.template_id) else None
    await _ensure_links_table(db)
    link = (await db.execute(select(PaymentReceiptLinks).where(PaymentReceiptLinks.payment_id == payment_id))).scalar_one_or_none()
    if link is None:
        link = PaymentReceiptLinks(token=secrets.token_urlsafe(16), payment_id=payment_id, template_id=template_id)
        db.add(link)
    elif template_id and link.template_id != template_id:
        link.template_id = template_id
    await db.commit()
    return ReceiptLinkResponse(token=link.token)


# ---------- how many times a receipt was printed ----------

_prints_table_ready = False


async def ensure_prints_table(db: AsyncSession) -> None:
    """Create the prints table on first use (idempotent); never touches payments."""
    global _prints_table_ready
    if _prints_table_ready:
        return
    conn = await db.connection()
    await conn.run_sync(lambda c: PaymentReceiptPrints.__table__.create(c, checkfirst=True))
    await db.commit()
    _prints_table_ready = True


async def print_counts(db: AsyncSession, payment_ids: List[int]) -> Dict[int, int]:
    """{payment id: times its receipt was printed} for the payments given."""
    if not payment_ids:
        return {}
    await ensure_prints_table(db)
    rows = await db.execute(
        select(PaymentReceiptPrints.payment_id, func.count(PaymentReceiptPrints.id))
        .where(PaymentReceiptPrints.payment_id.in_(payment_ids))
        .group_by(PaymentReceiptPrints.payment_id)
    )
    return {pid: n for pid, n in rows.all()}


_METHODS = {"normal", "thermal", "rawbt", "share"}


class PrintRequest(BaseModel):
    method: Optional[str] = None


class PrintEntry(BaseModel):
    printed_by_name: Optional[str] = None
    method: Optional[str] = None
    printed_at: Optional[str] = None


class PrintsResponse(BaseModel):
    count: int
    prints: List[PrintEntry]  # newest first (at most 50)


async def _visible_payment(db: AsyncSession, current_user: UserResponse, payment_id: int) -> Payments:
    payment = (await db.execute(select(Payments).where(Payments.id == payment_id))).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="الدفعة غير موجودة")
    scope = await get_customer_scope(db, current_user)
    names = await get_scoped_pharmacy_names(db, scope)
    if names is not None and normalize_name(payment.customer_name) not in names:
        raise HTTPException(status_code=403, detail="هذا الزبون خارج نطاق صلاحياتك")
    return payment


async def _prints(db: AsyncSession, payment_id: int) -> PrintsResponse:
    count = (await db.execute(
        select(func.count(PaymentReceiptPrints.id)).where(PaymentReceiptPrints.payment_id == payment_id)
    )).scalar() or 0
    rows = (await db.execute(
        select(PaymentReceiptPrints)
        .where(PaymentReceiptPrints.payment_id == payment_id)
        .order_by(PaymentReceiptPrints.id.desc())
        .limit(50)
    )).scalars().all()
    return PrintsResponse(
        count=count,
        prints=[
            PrintEntry(
                printed_by_name=r.printed_by_name,
                method=r.method,
                printed_at=r.printed_at.isoformat() if r.printed_at else None,
            )
            for r in rows
        ],
    )


@router.get("/debts/payments/{payment_id}/prints", response_model=PrintsResponse)
async def get_receipt_prints(
    payment_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """How many times the payment's receipt was printed, and by whom."""
    await _visible_payment(db, current_user, payment_id)
    await ensure_prints_table(db)
    return await _prints(db, payment_id)


@router.post("/debts/payments/{payment_id}/prints", response_model=PrintsResponse)
async def record_receipt_print(
    payment_id: int,
    data: PrintRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """Records one print of the receipt (by whoever may see the payment). A canceled
    payment's receipt is not printed."""
    payment = await _visible_payment(db, current_user, payment_id)
    if payment.status == "canceled":
        raise HTTPException(status_code=400, detail="الدفعة ملغاة — ما ينطبع وصلها")
    await ensure_prints_table(db)
    name = (await db.execute(
        select(App_users.name).where(App_users.user_id == str(current_user.id)).order_by(App_users.id)
    )).scalars().first()
    db.add(PaymentReceiptPrints(
        payment_id=payment_id,
        printed_by=str(current_user.id),
        printed_by_name=(name or "").strip() or current_user.name or str(current_user.id),
        method=data.method if data.method in _METHODS else None,
    ))
    await db.commit()
    return await _prints(db, payment_id)


@router.get("/public/receipts/{token}", response_model=PublicReceipt)
async def public_receipt(
    token: str,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Public, read-only receipt. Unknown or malformed tokens all answer the same 404."""
    _check_rate_limit(request)
    response.headers.update(_PRIVATE_HEADERS)

    not_found = HTTPException(status_code=404, detail="الوصل غير موجود", headers=_PRIVATE_HEADERS)
    if not _TOKEN_RE.match(token):
        raise not_found
    await _ensure_links_table(db)
    link = (await db.execute(select(PaymentReceiptLinks).where(PaymentReceiptLinks.token == token))).scalar_one_or_none()
    if link is None:
        raise not_found
    payment = (await db.execute(select(Payments).where(Payments.id == link.payment_id))).scalar_one_or_none()
    if payment is None:
        raise not_found

    rows = (await db.execute(
        select(Debts.id, Debts.invoice_number, Debts.amount, PaymentDetails.amount_applied)
        .join(PaymentDetails, PaymentDetails.debt_id == Debts.id)
        .where(PaymentDetails.payment_id == payment.id)
        .order_by(PaymentDetails.id)
    )).all()
    from services.return_ledger import returns_applied_by_debt

    off = await returns_applied_by_debt(db, [r[0] for r in rows], before=payment.created_at)
    items = [
        PublicReceiptItem(invoice_number=str(inv), original_amount=amt, amount_applied=applied,
                          returns_applied=off.get(did, 0.0))
        for did, inv, amt, applied in rows
    ]

    # The note for the customer lives in its own table, which may not exist yet
    from routers.debts import _ensure_receipt_notes_table

    await _ensure_receipt_notes_table(db)
    note = (
        await db.execute(select(PaymentReceiptNotes.note).where(PaymentReceiptNotes.payment_id == payment.id))
    ).scalar_one_or_none()

    return PublicReceipt(
        receipt_number=f"PAY-{payment.id}",
        template_id=link.template_id,
        customer_name=payment.customer_name,
        date=payment.created_at.isoformat() if payment.created_at else None,
        items=items,
        total_selected=payment.total_selected,
        discount=payment.discount or 0,
        returns_amount=payment.returns_amount or 0,
        net_received=payment.net_received,
        receipt_notes=note,
        canceled=(payment.status == "canceled"),
    )
