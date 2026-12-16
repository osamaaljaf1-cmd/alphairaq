from core.database import Base
from sqlalchemy import Column, DateTime, Float, Integer, String, Text, func


class VisitChecks(Base):
    """What was checked when a visit was saved: the GPS accuracy, and the distance to the customer's
    confirmed location at that moment (None: the customer had no confirmed location). One row per
    visit, a table of its own created on first use: activity_logs is never altered."""

    __tablename__ = "visit_checks"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    log_id = Column(Integer, nullable=False, unique=True, index=True)
    kind = Column(String, nullable=False)  # pharmacy | doctor
    customer_id = Column(Integer, nullable=True)
    accuracy_m = Column(Float, nullable=True)
    distance_m = Column(Float, nullable=True)
    radius_m = Column(Float, nullable=True)  # the radius in force when it was saved
    customer_location = Column(String, nullable=False, default="none")  # confirmed | unconfirmed | none
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class LocationProposals(Base):
    """A customer with no confirmed location: its first trusted visit (a precise GPS fix) proposes
    one, and a manager approves it before distances are measured against it."""

    __tablename__ = "location_proposals"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    kind = Column(String, nullable=False)  # pharmacy | doctor
    customer_id = Column(Integer, nullable=False, index=True)
    customer_name = Column(String, nullable=True)
    latitude = Column(Float, nullable=False)
    longitude = Column(Float, nullable=False)
    accuracy_m = Column(Float, nullable=True)
    log_id = Column(Integer, nullable=True)
    user_id = Column(String, nullable=True)  # who made the visit
    status = Column(String, nullable=False, default="pending")  # pending | approved | rejected
    decided_by = Column(String, nullable=True)
    decided_by_name = Column(String, nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class DoctorLocations(Base):
    """Where a doctor's clinic is (one point per doctor), set by an approved proposal."""

    __tablename__ = "doctor_locations"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    doctor_id = Column(Integer, nullable=False, unique=True, index=True)
    latitude = Column(Float, nullable=False)
    longitude = Column(Float, nullable=False)
    accuracy_m = Column(Float, nullable=True)
    source = Column(String, nullable=False, default="visit_approved")
    set_by = Column(String, nullable=True)
    set_by_name = Column(String, nullable=True)
    set_at = Column(DateTime(timezone=True), server_default=func.now())
