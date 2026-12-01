"""Smart reports: the alerts the program raises from the data, their settings, and the job runs.

One row per situation (``key`` = kind + subject + product), refreshed by each run of the job and
closed when the situation no longer holds; see services/report_engine.py."""
from sqlalchemy import Column, DateTime, Float, Integer, String, Text

from core.database import Base


class SmartAlerts(Base):
    __tablename__ = "smart_alerts"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    key = Column(String, nullable=False, unique=True, index=True)
    kind = Column(String, nullable=False, index=True)
    severity = Column(String, nullable=False)  # critical | warning | positive
    subject_type = Column(String, nullable=False)  # pharmacy | doctor | area
    subject_id = Column(Integer, nullable=False, index=True)
    product_id = Column(Integer, nullable=True)
    area_id = Column(Integer, nullable=True, index=True)
    rep_id = Column(Integer, nullable=True, index=True)  # the owning rep (scope, task default)
    reading = Column(Text, nullable=False)
    suggestion = Column(Text, nullable=True)
    data = Column(Text, nullable=True)  # JSON: the numbers behind it
    amount = Column(Float, nullable=True)  # what is at stake, for ordering
    status = Column(String, nullable=False, default="open", index=True)  # open | tasked | closed
    first_seen = Column(DateTime(timezone=True), nullable=False)
    last_seen = Column(DateTime(timezone=True), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    closed_reason = Column(String, nullable=True)  # resolved | task_done
    task_item_id = Column(Integer, nullable=True)
    task_date = Column(String, nullable=True)  # YYYY-MM-DD


class ReportSettings(Base):
    __tablename__ = "report_settings"
    __table_args__ = {"extend_existing": True}

    key = Column(String, primary_key=True)
    value = Column(Float, nullable=True)


class ReportJobRuns(Base):
    __tablename__ = "report_job_runs"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    counts = Column(Text, nullable=True)
    error = Column(Text, nullable=True)


class OrderAppointments(Base):
    """«موعد الطلبية»: a pharmacy told the rep to come back on a date for its order (pharmacy visit)."""
    __tablename__ = "order_appointments"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    log_id = Column(Integer, nullable=True, index=True)
    pharmacy_id = Column(Integer, nullable=False, index=True)
    rep_id = Column(Integer, nullable=True)
    user_id = Column(String, nullable=True)
    order_date = Column(String, nullable=False)  # YYYY-MM-DD
    created_at = Column(DateTime(timezone=True), nullable=False)
