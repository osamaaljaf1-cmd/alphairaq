"""Cycle Plan: the rep's monthly cycle, weekly plan (one area per day, approved by the manager) and
the customer classification behind it.

Customers are classified Tier (A/B/C, the monthly visit frequency) + Loyalty (CH/LY/SW/AR/TR).
The classification is computed from the data (services/customer_classification.py); a manager can
override it, and that override lives here until he removes it."""
from core.database import Base
from sqlalchemy import Column, DateTime, Float, Integer, String, UniqueConstraint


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
