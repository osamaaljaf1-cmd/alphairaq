"""Shelf count (جرد الرف): how many units of one of our products a pharmacy had on its shelf when
the rep counted it during a visit. Together with our deliveries it tells what the pharmacy sold
(services/shelf_consumption.py)."""
from core.database import Base
from sqlalchemy import Column, DateTime, Float, Integer, String


class Shelf_counts(Base):
    __tablename__ = "shelf_counts"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    pharmacy_id = Column(Integer, nullable=False, index=True)
    product_id = Column(Integer, nullable=False, index=True)
    quantity = Column(Float, nullable=False)
    counted_at = Column(DateTime(timezone=True), nullable=False)
    activity_log_id = Column(Integer, nullable=True, index=True)  # the visit it was counted in
    user_id = Column(String, nullable=True)
    rep_id = Column(Integer, nullable=True)
