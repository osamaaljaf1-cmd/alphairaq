from core.database import Base
from sqlalchemy import Column, DateTime, Index, Integer, String, Text, func


class AuditLog(Base):
    """Who changed what: one row per created / edited / deleted / status-changed record of the
    tracked tables, written in the same transaction as the change (core/data_guard.py).
    before / after are JSON objects of the changed columns (all columns for a create or a delete)."""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_at", "at"),
        Index("ix_audit_log_table_record", "table_name", "record_id"),
        Index("ix_audit_log_actor", "actor_id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True, nullable=False)
    at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    actor_id = Column(String, nullable=True)  # the login account (user_id); "system" for jobs
    actor_name = Column(String, nullable=True)
    action = Column(String, nullable=False)  # create, update, status, delete, restore, cancel, bulk_update, bulk_delete
    table_name = Column(String, nullable=False)
    record_id = Column(String, nullable=True)
    before = Column(Text, nullable=True)
    after = Column(Text, nullable=True)
    note = Column(Text, nullable=True)
