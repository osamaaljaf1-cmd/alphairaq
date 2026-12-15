from core.database import Base
from sqlalchemy import Boolean, Column, Date, DateTime, Float, Integer, String


class Pharmacies(Base):
    __tablename__ = "pharmacies"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    name = Column(String, nullable=False)
    customer_number = Column(String, nullable=True)
    address = Column(String, nullable=True)
    phone = Column(String, nullable=True)
    area = Column(String, nullable=True)
    area_id = Column(Integer, nullable=True)
    contact_person = Column(String, nullable=True)
    representative_id = Column(Integer, nullable=True)
    status = Column(String, nullable=True)
    credit_limit = Column(Float, nullable=True)
    # soft delete: a deleted record stays in the database, hidden from every query (core/data_guard.py)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    deleted_by = Column(String, nullable=True)

    # deactivation instead of delete (services/customer_status.py): an inactive customer leaves the
    # lists, pickers, visit plans and targets; its history (orders, visits, debts, reports) stays
    is_active = Column(Boolean, nullable=True, default=True)  # NULL = active (rows from before)
    deactivation_reason = Column(String, nullable=True)  # a code of services/customer_status REASONS
    deactivation_note = Column(String, nullable=True)
    deactivated_by = Column(String, nullable=True)
    deactivated_at = Column(DateTime(timezone=True), nullable=True)
    reactivate_on = Column(Date, nullable=True)  # optional: reactivated automatically on this day
