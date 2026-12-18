"""Medical samples: who holds what, and how it got there (instruction 7).

The flow the user set (2026-12-18):
* a manager (or the admin) writes a request: these items, these quantities, for this rep this month;
* the print desk (role printing, or the admin) approves it, entering the lot and expiry of what it hands
  over (a line may be split over lots), or refuses it with a reason;
* the rep presses «استلمت» and only then the samples join his stock;
* a doctor call gives samples out of that stock (one lot per row, never more than he holds, never an
  expired lot), the doctor signs on the iPad;
* the rep sends back what is left or expired (the print desk confirms), and a manager records a stock
  count (the difference is an adjustment with a reason).

A rep's stock is never typed in: it is the sum of sample_transactions, which are only ever added
(a submitted call that is unlocked and changed or cancelled gets a reversing row, never an edit).
Postgres repeats that rule with a trigger (services/samples_schema.py)."""
from sqlalchemy import (
    CheckConstraint, Column, Date, DateTime, Float, ForeignKey, Integer, LargeBinary, String, UniqueConstraint,
)

from core.database import Base

REQUEST_STATUSES = ("pending", "approved", "rejected", "received", "cancelled")
RETURN_STATUSES = ("pending", "confirmed", "rejected")
KINDS = ("receive", "dispense", "reverse", "return", "adjust")


def _in(col: str, values: tuple) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


class SampleLots(Base):
    """One lot of one item. Its expiry is fixed when the print desk first hands it out."""
    __tablename__ = "sample_lots"
    __table_args__ = (UniqueConstraint("item_id", "lot_no", name="uq_sample_lots_item_lot"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    item_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    lot_no = Column(String, nullable=False)
    expiry_date = Column(Date, nullable=False)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True)


class SampleRequests(Base):
    __tablename__ = "sample_requests"
    __table_args__ = (CheckConstraint(_in("status", REQUEST_STATUSES), name="ck_sample_requests_status"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    rep_id = Column(Integer, ForeignKey("representatives.id"), nullable=False, index=True)
    rep_user_id = Column(String, nullable=False, index=True)
    month = Column(String, nullable=False, index=True)  # YYYY-MM the samples are for
    status = Column(String, nullable=False, default="pending")
    note = Column(String, nullable=True)
    created_by = Column(String, nullable=False)
    created_by_name = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    decided_by = Column(String, nullable=True)  # the print desk (approve / reject)
    decided_by_name = Column(String, nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    reject_reason = Column(String, nullable=True)
    received_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(String, nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancel_reason = Column(String, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=True)


class SampleRequestLines(Base):
    """What the manager asked for (quantity) and, once approved, what the print desk handed out."""
    __tablename__ = "sample_request_lines"
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_sample_request_lines_qty"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    request_id = Column(Integer, ForeignKey("sample_requests.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity = Column(Integer, nullable=False)


class SampleRequestLots(Base):
    """The print desk's split of an approved line over lots (the sum may be below what was asked)."""
    __tablename__ = "sample_request_lots"
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_sample_request_lots_qty"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    line_id = Column(Integer, ForeignKey("sample_request_lines.id"), nullable=False, index=True)
    lot_id = Column(Integer, ForeignKey("sample_lots.id"), nullable=False)
    quantity = Column(Integer, nullable=False)


class SampleReturns(Base):
    """The rep sends samples back to the print desk; they leave his stock when the desk confirms."""
    __tablename__ = "sample_returns"
    __table_args__ = (CheckConstraint(_in("status", RETURN_STATUSES), name="ck_sample_returns_status"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    rep_id = Column(Integer, ForeignKey("representatives.id"), nullable=False, index=True)
    rep_user_id = Column(String, nullable=False, index=True)
    status = Column(String, nullable=False, default="pending")
    note = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    decided_by = Column(String, nullable=True)
    decided_by_name = Column(String, nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    reject_reason = Column(String, nullable=True)


class SampleReturnLines(Base):
    __tablename__ = "sample_return_lines"
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_sample_return_lines_qty"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    return_id = Column(Integer, ForeignKey("sample_returns.id"), nullable=False, index=True)
    lot_id = Column(Integer, ForeignKey("sample_lots.id"), nullable=False)
    quantity = Column(Integer, nullable=False)


class SampleTransactions(Base):
    """The stock ledger. quantity is signed: + receive / reverse, - dispense / return, ± adjust."""
    __tablename__ = "sample_transactions"
    __table_args__ = (
        CheckConstraint(_in("kind", KINDS), name="ck_sample_transactions_kind"),
        CheckConstraint("quantity <> 0", name="ck_sample_transactions_qty"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    rep_id = Column(Integer, ForeignKey("representatives.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    lot_id = Column(Integer, ForeignKey("sample_lots.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)
    quantity = Column(Integer, nullable=False)
    call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=True, index=True)
    request_id = Column(Integer, ForeignKey("sample_requests.id"), nullable=True)
    return_id = Column(Integer, ForeignKey("sample_returns.id"), nullable=True)
    reason = Column(String, nullable=True)  # an adjustment (stock count) needs one
    by_user_id = Column(String, nullable=True)
    by_name = Column(String, nullable=True)
    at = Column(DateTime(timezone=True), nullable=False)


class CallSignatures(Base):
    """The doctor's signature for the samples of a call (a PNG drawn with a finger on the iPad)."""
    __tablename__ = "call_signatures"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=False, unique=True, index=True)
    image = Column(LargeBinary, nullable=False)
    mime = Column(String, nullable=False, default="image/png")
    signed_at = Column(DateTime(timezone=True), nullable=True)
    lat = Column(Float, nullable=True)
    lng = Column(Float, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True)
