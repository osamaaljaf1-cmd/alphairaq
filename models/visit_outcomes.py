"""What a pharmacy visit came to (services/visit_outcomes.py). One row per visit log; visits saved
before this existed have none and are read as «غير مسجّل»."""
from core.database import Base
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, func


class VisitOutcomes(Base):
    __tablename__ = "visit_outcomes"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    log_id = Column(Integer, nullable=False, unique=True, index=True)  # activity_logs.id
    user_id = Column(String, nullable=False, index=True)
    rep_id = Column(Integer, nullable=True, index=True)
    pharmacy_id = Column(Integer, nullable=True, index=True)
    outcome = Column(String, nullable=False)  # services/visit_outcomes.OUTCOMES
    no_order_reason = Column(String, nullable=True)  # NO_ORDER_REASONS, when the visit brought no order
    no_order_note = Column(String, nullable=True)  # the text of «غيره»
    competitor_product = Column(String, nullable=True)
    competitor_price = Column(Float, nullable=True)
    collection_kind = Column(String, nullable=True)  # full | partial (outcomes with a collection)
    unplanned_reason = Column(String, nullable=True)  # UNPLANNED_REASONS, when not in today's plan
    unplanned_note = Column(String, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)  # the pharmacy was chosen in the form
    start_lat = Column(Float, nullable=True)
    start_lng = Column(Float, nullable=True)
    ended_at = Column(DateTime(timezone=True), nullable=True)  # saved
    duration_s = Column(Integer, nullable=True)
    distance_m = Column(Float, nullable=True)  # from the pharmacy's confirmed location, at the save
    suspicious = Column(Boolean, nullable=False, default=False)
    suspicious_reasons = Column(String, nullable=True)  # comma separated: far, short
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AppointmentAmounts(Base):
    """The amount promised for a collection appointment (collection_appointments.id)."""

    __tablename__ = "appointment_amounts"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    appointment_id = Column(Integer, nullable=False, unique=True, index=True)
    amount = Column(Float, nullable=False)
