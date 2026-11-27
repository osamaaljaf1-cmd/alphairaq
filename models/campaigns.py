"""Campaigns (sales gamification): a manager launches an item, collection or quota campaign with a
goal per rep; reps are ranked by % of their own goal within their league; teams by the mean % of
their members. See services/campaigns.py and docs/superpowers/specs/2026-11-27-campaigns-design.md."""
from core.database import Base
from sqlalchemy import Column, DateTime, Float, Integer, String, Text, UniqueConstraint, func

KINDS = ("item", "collection", "quota")
LEAGUES = ("baghdad", "province")
CAMPAIGN_LEAGUES = ("all",) + LEAGUES


class Campaigns(Base):
    __tablename__ = "campaigns"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    name = Column(String, nullable=False)
    kind = Column(String, nullable=False)  # item | collection | quota
    league = Column(String, nullable=False, default="all")  # all | baghdad | province
    start_date = Column(String, nullable=False)  # YYYY-MM-DD, Baghdad, inclusive
    end_date = Column(String, nullable=False)
    prize = Column(String, nullable=True)
    prize_value = Column(Float, nullable=True)  # quota: the gift value (IQD) that makes one quota
    bonus_pct = Column(Float, nullable=True)  # quota: the bonus % of every line unless the line sets its own
    min_collection_pct = Column(Float, nullable=True)  # gatekeeper (item / quota); NULL = off
    status = Column(String, nullable=False, default="active")  # active | final
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    finalized_at = Column(DateTime(timezone=True), nullable=True)


class Campaign_products(Base):
    __tablename__ = "campaign_products"
    __table_args__ = (UniqueConstraint("campaign_id", "product_id"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    campaign_id = Column(Integer, nullable=False, index=True)
    product_id = Column(Integer, nullable=False)


class Campaign_package_lines(Base):
    """A quota product: every piece sold earns its gift value; an essential product (min_qty set) must
    be in the order at its minimum. Gift values add up; each prize_value of them is one quota."""
    __tablename__ = "campaign_package_lines"
    __table_args__ = (UniqueConstraint("campaign_id", "product_id"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    campaign_id = Column(Integer, nullable=False, index=True)
    product_id = Column(Integer, nullable=False)
    min_qty = Column(Integer, nullable=True)  # set = essential
    bonus_pct = Column(Float, nullable=True)  # NULL = the campaign's bonus %
    gift_value = Column(Float, nullable=False, default=0)  # IQD per piece sold


class Campaign_order_picks(Base):
    """The quota campaign the customer chose for an order (one per order)."""
    __tablename__ = "campaign_order_picks"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    order_id = Column(Integer, nullable=False, unique=True)
    campaign_id = Column(Integer, nullable=False, index=True)
    picked_by = Column(String, nullable=True)
    picked_at = Column(DateTime(timezone=True), server_default=func.now())


class Campaign_goals(Base):
    __tablename__ = "campaign_goals"
    __table_args__ = (UniqueConstraint("campaign_id", "representative_id"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    campaign_id = Column(Integer, nullable=False, index=True)
    representative_id = Column(Integer, nullable=False)
    goal = Column(Float, nullable=False)


class Campaign_rejections(Base):
    """A pharmacy the manager does not count as new for this campaign (duplicate / not new)."""
    __tablename__ = "campaign_rejections"
    __table_args__ = (UniqueConstraint("campaign_id", "pharmacy_id"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    campaign_id = Column(Integer, nullable=False, index=True)
    pharmacy_id = Column(Integer, nullable=False)
    rejected_by = Column(String, nullable=True)
    rejected_at = Column(DateTime(timezone=True), server_default=func.now())


class Campaign_results(Base):
    """The ranking and awards frozen when the manager approves the results."""
    __tablename__ = "campaign_results"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    campaign_id = Column(Integer, nullable=False, unique=True)
    payload = Column(Text, nullable=False)  # JSON
    approved_by = Column(String, nullable=True)
    approved_at = Column(DateTime(timezone=True), server_default=func.now())


class Rep_leagues(Base):
    __tablename__ = "rep_leagues"
    __table_args__ = {"extend_existing": True}

    representative_id = Column(Integer, primary_key=True, autoincrement=False, nullable=False)
    league = Column(String, nullable=False, default="baghdad")  # baghdad | province


class Teams(Base):
    __tablename__ = "teams"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    name = Column(String, nullable=False)


class Team_members(Base):
    __tablename__ = "team_members"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    team_id = Column(Integer, nullable=False, index=True)
    representative_id = Column(Integer, nullable=False, unique=True)  # one team per rep
