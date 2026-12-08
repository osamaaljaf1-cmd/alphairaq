import logging
from typing import Optional, Dict, Any, List

from sqlalchemy import select, func, delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession

from models.returns import Returns
from models.return_items import Return_items

logger = logging.getLogger(__name__)


# ------------------ Service Layer ------------------
class ReturnsService:
    """Service layer for Returns operations"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, data: Dict[str, Any], user_id: Optional[str] = None) -> Optional[Returns]:
        """Create a new returns"""
        try:
            if user_id:
                data['user_id'] = user_id
            obj = Returns(**data)
            self.db.add(obj)
            await self.db.commit()
            await self.db.refresh(obj)
            logger.info(f"Created returns with id: {obj.id}")
            return obj
        except Exception as e:
            await self.db.rollback()
            logger.error(f"Error creating returns: {str(e)}")
            raise

    async def check_ownership(self, obj_id: int, user_id: str) -> bool:
        """Check if user owns this record"""
        try:
            obj = await self.get_by_id(obj_id, user_id=user_id)
            return obj is not None
        except Exception as e:
            logger.error(f"Error checking ownership for returns {obj_id}: {str(e)}")
            return False

    async def get_by_id(self, obj_id: int, user_id: Optional[str] = None) -> Optional[Returns]:
        """Get returns by ID (user can only see their own records)"""
        try:
            query = select(Returns).where(Returns.id == obj_id)
            if user_id:
                query = query.where(Returns.user_id == user_id)
            result = await self.db.execute(query)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"Error fetching returns {obj_id}: {str(e)}")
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
        """Get paginated list of returnss (user can only see their own records)"""
        try:
            query = select(Returns)
            count_query = select(func.count(Returns.id))
            
            if user_id:
                query = query.where(Returns.user_id == user_id)
                count_query = count_query.where(Returns.user_id == user_id)
            if user_ids is not None:
                query = query.where(Returns.user_id.in_(user_ids))
                count_query = count_query.where(Returns.user_id.in_(user_ids))
            if where is not None:
                query = query.where(where)
                count_query = count_query.where(where)
            
            if query_dict:
                for field, value in query_dict.items():
                    if hasattr(Returns, field):
                        query = query.where(getattr(Returns, field) == value)
                        count_query = count_query.where(getattr(Returns, field) == value)
            
            count_result = await self.db.execute(count_query)
            total = count_result.scalar()

            if sort:
                if sort.startswith('-'):
                    field_name = sort[1:]
                    if hasattr(Returns, field_name):
                        query = query.order_by(getattr(Returns, field_name).desc())
                else:
                    if hasattr(Returns, sort):
                        query = query.order_by(getattr(Returns, sort))
            else:
                query = query.order_by(Returns.id.desc())

            result = await self.db.execute(query.offset(skip).limit(limit))
            items = result.scalars().all()

            return {
                "items": items,
                "total": total,
                "skip": skip,
                "limit": limit,
            }
        except Exception as e:
            logger.error(f"Error fetching returns list: {str(e)}")
            raise

    async def update(self, obj_id: int, update_data: Dict[str, Any], user_id: Optional[str] = None) -> Optional[Returns]:
        """Update returns (requires ownership)"""
        try:
            obj = await self.get_by_id(obj_id, user_id=user_id)
            if not obj:
                logger.warning(f"Returns {obj_id} not found for update")
                return None
            for key, value in update_data.items():
                if hasattr(obj, key) and key != 'user_id':
                    setattr(obj, key, value)

            await self.db.commit()
            await self.db.refresh(obj)
            logger.info(f"Updated returns {obj_id}")
            return obj
        except Exception as e:
            await self.db.rollback()
            logger.error(f"Error updating returns {obj_id}: {str(e)}")
            raise

    async def delete(self, obj_id: int, user_id: Optional[str] = None) -> bool:
        """Delete a return (and its line items, which have no DB-level
        cascade — return_id is a plain column, not a real FK). Pass
        user_id to restrict to the caller's own returns; pass None to allow
        deleting any return (used for privileged roles, see the router)."""
        try:
            obj = await self.get_by_id(obj_id, user_id=user_id)
            if not obj:
                logger.warning(f"Returns {obj_id} not found for deletion")
                return False
            # what it took off invoices goes back (a rejected one already gave it back); refused while a
            # payment that took it in «مرتجعات» stands
            from services.return_undo import check_not_used, forget_deductions, give_back_deductions

            await check_not_used(self.db, obj_id, "احذفه")
            if (obj.status or "") != "rejected":
                await give_back_deductions(self.db, obj_id)
            await forget_deductions(self.db, obj_id)
            await self.db.execute(sa_delete(Return_items).where(Return_items.return_id == obj_id))
            await self.db.delete(obj)
            await self.db.commit()
            logger.info(f"Deleted returns {obj_id} and its return_items")
            return True
        except Exception as e:
            await self.db.rollback()
            logger.error(f"Error deleting returns {obj_id}: {str(e)}")
            raise

    async def get_by_field(self, field_name: str, field_value: Any) -> Optional[Returns]:
        """Get returns by any field"""
        try:
            if not hasattr(Returns, field_name):
                raise ValueError(f"Field {field_name} does not exist on Returns")
            result = await self.db.execute(
                select(Returns).where(getattr(Returns, field_name) == field_value)
            )
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"Error fetching returns by {field_name}: {str(e)}")
            raise

    async def list_by_field(
        self, field_name: str, field_value: Any, skip: int = 0, limit: int = 20
    ) -> List[Returns]:
        """Get list of returnss filtered by field"""
        try:
            if not hasattr(Returns, field_name):
                raise ValueError(f"Field {field_name} does not exist on Returns")
            result = await self.db.execute(
                select(Returns)
                .where(getattr(Returns, field_name) == field_value)
                .offset(skip)
                .limit(limit)
                .order_by(Returns.id.desc())
            )
            return result.scalars().all()
        except Exception as e:
            logger.error(f"Error fetching returnss by {field_name}: {str(e)}")
            raise