from core.database import Base
from sqlalchemy import Column, DateTime, Integer, String, func


class PharmacyNameAliases(Base):
    """A name a pharmacy had before it was renamed (or the name of a duplicate merged into it). The
    accounting program (Phenix) may still send the old spelling: the debt sync reads it as this
    pharmacy, and the name cannot be given to another customer. See services/customer_link.py."""

    __tablename__ = "pharmacy_name_aliases"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    pharmacy_id = Column(Integer, nullable=False, index=True)
    alias = Column(String, nullable=False)  # as it was written
    alias_key = Column(String, nullable=False, unique=True, index=True)  # services.customer_names.normalize_name
    reason = Column(String, nullable=True)  # rename | merge
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
