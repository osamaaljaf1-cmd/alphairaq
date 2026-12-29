"""Does a logged visit prove the rep was at the customer? The one place that answers it, used by the
visit forms (on save), the managers' report and the scorecard's integrity axis.

A visit is flagged (doubtful) when:
  * out_of_range  - it was saved more than the radius (scorecard setting gps_radius_m, 100 m by
                    default, per rep) from the customer's CONFIRMED location;
  * no_location   - it carries no GPS point (old visits: the forms now refuse to save without one);
  * burst         - the same rep logged more than 3 visits within 5 minutes;
  * repeated_note - the same long note (15+ characters) by the same rep for 3+ different customers on
                    the same day (short notes like «تم متابعة» are not counted).
A customer's location is confirmed when it was set by GPS / by hand / by an approved proposal; the
ones copied from old visits (source "visit") are not, and the first trusted visit (a fix within 50 m)
of a customer without a confirmed location proposes one for a manager to approve.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity_logs import Activity_logs
from models.app_users import App_users
from models.customer_locations import CustomerLocations
from models.representatives import Representatives
from models.visit_integrity import DoctorLocations, LocationProposals, VisitChecks

VISIT_TYPES = ("pharmacy_visit", "doctor_visit")
MAX_ACCURACY_M = 100.0  # a fix worse than this is not accepted for a visit
TRUSTED_ACCURACY_M = 50.0  # a fix this precise may propose a customer's location
DEFAULT_RADIUS_M = 100.0
BURST_COUNT = 3  # more than this many visits ...
BURST_WINDOW_S = 300  # ... within 5 minutes
NOTE_MIN_CHARS = 15
NOTE_MIN_CUSTOMERS = 3
UNCONFIRMED_SOURCES = ("visit",)  # customer_locations copied from old visits, never confirmed
REP_ROLES = ("rep", "sales", "scientific")


CONFIRMED_SOURCES = ("visit_confirmed", "visit_approved")  # the rep confirmed «I am here» on a visit (or, before, a manager)


def location_confirmed(source: Optional[str], accuracy_m: Optional[float], setter_role: Optional[str]) -> bool:
    """Whether visits are measured against a saved location. Confirmed: a rep pressed «I am at this
    customer» on a precise visit fix, or a rep / anyone else set it by GPS with a precise fix. Copies of
    old visits, coordinates a rep typed or pasted, and coarse fixes stay unconfirmed, so the next precise
    visit asks the rep and saves the real point."""
    if source in CONFIRMED_SOURCES:
        return True
    if (source or "") in UNCONFIRMED_SOURCES:
        return False
    if setter_role in REP_ROLES:
        return source == "gps" and accuracy_m is not None and accuracy_m <= TRUSTED_ACCURACY_M
    return accuracy_m is None or accuracy_m <= MAX_ACCURACY_M
BAGHDAD = timezone(timedelta(hours=3))
# The rules started on the day they went live (the user's choice): visits before it are neither flagged nor
# scored, so reps are not judged by rules they did not know. VISIT_RULES_FROM overrides it (test harnesses).
RULES_FROM = datetime.fromisoformat(os.environ.get("VISIT_RULES_FROM", "2026-12-16")).replace(tzinfo=BAGHDAD)


def rules_start(start: datetime) -> datetime:
    start = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
    return max(start, RULES_FROM)

FLAG_LABELS = {
    "out_of_range": "خارج النطاق",
    "no_location": "بدون موقع",
    "burst": "زيارات متلاحقة (أكثر من الحد خلال دقايق)",
    "repeated_note": "ملاحظة مكررة لعدة زبائن",
    "short": "زيارة أقل من دقيقتين",
}

_ready = False


async def ensure_tables(db: AsyncSession) -> None:
    global _ready
    if _ready:
        return
    conn = await db.connection()
    for t in (VisitChecks, LocationProposals, DoctorLocations):
        await conn.run_sync(lambda c, t=t: t.__table__.create(c, checkfirst=True))
    await db.commit()
    _ready = True


def distance_m(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


def _utc(ts: Optional[datetime]) -> Optional[datetime]:
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts)
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def kind_of(log) -> Tuple[str, Optional[int]]:
    return ("doctor", log.doctor_id) if log.type == "doctor_visit" else ("pharmacy", log.pharmacy_id)


async def spots(db: AsyncSession, pharmacy_ids: Iterable[int], doctor_ids: Iterable[int]) -> Dict[Tuple[str, int], Tuple[float, float, bool]]:
    """(kind, id) -> (lat, lng, confirmed) of the customers that have a saved location."""
    out: Dict[Tuple[str, int], Tuple[float, float, bool]] = {}
    pids, dids = [p for p in set(pharmacy_ids) if p], [d for d in set(doctor_ids) if d]
    if pids:
        rows = (await db.execute(select(
            CustomerLocations.pharmacy_id, CustomerLocations.latitude, CustomerLocations.longitude, CustomerLocations.source,
            CustomerLocations.accuracy_m, CustomerLocations.set_by).where(CustomerLocations.pharmacy_id.in_(pids)))).all()
        setters = {r[5] for r in rows if r[5]}
        roles = dict((await db.execute(select(App_users.user_id, App_users.role).where(App_users.user_id.in_(setters)))).all()) if setters else {}
        for pid, lat, lng, source, acc, set_by in rows:
            out[("pharmacy", pid)] = (lat, lng, location_confirmed(source, acc, roles.get(set_by)))
    if dids:
        for did, lat, lng in (await db.execute(select(DoctorLocations.doctor_id, DoctorLocations.latitude, DoctorLocations.longitude)
                                               .where(DoctorLocations.doctor_id.in_(dids)))).all():
            out[("doctor", did)] = (lat, lng, True)
    return out


async def radius_by_user(db: AsyncSession, user_ids: Iterable[str]) -> Dict[str, float]:
    """user id -> the visit radius (the scorecard's gps_radius_m, the company value or the rep's own)."""
    from services.rep_scorecard import company_settings, settings_for

    users = [u for u in set(user_ids) if u]
    reps = dict((await db.execute(select(Representatives.user_id, Representatives.id).where(Representatives.user_id.in_(users or ["-"])))).all())
    company = float((await company_settings(db)).get("gps_radius_m") or DEFAULT_RADIUS_M)
    per_rep = await settings_for(db, list(reps.values())) if reps else {}
    return {u: float((per_rep.get(reps[u]) or {}).get("gps_radius_m") or company) if u in reps else company for u in users}


async def burst_rule(db: AsyncSession) -> Tuple[int, float]:
    """«متلاحقة»: more than this many visits within this many seconds (evaluation settings burst_count /
    burst_window_s, 3 and 300 by default)."""
    from services.rep_scorecard import company_settings

    s = await company_settings(db)
    return int(float(s.get("burst_count") or BURST_COUNT)), float(s.get("burst_window_s") or BURST_WINDOW_S)


async def record_visit(db: AsyncSession, log: Activity_logs, accuracy_m: Optional[float], user: Optional[dict] = None,
                       propose: bool = False) -> dict:
    """On save: the distance to the customer's confirmed location, and a location proposal when the
    customer has none and this fix is precise enough. Returns what the rep is told."""
    await ensure_tables(db)
    kind, cid = kind_of(log)
    spot = (await spots(db, [cid] if kind == "pharmacy" else [], [cid] if kind == "doctor" else [])).get((kind, cid))
    radius = (await radius_by_user(db, [log.user_id])).get(log.user_id, DEFAULT_RADIUS_M)
    point = (log.latitude, log.longitude) if log.latitude is not None and log.longitude is not None else None
    state = "none" if spot is None else ("confirmed" if spot[2] else "unconfirmed")
    dist = distance_m(point, spot[:2]) if point and spot and spot[2] else None
    db.add(VisitChecks(log_id=log.id, kind=kind, customer_id=cid, accuracy_m=accuracy_m, distance_m=dist, radius_m=radius,
                       customer_location=state))
    saved = False
    # the rep confirmed «I am at this customer now» in the form: this precise fix becomes the customer's
    # location straight away (later visits are measured against it; the manager sees it and can undo it)
    if propose and cid and point and state != "confirmed" and accuracy_m is not None and accuracy_m <= TRUSTED_ACCURACY_M:
        now = datetime.now(timezone.utc)
        who = (await db.execute(select(App_users.name).where(App_users.user_id == log.user_id))).scalar() or log.user_id
        if kind == "pharmacy":
            row = (await db.execute(select(CustomerLocations).where(CustomerLocations.pharmacy_id == cid))).scalar_one_or_none()
            if row is None:
                row = CustomerLocations(pharmacy_id=cid)
                db.add(row)
        else:
            row = (await db.execute(select(DoctorLocations).where(DoctorLocations.doctor_id == cid))).scalar_one_or_none()
            if row is None:
                row = DoctorLocations(doctor_id=cid)
                db.add(row)
        row.latitude, row.longitude, row.accuracy_m = point[0], point[1], accuracy_m
        row.source, row.set_by, row.set_by_name, row.set_at = "visit_confirmed", log.user_id, who, now
        # kept for the manager's «مواقع ثبّتها المندوبين» list (and its undo)
        db.add(LocationProposals(kind=kind, customer_id=cid, customer_name=log.doctor_name if kind == "doctor" else log.pharmacy_name,
                                 latitude=point[0], longitude=point[1], accuracy_m=accuracy_m, log_id=log.id,
                                 user_id=log.user_id, status="set_by_rep", decided_by=log.user_id, decided_by_name=who, decided_at=now))
        saved = True
    await db.commit()
    return {"distance_m": None if dist is None else round(dist), "radius_m": radius, "customer_location": state,
            "out_of_range": dist is not None and dist > radius, "location_saved": saved}


def _note_key(text: Optional[str]) -> Optional[str]:
    t = " ".join((text or "").split())
    return t if len(t) >= NOTE_MIN_CHARS else None


async def visit_flags(db: AsyncSession, start: datetime, end: datetime, user_ids: Optional[Iterable[str]] = None,
                      with_duration: bool = False) -> List[dict]:
    """Every visit of [start, end) (of these users) with its flags, the oldest first; never before RULES_FROM.
    with_duration adds «short» (a pharmacy visit under 2 minutes, services/visit_outcomes.py) - shown to the
    manager in «تحقق الزيارات», not scored by the scorecard's GPS item."""
    await ensure_tables(db)
    start = rules_start(start)
    if end is not None and (end if end.tzinfo else end.replace(tzinfo=timezone.utc)) <= start:
        return []
    q = select(Activity_logs).where(Activity_logs.type.in_(VISIT_TYPES), Activity_logs.timestamp >= start, Activity_logs.timestamp < end)
    if user_ids is not None:
        q = q.where(Activity_logs.user_id.in_(list(user_ids) or ["-"]))
    logs = list((await db.execute(q)).scalars().all())
    if not logs:
        return []
    checks = {c.log_id: c for c in (await db.execute(select(VisitChecks).where(VisitChecks.log_id.in_([l.id for l in logs])))).scalars().all()}
    where = await spots(db, [l.pharmacy_id for l in logs if l.type != "doctor_visit"], [l.doctor_id for l in logs if l.type == "doctor_visit"])
    radius = await radius_by_user(db, [l.user_id for l in logs])
    burst_count, burst_window = await burst_rule(db)

    rows: Dict[int, dict] = {}
    for l in logs:
        kind, cid = kind_of(l)
        spot, chk = where.get((kind, cid)), checks.get(l.id)
        r = (chk.radius_m if chk and chk.radius_m else None) or radius.get(l.user_id, DEFAULT_RADIUS_M)
        point = (l.latitude, l.longitude) if l.latitude is not None and l.longitude is not None else None
        if chk is not None and chk.distance_m is not None:  # measured when saved, against the location of that day
            dist = chk.distance_m
        else:
            dist = distance_m(point, spot[:2]) if point and spot and spot[2] else None
        flags = []
        if point is None:
            flags.append("no_location")
        elif dist is not None and dist > r:
            flags.append("out_of_range")
        rows[l.id] = {"id": l.id, "user_id": l.user_id, "rep_id": l.rep_id, "kind": kind, "customer_id": cid,
                      "customer_name": (l.doctor_name if kind == "doctor" else l.pharmacy_name) or "",
                      "timestamp": _utc(l.timestamp), "details": l.details or "", "flags": flags,
                      "distance_m": None if dist is None else round(dist), "radius_m": r,
                      "accuracy_m": chk.accuracy_m if chk else None,
                      "customer_location": "none" if spot is None else ("confirmed" if spot[2] else "unconfirmed")}

    if with_duration:
        from models.visit_outcomes import VisitOutcomes
        from services.visit_outcomes import MIN_DURATION_S, ensure_tables as ensure_outcomes

        await ensure_outcomes(db)
        for log_id, secs in (await db.execute(select(VisitOutcomes.log_id, VisitOutcomes.duration_s).where(
                VisitOutcomes.log_id.in_(list(rows)), VisitOutcomes.duration_s.is_not(None)))).all():
            if secs < MIN_DURATION_S and log_id in rows:
                rows[log_id]["flags"].append("short")

    by_user: Dict[str, List[dict]] = {}
    for v in sorted(rows.values(), key=lambda v: (v["timestamp"] or datetime.min.replace(tzinfo=timezone.utc), v["id"])):
        by_user.setdefault(v["user_id"], []).append(v)
    for visits in by_user.values():
        # more than BURST_COUNT visits inside any BURST_WINDOW_S window
        j = 0
        for i in range(len(visits)):
            ti = visits[i]["timestamp"]
            if ti is None:
                continue
            j = max(j, i)
            while j + 1 < len(visits) and visits[j + 1]["timestamp"] and (visits[j + 1]["timestamp"] - ti).total_seconds() <= burst_window:
                j += 1
            if j - i + 1 > burst_count:
                for k in range(i, j + 1):
                    if "burst" not in visits[k]["flags"]:
                        visits[k]["flags"].append("burst")
        # the same long note for several customers on one day
        groups: Dict[Tuple[str, str], List[dict]] = {}
        for v in visits:
            key = _note_key(v["details"])
            if key and v["timestamp"]:
                groups.setdefault((v["timestamp"].astimezone(BAGHDAD).date().isoformat(), key), []).append(v)
        for group in groups.values():
            if len({(v["kind"], v["customer_id"]) for v in group}) >= NOTE_MIN_CUSTOMERS:
                for v in group:
                    v["flags"].append("repeated_note")
    return sorted(rows.values(), key=lambda v: (v["timestamp"] or datetime.min.replace(tzinfo=timezone.utc), v["id"]))
