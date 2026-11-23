"""Double visit (field coaching): a manager spends a day with a rep on pharmacy visits, rates each
visit they did together and sends the rep an end-of-day report the rep signs off.

A session goes active -> ended -> sent -> signed_off. Each joint visit starts with the manager
scanning the rotating QR on the rep's phone (services/coaching_qr.py), which proves they stood
together. The option lists (criteria, strengths, development areas, plan goals) live in
coaching_options so the admin can rename them."""
from core.database import Base
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, UniqueConstraint


class Coaching_sessions(Base):
    __tablename__ = "coaching_sessions"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    manager_user_id = Column(String, nullable=False, index=True)
    manager_rep_id = Column(Integer, nullable=True)
    representative_id = Column(Integer, nullable=False, index=True)
    rep_user_id = Column(String, nullable=False, index=True)
    session_date = Column(String, nullable=False)  # YYYY-MM-DD, Baghdad day
    status = Column(String, nullable=False, default="active")  # active | ended | sent | signed_off
    started_at = Column(DateTime(timezone=True), nullable=True)
    ended_at = Column(DateTime(timezone=True), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    signed_off_at = Column(DateTime(timezone=True), nullable=True)
    brief_json = Column(String, nullable=True)  # the pre-visit brief as it was when the day started
    plan_json = Column(String, nullable=True)  # [{pharmacy_id, pharmacy_name, goal, note}]
    route_time_score = Column(Integer, nullable=True)
    overall_pct = Column(Float, nullable=True)
    strengths_json = Column(String, nullable=True)  # [key, key]
    development_area = Column(String, nullable=True)
    development_note = Column(String, nullable=True)
    rep_comment = Column(String, nullable=True)
    session_secret = Column(String, nullable=False)  # signs the rep's QR codes; only the rep's phone gets it


class Coaching_visits(Base):
    __tablename__ = "coaching_visits"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    session_id = Column(Integer, nullable=False, index=True)
    visit_uuid = Column(String, nullable=False, unique=True, index=True)  # made on the rep's phone
    pharmacy_id = Column(Integer, nullable=False)
    pharmacy_name = Column(String, nullable=True)
    checkin_at = Column(DateTime(timezone=True), nullable=True)
    scanned_at = Column(DateTime(timezone=True), nullable=True)
    rep_lat = Column(Float, nullable=True)
    rep_lng = Column(Float, nullable=True)
    rep_acc = Column(Float, nullable=True)
    mgr_lat = Column(Float, nullable=True)
    mgr_lng = Column(Float, nullable=True)
    mgr_acc = Column(Float, nullable=True)
    distance_m = Column(Float, nullable=True)
    verification = Column(String, nullable=True)  # qr | far | no_gps
    manager_role = Column(String, nullable=True)  # observer | partial | model
    scores_json = Column(String, nullable=True)  # {criterion_key: 1..5}
    note = Column(String, nullable=True)
    rep_activity_log_id = Column(Integer, nullable=True)  # the rep's own pharmacy-visit log
    rated_at = Column(DateTime(timezone=True), nullable=True)


class Coaching_options(Base):
    __tablename__ = "coaching_options"
    __table_args__ = (UniqueConstraint("kind", "key", name="uq_coaching_option"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    kind = Column(String, nullable=False)  # criterion | strength | development | goal
    key = Column(String, nullable=False)
    label = Column(String, nullable=False)
    sort = Column(Integer, nullable=False, default=0)
    active = Column(Boolean, nullable=False, default=True)


MANAGER_ROLES = ("observer", "partial", "model")  # مراقب فقط / تدخل جزئي / نموذج عملي
ROUTE_TIME_KEY = "route_time"
ROUTE_TIME_LABEL = "إدارة الوقت والالتزام بالمسار"

_CRITERIA = [
    ("prep", "التحضير المسبق"),
    ("shelf", "جرد الرف والصلاحيات"),
    ("negotiation", "التفاوض والبيع (البونص والكميات)"),
    ("collection", "تحصيل الديون"),
    ("closing", "الإغلاق بطلبية"),
]
_SKILLS = _CRITERIA + [(ROUTE_TIME_KEY, ROUTE_TIME_LABEL)]

DEFAULT_OPTIONS = (
    [("criterion", k, l) for k, l in _CRITERIA]
    + [("strength", k, l) for k, l in _SKILLS]
    + [("development", k, l) for k, l in _SKILLS]
    + [
        ("goal", "push_product", "دفع مادة"),
        ("goal", "collect_debt", "تحصيل دين"),
        ("goal", "order", "طلبية"),
        ("goal", "other", "أخرى"),
    ]
)
