from core.database import Base
from sqlalchemy import Column, Date, Integer, Text


class CollectionAppointments(Base):
    """The collection appointments taken in one debt follow-up visit (an activity_logs row):
    one or more dates, each optionally tied to some of the customer's invoices. A visit without
    rows here (the older ones) has the single appointment of its activity_logs.collection_date.
    Kept in its own table (created on first use) so activity_logs is untouched."""

    __tablename__ = "collection_appointments"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    log_id = Column(Integer, nullable=False, index=True)
    collection_date = Column(Date, nullable=False)
    invoices = Column(Text, nullable=True)  # JSON list of invoice numbers; empty = the customer's debt as a whole
