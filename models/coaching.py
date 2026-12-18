"""Double visit (field coaching): a manager spends a day with a rep on pharmacy visits, rates each
visit they did together and sends the rep an end-of-day report the rep signs off.

A session goes active -> ended -> sent -> signed_off. Each joint visit starts with the manager
scanning the rotating QR on the rep's phone (services/coaching_qr.py), which proves they stood
together. The option lists (criteria, strengths, development areas, plan goals, training topics)
live in coaching_options so the admin can rename them.

Follow-up between days: a new day remembers the rep's last signed day (prev_session_id) and the
manager judges whether its development point was applied. A report may also flag training needs
(coaching_trainings): each stays an open alert for the manager until he marks the training done,
and the next double visit with that rep asks whether the training changed anything."""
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
    prev_session_id = Column(Integer, nullable=True)  # the rep's last signed day when this one started
    prev_plan_compliance = Column(String, nullable=True)  # complied | partial | not_complied
    prev_plan_note = Column(String, nullable=True)
    # pre-coaching setup: why this day, which 1-2 skills to coach, what counts as success
    visit_reason = Column(String, nullable=True)  # coaching_options kind "reason"
    focus_json = Column(String, nullable=True)  # [skill key] - criteria or route_time
    success_measure = Column(String, nullable=True)
    goal_result = Column(String, nullable=True)  # achieved | partial | not_achieved (end of day)
    goal_note = Column(String, nullable=True)
    # what outside the rep's hands hit the weeks after the day (coaching_options kind "external")
    external_factor = Column(String, nullable=True)
    external_note = Column(String, nullable=True)


class Coaching_visits(Base):
    __tablename__ = "coaching_visits"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    session_id = Column(Integer, nullable=False, index=True)
    visit_uuid = Column(String, nullable=False, unique=True, index=True)  # made on the rep's phone
    pharmacy_id = Column(Integer, nullable=False)  # 0 on a doctor visit (doctor_id set)
    pharmacy_name = Column(String, nullable=True)
    doctor_id = Column(Integer, nullable=True)  # a double visit at a doctor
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


class Coaching_trainings(Base):
    """A training need flagged in a report: open -> trained (manager closes it) -> verified (judged
    at the next double visit with the rep)."""
    __tablename__ = "coaching_trainings"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    session_id = Column(Integer, nullable=False, index=True)  # the report that flagged it
    representative_id = Column(Integer, nullable=False, index=True)
    rep_user_id = Column(String, nullable=False)
    manager_user_id = Column(String, nullable=False, index=True)
    topic = Column(String, nullable=False)  # coaching_options kind "training"
    note = Column(String, nullable=True)
    status = Column(String, nullable=False, default="open")  # open | trained | verified
    created_at = Column(DateTime(timezone=True), nullable=True)
    trained_at = Column(DateTime(timezone=True), nullable=True)
    trained_by = Column(String, nullable=True)
    trained_note = Column(String, nullable=True)
    check_session_id = Column(Integer, nullable=True)  # the double visit that judged it
    check_result = Column(String, nullable=True)  # improved | not_complied
    check_note = Column(String, nullable=True)
    checked_at = Column(DateTime(timezone=True), nullable=True)


class Coaching_plan_items(Base):
    """The manager's week plan: which rep (and area) he goes out with on which day. Only the manager
    sees it — the rep learns of a double visit when it starts."""
    __tablename__ = "coaching_plan_items"
    __table_args__ = (UniqueConstraint("manager_user_id", "plan_date", "representative_id", name="uq_coaching_plan_day_rep"),
                      {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    manager_user_id = Column(String, nullable=False, index=True)
    plan_date = Column(String, nullable=False, index=True)  # YYYY-MM-DD, Baghdad day
    representative_id = Column(Integer, nullable=False)
    area_id = Column(Integer, nullable=True)
    note = Column(String, nullable=True)
    visit_reason = Column(String, nullable=True)  # the setup can be prepared ahead with the plan
    focus_json = Column(String, nullable=True)
    success_measure = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True)


class Coaching_settings(Base):
    """Admin-set numbers of the rep evaluation page (see services/coaching_insights.SETTINGS_DEFAULTS)."""
    __tablename__ = "coaching_settings"
    __table_args__ = {"extend_existing": True}

    key = Column(String, primary_key=True)
    value = Column(Float, nullable=True)


class Coaching_options(Base):
    __tablename__ = "coaching_options"
    __table_args__ = (UniqueConstraint("kind", "key", name="uq_coaching_option"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    kind = Column(String, nullable=False)  # criterion | strength | development | goal | training | reason | external
    key = Column(String, nullable=False)
    label = Column(String, nullable=False)
    sort = Column(Integer, nullable=False, default=0)
    active = Column(Boolean, nullable=False, default=True)


MANAGER_ROLES = ("observer", "partial", "model")  # مراقب فقط / تدخل جزئي / نموذج عملي
COMPLIANCE = ("complied", "partial", "not_complied")  # التزم / التزم جزئياً / لم يلتزم
TRAINING_RESULTS = ("improved", "not_complied")  # تم التعديل / لم يلتزم
GOAL_RESULTS = ("achieved", "partial", "not_achieved")  # تحقق / تحقق جزئياً / لم يتحقق
ROUTE_TIME_KEY = "route_time"
ROUTE_TIME_LABEL = "إدارة الوقت والالتزام بالمسار"

_CRITERIA = [
    ("prep", "التحضير المسبق"),
    ("opening", "الافتتاح"),
    ("product_knowledge", "المعرفة العلمية بالمادة"),
    ("objections", "الرد على الاعتراضات"),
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
        ("training", "negotiation_skill", "طريقة التفاوض"),
        ("training", "presentation", "طريقة العرض"),
        ("training", "product_competitors", "معلومات الآيتم والمنافسين"),
        ("reason", "low_target", "تاركت منخفض"),
        ("reason", "dev_followup", "متابعة خطة تطوير"),
        ("reason", "training_followup", "متابعة تدريب"),
        ("reason", "new_rep", "مندوب جديد"),
        ("reason", "other", "أخرى"),
        ("external", "market", "منافس أو ظروف سوق"),
        ("external", "stock_out", "انقطاع أو نقص البضاعة"),
        ("external", "other", "أخرى"),
    ]
)
