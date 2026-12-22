from core.database import Base
from sqlalchemy import Column, DateTime, Integer, String, func


class PaymentReceiptPrints(Base):
    """One row per print of a payment's receipt (the first print right after collecting, and
    every reprint later): who printed it, how, and when — so a receipt printed several times
    is visible. Own table, created on first use; the payments table is not altered."""

    __tablename__ = "payment_receipt_prints"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    payment_id = Column(Integer, nullable=False, index=True)
    printed_by = Column(String, nullable=False)  # user id
    printed_by_name = Column(String, nullable=True)
    method = Column(String(16), nullable=True)  # normal | thermal | rawbt | share
    printed_at = Column(DateTime(timezone=True), server_default=func.now())
