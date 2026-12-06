"""A payment's «مرتجعات» taken from the customer's available returns: an app return left on his account
(source "return", source_id = returns.id) or an open Phenix credit note (source "phenix", source_id =
customer_credits.id). A use of a cancelled payment no longer counts. Created on first use
(services/return_credits.ensure_tables)."""
from core.database import Base
from sqlalchemy import Column, DateTime, Float, Integer, String, func


class PaymentReturnUses(Base):
    __tablename__ = "payment_return_uses"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, autoincrement=True)
    payment_id = Column(Integer, nullable=False, index=True)
    source = Column(String, nullable=False)  # return | phenix
    source_id = Column(Integer, nullable=False, index=True)
    amount = Column(Float, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
