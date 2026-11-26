"""Shelf count (جرد الرف) reads: what to count at a pharmacy, and what it sells of each product.
The counts themselves are saved with the pharmacy visit (routers/activity_logs.py)."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.pharmacies import Pharmacies
from schemas.auth import UserResponse
from services.access import require_view_any
from services.area_scope import get_customer_scope
from services.shelf_consumption import consumption, suggested_products

router = APIRouter(prefix="/api/v1/shelf", tags=["shelf"])


async def _visible_pharmacy(db: AsyncSession, user: UserResponse, pharmacy_id: int) -> Pharmacies:
    await require_view_any(db, user, ("pharmacy_visits", "cycle_plan"))
    ph = await db.get(Pharmacies, pharmacy_id)
    if ph is None:
        raise HTTPException(status_code=404, detail="الصيدلية غير موجودة")
    if not (await get_customer_scope(db, user)).covers(ph.area_id, ph.representative_id):
        raise HTTPException(status_code=403, detail="هذا الزبون ليس ضمن زبائنك")
    return ph


@router.get("/suggest/{pharmacy_id}")
async def shelf_suggest(pharmacy_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _visible_pharmacy(db, current_user, pharmacy_id)
    return await suggested_products(db, pharmacy_id)


@router.get("/pharmacy/{pharmacy_id}")
async def shelf_consumption(pharmacy_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _visible_pharmacy(db, current_user, pharmacy_id)
    return (await consumption(db, [pharmacy_id])).get(pharmacy_id, [])
