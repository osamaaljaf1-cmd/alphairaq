import logging
from typing import Optional, Dict, Any, List

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from core.data_guard import soft_delete
from models.orders import Orders
from models.order_items import Order_items

logger = logging.getLogger(__name__)

# from accounting's approval on an order is never deleted, only cancelled with a reason
LOCKED_STATUSES = {"accounting_approved", "printed", "delivering", "delivered", "refused", "canceled"}
STATUS_LABELS = {"accounting_approved": "جاهز للطباعة", "printed": "مطبوع", "delivering": "قيد التوصيل",
                 "delivered": "تم التوصيل", "refused": "رفض الزبون الاستلام", "canceled": "ملغي"}


class OrderLocked(Exception):
    def __init__(self, order_id: int, status: str):
        self.order_id, self.status = order_id, status
        label = STATUS_LABELS.get(status, status)
        if status == "canceled":
            msg = f"الطلب #{order_id} ملغي، ويبقى بالسجل"
        else:
            msg = f"الطلب #{order_id} حالته «{label}»: ما ينحذف بعد الحسابات. ألغِه مع ذكر السبب"
        super().__init__(msg)


# ------------------ Service Layer ------------------
class OrdersService:
    """Service layer for Orders operations"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, data: Dict[str, Any], user_id: Optional[str] = None) -> Optional[Orders]:
        """Create a new orders"""
        try:
            if user_id:
                data['user_id'] = user_id
            obj = Orders(**data)
            self.db.add(obj)
            await self.db.commit()
            await self.db.refresh(obj)
            logger.info(f"Created orders with id: {obj.id}")
            return obj
        except Exception as e:
            await self.db.rollback()
            logger.error(f"Error creating orders: {str(e)}")
            raise

    async def check_ownership(self, obj_id: int, user_id: str) -> bool:
        """Check if user owns this record"""
        try:
            obj = await self.get_by_id(obj_id, user_id=user_id)
            return obj is not None
        except Exception as e:
            logger.error(f"Error checking ownership for orders {obj_id}: {str(e)}")
            return False

    async def get_by_id(self, obj_id: int, user_id: Optional[str] = None) -> Optional[Orders]:
        """Get orders by ID (user can only see their own records)"""
        try:
            query = select(Orders).where(Orders.id == obj_id)
            if user_id:
                query = query.where(Orders.user_id == user_id)
            result = await self.db.execute(query)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"Error fetching orders {obj_id}: {str(e)}")
            raise

    async def get_list(
        self, 
        skip: int = 0, 
        limit: int = 20, 
        user_id: Optional[str] = None,
        user_ids: Optional[set] = None,
        where=None,
        query_dict: Optional[Dict[str, Any]] = None,
        sort: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get paginated list of orderss (user can only see their own records)"""
        try:
            query = select(Orders)
            count_query = select(func.count(Orders.id))
            
            if user_id:
                query = query.where(Orders.user_id == user_id)
                count_query = count_query.where(Orders.user_id == user_id)
            if user_ids is not None:
                query = query.where(Orders.user_id.in_(user_ids))
                count_query = count_query.where(Orders.user_id.in_(user_ids))
            if where is not None:
                query = query.where(where)
                count_query = count_query.where(where)
            
            if query_dict:
                for field, value in query_dict.items():
                    if hasattr(Orders, field):
                        query = query.where(getattr(Orders, field) == value)
                        count_query = count_query.where(getattr(Orders, field) == value)
            
            count_result = await self.db.execute(count_query)
            total = count_result.scalar()

            if sort:
                if sort.startswith('-'):
                    field_name = sort[1:]
                    if hasattr(Orders, field_name):
                        query = query.order_by(getattr(Orders, field_name).desc())
                else:
                    if hasattr(Orders, sort):
                        query = query.order_by(getattr(Orders, sort))
            else:
                query = query.order_by(Orders.id.desc())

            result = await self.db.execute(query.offset(skip).limit(limit))
            items = result.scalars().all()

            return {
                "items": items,
                "total": total,
                "skip": skip,
                "limit": limit,
            }
        except Exception as e:
            logger.error(f"Error fetching orders list: {str(e)}")
            raise

    async def update(self, obj_id: int, update_data: Dict[str, Any], user_id: Optional[str] = None) -> Optional[Orders]:
        """Update orders (requires ownership)"""
        try:
            obj = await self.get_by_id(obj_id, user_id=user_id)
            if not obj:
                logger.warning(f"Orders {obj_id} not found for update")
                return None
            for key, value in update_data.items():
                if hasattr(obj, key) and key != 'user_id':
                    setattr(obj, key, value)

            await self.db.commit()
            await self.db.refresh(obj)
            logger.info(f"Updated orders {obj_id}")
            return obj
        except Exception as e:
            await self.db.rollback()
            logger.error(f"Error updating orders {obj_id}: {str(e)}")
            raise

    async def delete(self, obj_id: int, user_id: Optional[str] = None) -> bool:
        """Soft-delete an order (its lines stay with it, hidden too). Pass user_id to restrict to
        the caller's own orders; None allows any order (privileged roles, see the router). An
        order past accounting (LOCKED_STATUSES) is never deleted: OrderLocked, cancel it instead."""
        try:
            obj = await self.get_by_id(obj_id, user_id=user_id)
            if not obj:
                logger.warning(f"Orders {obj_id} not found for deletion")
                return False
            if obj.status in LOCKED_STATUSES:
                raise OrderLocked(obj.id, obj.status)
            soft_delete(obj)
            await self.db.commit()
            logger.info(f"Soft-deleted orders {obj_id}")
            return True
        except OrderLocked:
            raise
        except Exception as e:
            await self.db.rollback()
            logger.error(f"Error deleting orders {obj_id}: {str(e)}")
            raise

    async def get_by_field(self, field_name: str, field_value: Any) -> Optional[Orders]:
        """Get orders by any field"""
        try:
            if not hasattr(Orders, field_name):
                raise ValueError(f"Field {field_name} does not exist on Orders")
            result = await self.db.execute(
                select(Orders).where(getattr(Orders, field_name) == field_value)
            )
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"Error fetching orders by {field_name}: {str(e)}")
            raise

    async def list_by_field(
        self, field_name: str, field_value: Any, skip: int = 0, limit: int = 20
    ) -> List[Orders]:
        """Get list of orderss filtered by field"""
        try:
            if not hasattr(Orders, field_name):
                raise ValueError(f"Field {field_name} does not exist on Orders")
            result = await self.db.execute(
                select(Orders)
                .where(getattr(Orders, field_name) == field_value)
                .offset(skip)
                .limit(limit)
                .order_by(Orders.id.desc())
            )
            return result.scalars().all()
        except Exception as e:
            logger.error(f"Error fetching orderss by {field_name}: {str(e)}")
            raise