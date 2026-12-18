"""Doctor calls, Veeva style: one call (doctor_calls) with what happened in it (products shown,
objections, samples) and the next call's objective, plus the doctor's extra data.

Every choice is stored as a fixed English code (services/doctor_calls.LABELS has what is shown).
Nothing here is ever deleted: a call is cancelled with a reason, a submitted call is frozen until a
manager unlocks it (call_audit_log), and Postgres triggers repeat those rules
(services/doctor_calls_schema.py)."""
from sqlalchemy import (
    Boolean, CheckConstraint, Column, Date, DateTime, Float, ForeignKey, Integer, SmallInteger, String, UniqueConstraint,
)

from core.database import Base

STATUSES = ("planned", "saved", "submitted", "cancelled")
CALL_TYPES = ("visit_only", "detailing", "detailing_samples")
REACTIONS = ("positive", "neutral", "negative")
COMMITMENTS = ("will_prescribe", "will_try", "undecided", "refuses")
OBJECTIVE_STATUSES = ("open", "done", "dropped")
AUDIT_ACTIONS = ("submit", "unlock", "cancel", "edit")
WORKPLACES = ("clinic", "hospital")
FLAGS = ("outside_radius", "under_10_min", "late", "weak_gps")
PURPOSES = ("new_visit", "follow_up", "deal", "needs_support")  # the rep picks one (same codes as the old visit form)


def _in(col: str, values: tuple) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


class DoctorProfiles(Base):
    """What a doctor has on top of `doctors`. Specialty and the responsible rep stay on doctors, the
    class A/B/C on customer_classifications and the location on doctor_locations (one place each)."""
    __tablename__ = "doctor_profiles"
    __table_args__ = (CheckConstraint(_in("workplace_type", WORKPLACES), name="ck_doctor_profiles_workplace"),
                      {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    doctor_id = Column(Integer, ForeignKey("doctors.id"), nullable=False, unique=True)
    workplace_type = Column(String, nullable=True)  # clinic | hospital
    workplace_name = Column(String, nullable=True)
    availability = Column(String, nullable=True)  # JSON [{"day": "sat", "from": "16:00", "to": "20:00"}]
    updated_by = Column(String, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=True)


class DoctorPharmacies(Base):
    """The nearby pharmacies a doctor prescribes to (replaces doctor_pharmacy_links). Removing one
    keeps the row (deleted_at)."""
    __tablename__ = "doctor_pharmacies"
    __table_args__ = (UniqueConstraint("doctor_id", "pharmacy_id", name="uq_doctor_pharmacy"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    doctor_id = Column(Integer, ForeignKey("doctors.id"), nullable=False, index=True)
    pharmacy_id = Column(Integer, ForeignKey("pharmacies.id"), nullable=False, index=True)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    deleted_by = Column(String, nullable=True)


class DoctorCalls(Base):
    __tablename__ = "doctor_calls"
    __table_args__ = (
        CheckConstraint(_in("status", STATUSES), name="ck_doctor_calls_status"),
        CheckConstraint(_in("call_type", CALL_TYPES), name="ck_doctor_calls_type"),
        CheckConstraint("status <> 'cancelled' OR cancel_reason IS NOT NULL", name="ck_doctor_calls_cancel_reason"),
        CheckConstraint(_in("visit_purpose", PURPOSES), name="ck_doctor_calls_purpose"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    client_uuid = Column(String, nullable=False, unique=True)  # made on the iPad: a resend never duplicates
    rep_id = Column(Integer, ForeignKey("representatives.id"), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)  # the rep's login (the scope rules use it)
    doctor_id = Column(Integer, ForeignKey("doctors.id"), nullable=False, index=True)
    status = Column(String, nullable=False, default="planned")
    call_type = Column(String, nullable=True)  # computed by the server
    planned_date = Column(Date, nullable=False, index=True)  # the call's day (Baghdad)
    call_started_at = Column(DateTime(timezone=True), nullable=True)
    check_in_lat = Column(Float, nullable=True)
    check_in_lng = Column(Float, nullable=True)
    check_in_accuracy_m = Column(Float, nullable=True)
    check_in_at = Column(DateTime(timezone=True), nullable=True)
    submit_lat = Column(Float, nullable=True)
    submit_lng = Column(Float, nullable=True)
    submit_at = Column(DateTime(timezone=True), nullable=True)
    submitted_at = Column(DateTime(timezone=True), nullable=True)
    first_submitted_at = Column(DateTime(timezone=True), nullable=True)  # set once, never changes
    distance_to_doctor_m = Column(Float, nullable=True)
    manager_id = Column(Integer, ForeignKey("representatives.id"), nullable=True)  # joint call
    notes = Column(String, nullable=True)
    visit_purpose = Column(String, nullable=True)  # PURPOSES; required on submit
    pharmacy_id = Column(Integer, ForeignKey("pharmacies.id"), nullable=True)  # optional: one of the doctor's pharmacies
    pharmacy_name = Column(String, nullable=True)  # that pharmacy's name, or one typed by hand
    is_late = Column(Boolean, nullable=False, default=False)
    flags = Column(String, nullable=True)  # comma list of FLAGS
    late_approved_by = Column(String, nullable=True)
    late_approved_at = Column(DateTime(timezone=True), nullable=True)
    cancel_reason = Column(String, nullable=True)
    cycle_day_item_id = Column(Integer, nullable=True)
    activity_log_id = Column(Integer, nullable=True, unique=True)  # its row in activity_logs (reports)
    source = Column(String, nullable=False, default="app")  # app | legacy
    created_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=True)


class CallProducts(Base):
    __tablename__ = "call_products"
    __table_args__ = (
        UniqueConstraint("call_id", "item_id", name="uq_call_product"),
        UniqueConstraint("call_id", "sort_order", name="uq_call_product_order"),
        CheckConstraint("sort_order BETWEEN 1 AND 3", name="ck_call_products_order"),
        CheckConstraint(_in("reaction", REACTIONS), name="ck_call_products_reaction"),
        CheckConstraint(_in("commitment", COMMITMENTS), name="ck_call_products_commitment"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    sort_order = Column(SmallInteger, nullable=False)
    reaction = Column(String, nullable=True)
    commitment = Column(String, nullable=True)


class ObjectionCodes(Base):
    __tablename__ = "objection_codes"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    code = Column(String, nullable=False, unique=True)  # fixed
    name = Column(String, nullable=False)  # English, the manager edits it
    item_id = Column(Integer, ForeignKey("products.id"), nullable=True)  # NULL = every product
    active = Column(Boolean, nullable=False, default=True)
    sort = Column(Integer, nullable=False, default=0)


class CallObjections(Base):
    __tablename__ = "call_objections"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("products.id"), nullable=True)
    objection_code_id = Column(Integer, ForeignKey("objection_codes.id"), nullable=False)
    note = Column(String, nullable=True)
    slide_id = Column(Integer, nullable=True)  # material_slides.id on screen when the doctor objected (CLM)


class CallSamples(Base):
    __tablename__ = "call_samples"
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_call_samples_qty"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    lot_no = Column(String, nullable=True)
    quantity = Column(Integer, nullable=False)
    lot_id = Column(Integer, nullable=True)  # sample_lots.id: the lot out of the rep's stock (instruction 7)


class CallObjectives(Base):
    __tablename__ = "call_objectives"
    __table_args__ = (CheckConstraint(_in("status", OBJECTIVE_STATUSES), name="ck_call_objectives_status"),
                      {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    doctor_id = Column(Integer, ForeignKey("doctors.id"), nullable=False, index=True)
    rep_id = Column(Integer, ForeignKey("representatives.id"), nullable=False)
    item_id = Column(Integer, ForeignKey("products.id"), nullable=True)
    text = Column(String, nullable=False)
    due_date = Column(Date, nullable=False)
    status = Column(String, nullable=False, default="open")
    created_in_call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=True)
    completed_in_call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=True)


class CallAuditLog(Base):
    __tablename__ = "call_audit_log"
    __table_args__ = (CheckConstraint(_in("action", AUDIT_ACTIONS), name="ck_call_audit_action"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=False, index=True)
    action = Column(String, nullable=False)
    user_id = Column(String, nullable=False)
    user_name = Column(String, nullable=True)
    at = Column(DateTime(timezone=True), nullable=False)
    reason = Column(String, nullable=True)
    details = Column(String, nullable=True)  # JSON
