"""Cycle Plan: the rep's monthly cycle, weekly plan (one area per day, approved by the manager) and
the customer classification behind it.

Customers are classified Tier (A/B/C, the monthly visit frequency) + Loyalty (CH/LY/SW/AR/TR).
The classification is computed from the data (services/customer_classification.py); a manager can
override it, and that override lives here until he removes it."""
from core.database import Base
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, UniqueConstraint


class Customer_classifications(Base):
    """A manager's override of a customer's computed classification (either part may be left as computed)."""
    __tablename__ = "customer_classifications"
    __table_args__ = (UniqueConstraint("kind", "customer_id", name="uq_customer_classification"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    kind = Column(String, nullable=False)  # pharmacy | doctor
    customer_id = Column(Integer, nullable=False, index=True)
    tier = Column(String, nullable=True)  # A | B | C
    loyalty = Column(String, nullable=True)  # CH | LY | SW | AR | TR
    set_by = Column(String, nullable=True)
    set_at = Column(DateTime(timezone=True), nullable=True)


class Cycle_weeks(Base):
    """A rep's plan for one work week (Saturday to Thursday): draft -> submitted -> approved, or
    rejected back to the rep with the manager's note."""
    __tablename__ = "cycle_weeks"
    __table_args__ = (UniqueConstraint("representative_id", "week_start", name="uq_cycle_week"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    representative_id = Column(Integer, nullable=False, index=True)
    rep_user_id = Column(String, nullable=False)
    week_start = Column(String, nullable=False)  # YYYY-MM-DD, a Saturday
    status = Column(String, nullable=False, default="draft")  # draft | submitted | approved | rejected
    submitted_at = Column(DateTime(timezone=True), nullable=True)
    decided_by = Column(String, nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    manager_note = Column(String, nullable=True)


class Cycle_week_days(Base):
    __tablename__ = "cycle_week_days"
    __table_args__ = (UniqueConstraint("week_id", "plan_date", name="uq_cycle_week_day"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    week_id = Column(Integer, nullable=False, index=True)
    plan_date = Column(String, nullable=False)  # YYYY-MM-DD
    area_id = Column(Integer, nullable=False)
    note = Column(String, nullable=True)
    # a rep who works two shifts (Rep_shift_splits): area_id is the morning's, this the evening's
    # (empty = the morning's)
    evening_area_id = Column(Integer, nullable=True)
    # unused (an earlier per-day split; the column stays in the database)
    shift_split = Column(String, nullable=True)


class Cycle_days(Base):
    """A rep's work day: when he started it. Calls added after the start are unplanned (زيارة طارئة).
    A day he never started starts with his first visit logged that day."""
    __tablename__ = "cycle_days"
    __table_args__ = (UniqueConstraint("representative_id", "plan_date", name="uq_cycle_day"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    representative_id = Column(Integer, nullable=False, index=True)
    plan_date = Column(String, nullable=False)  # YYYY-MM-DD
    started_at = Column(DateTime(timezone=True), nullable=True)


class Cycle_day_items(Base):
    """One call of a rep's daily call plan: a pharmacy (sales plan) or a doctor (medical plan).

    Done is not stored: it is read from the rep's visit logs / payments of that day. What the plan
    said about the customer when it was added (why, how much to collect, its class) is kept here."""
    __tablename__ = "cycle_day_items"
    __table_args__ = (UniqueConstraint("representative_id", "plan_date", "kind", "customer_id", name="uq_cycle_day_item"),
                      {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    representative_id = Column(Integer, nullable=False, index=True)
    plan_date = Column(String, nullable=False, index=True)  # YYYY-MM-DD
    kind = Column(String, nullable=False)  # pharmacy | doctor
    customer_id = Column(Integer, nullable=False)
    shift = Column(String, nullable=False, default="day")  # day (sales) | morning | evening (medical)
    reason = Column(String, nullable=False, default="manual")  # see services/cycle_day.REASONS
    tags = Column(String, nullable=True)  # comma separated: every reason that applied
    code = Column(String, nullable=True)  # Tier-Loyalty when added
    amount = Column(Float, nullable=True)  # to collect (IQD)
    appointment_date = Column(String, nullable=True)
    need_by = Column(String, nullable=True)
    planned = Column(Boolean, nullable=False, default=True)  # False = added after the day started
    backup = Column(Boolean, nullable=False, default=False)  # a reserve call (احتياط), if a main one falls through
    status = Column(String, nullable=False, default="open")  # open | skipped | postponed
    postponed_to = Column(String, nullable=True)
    note = Column(String, nullable=True)
    sort_order = Column(Integer, nullable=False, default=0)
    added_by = Column(String, nullable=True)
    added_at = Column(DateTime(timezone=True), nullable=True)


class Rep_daily_targets(Base):
    """How many calls a rep's day should hold (the model day report), set in the rep's profile.
    Without a row the admin's default (cycle settings daily_visits) applies."""
    __tablename__ = "rep_daily_targets"
    __table_args__ = {"extend_existing": True}

    representative_id = Column(Integer, primary_key=True)
    daily_visits = Column(Integer, nullable=False)
    set_by = Column(String, nullable=True)
    set_at = Column(DateTime(timezone=True), nullable=True)


class Rep_shift_splits(Base):
    """A sales rep who works two shifts a day, morning and evening, each with its number of calls
    (their sum is his day) and optionally its kind of customer, e.g. warehouses in the morning and
    pharmacies in the evening. Ticked by the manager in the rep's profile; each day of the weekly
    plan then gets a morning area and an evening area. The *_area_id columns are unused."""
    __tablename__ = "rep_shift_splits"
    __table_args__ = {"extend_existing": True}

    representative_id = Column(Integer, primary_key=True)
    morning_type = Column(String, nullable=False)  # warehouse | pharmacy | pos | all
    morning_area_id = Column(Integer, nullable=True)
    morning_visits = Column(Integer, nullable=False)
    evening_type = Column(String, nullable=False)
    evening_area_id = Column(Integer, nullable=True)
    evening_visits = Column(Integer, nullable=False)
    set_by = Column(String, nullable=True)
    set_at = Column(DateTime(timezone=True), nullable=True)


class Customer_types(Base):
    """A manager's correction of a customer's type; otherwise it is read from the name's first word
    (صيدلية -> pharmacy, مذخر -> warehouse, anything else -> point of sale)."""
    __tablename__ = "customer_types"
    __table_args__ = {"extend_existing": True}

    pharmacy_id = Column(Integer, primary_key=True)
    customer_type = Column(String, nullable=False)  # pharmacy | warehouse | pos
    set_by = Column(String, nullable=True)
    set_at = Column(DateTime(timezone=True), nullable=True)


class Doctor_pharmacy_links(Base):
    """Pharmacies a doctor works with (prescriptions go there), added by the medical rep or the
    manager. Pharmacies of the doctor's agreements count as linked too, without a row here."""
    __tablename__ = "doctor_pharmacy_links"
    __table_args__ = (UniqueConstraint("doctor_id", "pharmacy_id", name="uq_doctor_pharmacy_link"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    doctor_id = Column(Integer, nullable=False, index=True)
    pharmacy_id = Column(Integer, nullable=False, index=True)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True)


class Cycle_settings(Base):
    """Admin-set numbers of the Cycle Plan (see services/cycle_plan.SETTINGS_DEFAULTS)."""
    __tablename__ = "cycle_settings"
    __table_args__ = {"extend_existing": True}

    key = Column(String, primary_key=True)
    value = Column(Float, nullable=True)


TIERS = ("A", "B", "C")
LOYALTY = ("CH", "LY", "SW", "AR", "TR")
LOYALTY_LEVEL = {"CH": "L1", "LY": "L2", "SW": "L3", "AR": "L4", "TR": "L5"}
CUSTOMER_TYPES = ("pharmacy", "warehouse", "pos")
DAILY_VISITS_RANGE = (15, 25)
REP_ROLES = ("rep", "sales", "scientific")  # rep / sales rep = sales plan, scientific = medical rep (doctors)


def plan_kind(rep_role: str) -> str:
    return "medical" if rep_role == "scientific" else "sales"


def type_from_name(name: str) -> str:
    first = (name or "").strip().split(" ")[0] if name else ""
    if first.startswith("صيدل"):
        return "pharmacy"
    if first.startswith("مذخر"):
        return "warehouse"
    return "pos"
