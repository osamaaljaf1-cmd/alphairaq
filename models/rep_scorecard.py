"""Rep scorecard (spec docs/superpowers/specs/2026-12-02-rep-scorecard-design.md): frozen monthly
cards, company settings, per-rep overrides with their change log, and each area's difficulty.
Created on first use (services/rep_scorecard.ensure_tables)."""
from core.database import Base
from sqlalchemy import Column, DateTime, Float, Integer, String, Text, UniqueConstraint, func


class RepScorecards(Base):
    """One closed month of one rep: never recomputed once written."""
    __tablename__ = "rep_scorecards"
    __table_args__ = (UniqueConstraint("representative_id", "month", name="uq_rep_scorecard_month"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, autoincrement=True)
    representative_id = Column(Integer, nullable=False, index=True)
    month = Column(String, nullable=False, index=True)  # YYYY-MM
    total = Column(Float, nullable=True)
    status = Column(String, nullable=False)  # green | yellow | red | insufficient | excluded
    card_json = Column(Text, nullable=False)
    settings_json = Column(Text, nullable=False)  # the rep's effective settings used
    computed_at = Column(DateTime(timezone=True), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RepScorecardSettings(Base):
    __tablename__ = "rep_scorecard_settings"
    __table_args__ = {"extend_existing": True}

    key = Column(String, primary_key=True)
    value = Column(String, nullable=False)


class RepScorecardOverrides(Base):
    __tablename__ = "rep_scorecard_overrides"
    __table_args__ = (UniqueConstraint("representative_id", "key", name="uq_rep_scorecard_override"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, autoincrement=True)
    representative_id = Column(Integer, nullable=False, index=True)
    key = Column(String, nullable=False)
    value = Column(String, nullable=False)
    set_by = Column(String, nullable=True)
    set_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RepScorecardSettingLog(Base):
    __tablename__ = "rep_scorecard_setting_log"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, autoincrement=True)
    representative_id = Column(Integer, nullable=True, index=True)  # None = the company settings
    key = Column(String, nullable=False)
    old = Column(String, nullable=True)
    new = Column(String, nullable=True)
    user_id = Column(String, nullable=True)
    user_name = Column(String, nullable=True)
    at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AreaDifficulty(Base):
    __tablename__ = "area_difficulty"
    __table_args__ = {"extend_existing": True}

    area_id = Column(Integer, primary_key=True)
    level = Column(String, nullable=False)  # mature | developing | emerging
    set_by = Column(String, nullable=True)
    set_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RepPips(Base):
    """A performance improvement plan. Starts as a draft made from closed months; only a manager or
    the admin activates it. Created on first use (services/rep_pip.ensure_tables)."""
    __tablename__ = "rep_pips"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, autoincrement=True)
    representative_id = Column(Integer, nullable=False, index=True)
    status = Column(String, nullable=False)  # draft | active | passed | failed | cancelled
    trigger_json = Column(Text, nullable=False)  # {"rule", "months", "values"}
    goals_json = Column(Text, nullable=False)  # {"min_total", "min_target", "notes"}
    started_on = Column(String, nullable=True)
    ends_on = Column(String, nullable=True)
    manager_signed_at = Column(DateTime(timezone=True), nullable=True)
    manager_signed_by = Column(String, nullable=True)
    rep_signed_at = Column(DateTime(timezone=True), nullable=True)
    result_note = Column(Text, nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    closed_by = Column(String, nullable=True)  # who closed or cancelled it
    # the decision as evidence: {"result", "numbers": {"total", "target", "status"}, "suggestion", "decided_on", "note"}
    result_json = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RepPipCheckpoints(Base):
    __tablename__ = "rep_pip_checkpoints"
    __table_args__ = (UniqueConstraint("pip_id", "week", name="uq_rep_pip_checkpoint"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, autoincrement=True)
    pip_id = Column(Integer, nullable=False, index=True)
    week = Column(Integer, nullable=False)
    due_on = Column(String, nullable=False)
    note = Column(Text, nullable=True)
    numbers_json = Column(Text, nullable=True)  # {"total", "status", "target"} frozen when the note was written
    checked_at = Column(DateTime(timezone=True), nullable=True)
    checked_by = Column(String, nullable=True)
    rep_ack_at = Column(DateTime(timezone=True), nullable=True)
