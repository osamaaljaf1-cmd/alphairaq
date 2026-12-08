"""When and by whom a return was approved or rejected. Approved = the printing user entered it in Phenix:
the Phenix sync keeps an app-side deduction of a return that is not approved yet, protects a just-approved
one for one sync, then trusts the program (services/debt_sync.pending_collections). Created on first use."""
from core.database import Base
from sqlalchemy import Column, DateTime, Integer, String, func


class ReturnApprovals(Base):
    __tablename__ = "return_approvals"
    __table_args__ = {"extend_existing": True}

    return_id = Column(Integer, primary_key=True)
    status = Column(String, nullable=False)  # approved | rejected
    decided_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    decided_by = Column(String, nullable=True)
