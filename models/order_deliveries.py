from core.database import Base
from sqlalchemy import Column, DateTime, Float, Integer, String, Text, func
from sqlalchemy.orm import deferred


class OrderDeliveries(Base):
    """How an order ended at the customer's door, written by the delivery person: either
    delivered (photo of the receipt after the customer's stamp, plus notes) or refused by the
    customer (reason, notes, optional photo). Kept in its own table, created on first use."""

    __tablename__ = "order_deliveries"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    order_id = Column(Integer, nullable=False, unique=True, index=True)
    pharmacy_id = Column(Integer, nullable=True, index=True)
    representative_id = Column(Integer, nullable=True)
    outcome = Column(String, nullable=False)  # delivered | refused
    reason = Column(String, nullable=True)  # why the customer refused
    notes = Column(Text, nullable=True)
    # the receipt photo (data URL, compressed by the app). Deferred: a few hundred KB each, so it is
    # read only where asked for (undefer) — whole-row reads of it used up Neon's network transfer
    photo = deferred(Column(Text, nullable=True))
    thumb = Column(Text, nullable=True)  # a small version for lists
    order_amount = Column(Float, nullable=True)
    recorded_by = Column(String, nullable=False)  # user id
    recorded_by_name = Column(String, nullable=True)
    recorded_at = Column(DateTime(timezone=True), server_default=func.now())


class OrderEvents(Base):
    """A notification for one user about an order (the customer refused it, it was delivered)."""

    __tablename__ = "order_events"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    target_user_id = Column(String, nullable=False, index=True)
    kind = Column(String, nullable=False)  # order_refused | order_delivered
    order_id = Column(Integer, nullable=False, index=True)
    pharmacy_id = Column(Integer, nullable=True)
    pharmacy_name = Column(String, nullable=True)
    message = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    read_at = Column(DateTime(timezone=True), nullable=True)


class DeliveryInvoices(Base):
    """The Phenix invoice number written on the receipt photo of a delivered order, so a rep finds the
    photo of an invoice by its number (read from the photo on the phone and confirmed by the delivery
    person, or added later). Its own table: the existing deliveries table is not migrated."""

    __tablename__ = "delivery_invoices"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    order_id = Column(Integer, nullable=False, unique=True, index=True)
    pharmacy_id = Column(Integer, nullable=True, index=True)
    invoice_number = Column(String, nullable=False, index=True)
    source = Column(String, nullable=True)  # ocr | matched | manual
    set_by = Column(String, nullable=True)
    set_by_name = Column(String, nullable=True)
    set_at = Column(DateTime(timezone=True), server_default=func.now())
