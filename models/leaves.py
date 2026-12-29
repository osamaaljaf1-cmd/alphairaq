"""Rep leave requests and company holidays (routers/leaves.py). New tables, created on first use —
no existing table is altered. An approved leave takes its days out of the rep's plan targets,
adherence and working days (services/leave_days.py)."""
from core.database import Base
from sqlalchemy import Column, Date, DateTime, Integer, String, Text
from sqlalchemy.sql import func


class LeaveRequests(Base):
    __tablename__ = "leave_requests"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    representative_id = Column(Integer, nullable=False, index=True)
    rep_user_id = Column(String, nullable=True)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    kind = Column(String, nullable=False)  # annual | sick | emergency | other
    reason = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="pending")  # pending | approved | rejected | canceled
    coverage = Column(String, nullable=True)  # postpone | transfer (set on approval)
    cover_rep_id = Column(Integer, nullable=True)
    requested_by = Column(String, nullable=True)
    requested_at = Column(DateTime(timezone=True), server_default=func.now())
    decided_by = Column(String, nullable=True)
    decided_by_name = Column(String, nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    manager_note = Column(Text, nullable=True)
    canceled_at = Column(DateTime(timezone=True), nullable=True)


class CompanyHolidays(Base):
    """A day off for everyone (Eid, an occasion): like Friday."""

    __tablename__ = "company_holidays"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    day = Column(Date, nullable=False, index=True)
    name = Column(String, nullable=False)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    deleted_by = Column(String, nullable=True)


class AppointmentMoves(Base):
    """A collection appointment moved by a leave: (log_id, original_date) names the appointment as it is
    stored; the latest row wins. Applied in routers/collections._resolve_appointments."""

    __tablename__ = "appointment_moves"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    log_id = Column(Integer, nullable=False, index=True)
    original_date = Column(Date, nullable=False)
    new_date = Column(Date, nullable=False)
    new_user_id = Column(String, nullable=True)  # None = the rep who set it keeps it
    leave_id = Column(Integer, nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class LeavePlanMoves(Base):
    """What an approval did to a plan row (the record; the rows themselves carry the change)."""

    __tablename__ = "leave_plan_moves"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    leave_id = Column(Integer, nullable=False, index=True)
    item_id = Column(Integer, nullable=False)
    action = Column(String, nullable=False)  # postponed | transferred
    new_item_id = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
