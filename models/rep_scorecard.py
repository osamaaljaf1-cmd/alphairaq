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
