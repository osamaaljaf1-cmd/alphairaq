"""Rules of a doctor call (routers/doctor_calls.py). The database repeats the hard ones
(services/doctor_calls_schema.py); everything here runs first, with a clear Arabic message.

* No call in the future; a call is submitted the same day, up to `call_late_days` after it is
  marked late, after that a manager approves first.
* A month's calls lock on day `call_month_lock_day` of the next month: nothing changes after.
* Submit needs a product, the next call's objective with its date, and positive sample counts.
  Then: the doctor's open objective is done, the new one goes into the daily plan on its date,
  the flags are computed, and one activity_logs row (type doctor_visit) carries the call into the
  dashboard, reports, scorecard, map and visit checks.
* A submitted call changes only through a manager's unlock (reason in call_audit_log)."""
import json
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, List, Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.cycle import Cycle_day_items, Cycle_settings
from models.doctor_calls import CallAuditLog, CallObjectives, CallProducts, CallSamples, DoctorCalls
from services.coaching_brief import BAGHDAD

LABELS = {
    "status": {"planned": "Planned", "saved": "Saved", "submitted": "Submitted", "cancelled": "Cancelled"},
    "call_type": {"visit_only": "Visit Only", "detailing": "Detailing", "detailing_samples": "Detailing + Samples"},
    "workplace_type": {"clinic": "Clinic", "hospital": "Hospital"},
    "reaction": {"positive": "Positive", "neutral": "Neutral", "negative": "Negative"},
    "commitment": {"will_prescribe": "Will Prescribe", "will_try": "Will Try", "undecided": "Undecided", "refuses": "Refuses"},
    "objective_status": {"open": "Open", "done": "Done", "dropped": "Dropped"},
    "location": {"within": "Within {r} m", "outside": "Outside {r} m", "no_gps": "No GPS"},
    "flags": {"outside_radius": "Outside {r} m", "under_10_min": "Visits Under {g} Min Apart",
              "late": "Late Submission", "weak_gps": "Weak GPS Accuracy"},
    "audit_action": {"submit": "Submitted", "unlock": "Unlocked", "cancel": "Cancelled", "edit": "Edited"},
    "visit_purpose": {"new_visit": "New Visit", "follow_up": "Follow-up", "deal": "Deal", "needs_support": "Needs Support"},
}
CLOCK_SKEW = timedelta(minutes=5)  # an iPad clock may run this much ahead of the server

SETTINGS_DEFAULTS = {
    "call_radius_m": 50.0,  # farther from the clinic -> flagged for review (never blocked)
    "call_min_gap_min": 10.0,  # two calls of a rep closer than this -> flagged
    "call_weak_gps_m": 100.0,  # check-in accuracy worse than this -> flagged
    "call_late_days": 2.0,  # submit after the call day: late; after this many days: a manager approves first
    "call_month_lock_day": 3.0,  # a month's calls lock on this day of the next month
}
SETTINGS_RANGES = {
    "call_radius_m": (10, 1000), "call_min_gap_min": (1, 120), "call_weak_gps_m": (10, 1000),
    "call_late_days": (0, 14), "call_month_lock_day": (1, 28),
}
MAX_PRODUCTS = 3
MIN_SLIDE_SEC = 2  # a slide shown this long (or with a reaction) counts as shown (CLM)
OBJECTIVE_REASON = "objective"  # cycle_day_items.reason of a call objective


def today() -> date:
    return datetime.now(timezone.utc).astimezone(BAGHDAD).date()


def now() -> datetime:
    return datetime.now(timezone.utc)


async def get_settings(db: AsyncSession) -> dict:
    out = dict(SETTINGS_DEFAULTS)
    rows = await db.execute(select(Cycle_settings.key, Cycle_settings.value).where(Cycle_settings.key.in_(list(out))))
    for key, value in rows.all():
        if value is not None:
            out[key] = float(value)
    return out


def month_lock_date(day: date, settings: dict) -> date:
    first_next = (day.replace(day=1) + timedelta(days=32)).replace(day=1)
    return first_next.replace(day=int(settings["call_month_lock_day"]))


def require_open_month(call_day: date, settings: dict) -> None:
    if today() >= month_lock_date(call_day, settings):
        raise HTTPException(status_code=409, detail=f"زيارات شهر {call_day.month}/{call_day.year} انقفلت، ما تتعدل")


def require_not_future(call_day: date) -> None:
    if call_day > today():
        raise HTTPException(status_code=422, detail="ما تنحفظ زيارة بتاريخ مستقبلي")


def require_editable(call: DoctorCalls) -> None:
    if call.status == "submitted":
        raise HTTPException(status_code=409, detail="الزيارة مرسلة ومقفولة. المدير بس يگدر يفتحها")
    if call.status == "cancelled":
        raise HTTPException(status_code=409, detail="الزيارة ملغاة")


def call_type(n_products: int, n_samples: int) -> str:
    if not n_products:
        return "visit_only"
    return "detailing_samples" if n_samples else "detailing"


def local_date(ts: datetime) -> date:
    return ts.astimezone(BAGHDAD).date()


def client_time(at: Optional[datetime], call_day: date, not_before: Optional[datetime] = None) -> datetime:
    """The moment the rep pressed the button on the iPad (it may reach the server later, from the
    offline queue). Never in the future, never before the call's day (or an earlier step). None: now."""
    if at is None:
        return now()
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    if at > now() + CLOCK_SKEW:
        raise HTTPException(status_code=422, detail="وقت الجهاز متقدم على وقت السيرفر، صحح ساعة الآيباد")
    if not_before is not None and not_before.tzinfo is None:  # SQLite hands it back without a zone
        not_before = not_before.replace(tzinfo=timezone.utc)
    if local_date(at) < call_day or (not_before is not None and at < not_before):
        raise HTTPException(status_code=422, detail="وقت الضغط قبل يوم الزيارة أو قبل الخطوة السابقة")
    return min(at, now()).astimezone(timezone.utc)


def late_state(call_day: date, settings: dict, approved: bool, on: Optional[date] = None) -> bool:
    """True when the submit is late; 409 when it is too late without a manager's approval. `on` is
    the day the rep pressed Submit (an offline submit counts from then, not from its arrival)."""
    days = ((on or today()) - call_day).days
    if days > int(settings["call_late_days"]) and not approved:
        raise HTTPException(status_code=409, detail=f"مرت أكثر من {int(settings['call_late_days'])} يوم على الزيارة، "
                                                    "الإرسال يحتاج موافقة المدير")
    return days > 0


async def compute_flags(db: AsyncSession, call: DoctorCalls, settings: dict) -> List[str]:
    flags = []
    if call.distance_to_doctor_m is not None and call.distance_to_doctor_m > settings["call_radius_m"]:
        flags.append("outside_radius")
    if call.check_in_at is not None:
        gap = timedelta(minutes=settings["call_min_gap_min"])
        near = (await db.execute(select(DoctorCalls.id).where(
            DoctorCalls.rep_id == call.rep_id, DoctorCalls.id != call.id, DoctorCalls.status != "cancelled",
            DoctorCalls.check_in_at > call.check_in_at - gap, DoctorCalls.check_in_at < call.check_in_at + gap,
        ).limit(1))).first()
        if near:
            flags.append("under_10_min")
    if call.is_late:
        flags.append("late")
    if call.check_in_accuracy_m is not None and call.check_in_accuracy_m > settings["call_weak_gps_m"]:
        flags.append("weak_gps")
    return flags


async def audit(db: AsyncSession, call_id: int, action: str, user_id: str, user_name: Optional[str],
                reason: Optional[str] = None, details: Optional[dict] = None) -> None:
    db.add(CallAuditLog(call_id=call_id, action=action, user_id=str(user_id), user_name=user_name, at=now(),
                        reason=reason, details=json.dumps(details, ensure_ascii=False, default=str) if details else None))


async def parts(db: AsyncSession, call_id: int) -> tuple:
    products = (await db.execute(select(CallProducts).where(CallProducts.call_id == call_id).order_by(CallProducts.sort_order))).scalars().all()
    samples = (await db.execute(select(CallSamples).where(CallSamples.call_id == call_id))).scalars().all()
    objective = (await db.execute(select(CallObjectives).where(CallObjectives.created_in_call_id == call_id))).scalars().first()
    return products, samples, objective


def require_submittable(products: list, samples: list, objective: Optional[CallObjectives]) -> None:
    if not products:
        raise HTTPException(status_code=422, detail="لازم صنف واحد على الأقل قبل الإرسال")
    if objective is None or not (objective.text or "").strip() or objective.due_date is None:
        raise HTTPException(status_code=422, detail="لازم هدف الزيارة الجاية وتاريخه قبل الإرسال")
    if objective.due_date <= today():
        raise HTTPException(status_code=422, detail="تاريخ هدف الزيارة الجاية لازم بعد اليوم")
    if any(not isinstance(s.quantity, int) or s.quantity <= 0 for s in samples):
        raise HTTPException(status_code=422, detail="كمية كل عينة لازم عدد صحيح أكبر من صفر")


async def close_open_objectives(db: AsyncSession, call: DoctorCalls, new_objective_id: Optional[int]) -> int:
    """The doctor's open objectives (of submitted calls, before this one) are done in this call."""
    submitted_calls = select(DoctorCalls.id).where(DoctorCalls.status == "submitted")
    rows = (await db.execute(select(CallObjectives).where(
        CallObjectives.doctor_id == call.doctor_id, CallObjectives.status == "open",
        CallObjectives.id != (new_objective_id or -1),
        (CallObjectives.created_in_call_id.in_(submitted_calls)) | CallObjectives.created_in_call_id.is_(None),
    ))).scalars().all()
    for o in rows:
        o.status, o.completed_in_call_id = "done", call.id
    return len(rows)


async def plan_objective(db: AsyncSession, call: DoctorCalls, objective: CallObjectives, added_by: str) -> None:
    """The next call goes into the rep's daily plan on its date (once per rep, day and doctor)."""
    day = objective.due_date.isoformat()
    exists = (await db.execute(select(Cycle_day_items.id).where(
        Cycle_day_items.representative_id == call.rep_id, Cycle_day_items.plan_date == day,
        Cycle_day_items.kind == "doctor", Cycle_day_items.customer_id == call.doctor_id))).first()
    if exists:
        return
    db.add(Cycle_day_items(representative_id=call.rep_id, plan_date=day, kind="doctor", customer_id=call.doctor_id,
                           shift="evening", reason=OBJECTIVE_REASON, tags=OBJECTIVE_REASON, planned=True, backup=False,
                           status="open", note=(objective.text or "")[:300], sort_order=0, added_by=added_by, added_at=now()))


async def mirror_log(db: AsyncSession, call: DoctorCalls, doctor_name: str, first_product: Optional[tuple]) -> Activity_logs:
    """The call's one row in activity_logs, so every report that counts doctor visits counts it."""
    log = await db.get(Activity_logs, call.activity_log_id) if call.activity_log_id else None
    if log is None:
        log = Activity_logs(user_id=call.user_id, action="doctor_visit", page="doctor_visits", type="doctor_visit")
        db.add(log)
    log.type = "doctor_visit"
    log.doctor_id, log.doctor_name = call.doctor_id, doctor_name
    log.item_id, log.item_name = (first_product or (None, None))
    # the old visit form's codes (new_visit / follow_up / deal / needs_support): the reports read them
    log.visit_type = call.visit_purpose
    log.pharmacy_id, log.pharmacy_name = call.pharmacy_id, call.pharmacy_name
    log.details = call.notes or ""
    log.rep_id = call.rep_id
    log.latitude, log.longitude = call.check_in_lat, call.check_in_lng
    log.timestamp = call.check_in_at or now()
    await db.flush()
    return log


async def hide_mirror(db: AsyncSession, call: DoctorCalls) -> None:
    """A cancelled call leaves the reports (its row stays, under another type)."""
    if call.activity_log_id:
        log = await db.get(Activity_logs, call.activity_log_id)
        if log is not None:
            log.type = "doctor_visit_cancelled"


def is_unlocked(call) -> bool:
    """Sent once and opened again by a manager: the rep edits it and sends it again."""
    return call.status == "saved" and call.first_submitted_at is not None


def status_label(call) -> Optional[str]:
    return "Unlocked" if is_unlocked(call) else LABELS["status"].get(call.status)


def visit_no(call) -> str:
    return f"DV-{call.planned_date.year}-{call.id:06d}"


def label_flags(flags: Optional[str], settings: dict) -> List[str]:
    out = []
    for f in (flags or "").split(","):
        if f:
            out.append(LABELS["flags"].get(f, f).format(r=int(settings["call_radius_m"]), g=int(settings["call_min_gap_min"])))
    return out


def location_label(distance: Optional[float], settings: dict) -> str:
    r = int(settings["call_radius_m"])
    if distance is None:
        return LABELS["location"]["no_gps"]
    return LABELS["location"]["within" if distance <= r else "outside"].format(r=r)


def ids(rows: Iterable) -> List[int]:
    return [r.id for r in rows]
