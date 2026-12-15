from core.database import Base
from sqlalchemy import Column, Date, DateTime, Integer, String, Text, func


class CollectionAppointmentDismissals(Base):
    """A collection appointment taken off the upcoming list by the management (one row per visit +
    date). The visit and its date stay in the history and the reports; only the open-appointment
    lists (upcoming, notifications, the daily plan) skip it. Delete the row to bring it back.
    Created on first use (routers/collections.ensure_appointments_table)."""

    __tablename__ = "collection_appointment_dismissals"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    log_id = Column(Integer, nullable=False, index=True)
    collection_date = Column(Date, nullable=False)
    dismissed_by = Column(String, nullable=True)
    reason = Column(Text, nullable=True)
    dismissed_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
