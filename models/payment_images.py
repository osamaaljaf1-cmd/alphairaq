from core.database import Base
from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func


class PaymentImages(Base):
    """Photos attached to a payment (the stamped receipt, a cheque, the returned goods...).
    A payment can carry several. Kept in its own table (created on first use, like the
    receipt notes); the older single ``payments.receipt_image`` still shows next to them."""

    __tablename__ = "payment_images"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    payment_id = Column(Integer, nullable=False, index=True)
    user_id = Column(String, nullable=True)
    image_base64 = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
