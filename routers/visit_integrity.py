"""Visit verification for managers (Smart Report → «تحقق الزيارات»):
- GET  /api/v1/visit-integrity/summary?month=YYYY-MM&rep_id=   per rep counts + the doubtful visits
- GET  /api/v1/visit-integrity/location-status                 for the visit form: does the customer have a location?
- GET  /api/v1/visit-integrity/rep-locations                   customer locations reps fixed with «أنا هنا»
- POST /api/v1/visit-integrity/rep-locations/{id}/undo         the manager removes a wrong one
The admin sees every rep, a manager their own reps (the Smart Report's scope). Undo: admin and managers
only. The rules live in services/visit_integrity.py."""
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.app_users import App_users
from models.customer_locations import CustomerLocations
from models.representatives import Representatives
from models.visit_integrity import DoctorLocations, LocationProposals
from schemas.auth import UserResponse
from services import visit_integrity as vi
from services.access import require_view_any
from services.area_scope import get_customer_scope
from services.permission_check import resolve_user_role

router = APIRouter(prefix="/api/v1/visit-integrity", tags=["visit_integrity"])
BAGHDAD = timezone(timedelta(hours=3))
LIST_LIMIT = 300


def _iso(dt: Optional[datetime]) -> Optional[str]:
    """Stored times are UTC; a naive one gets its offset so the browser shows Baghdad time, not a shifted one."""
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


async def _scope_users(db: AsyncSession, user: UserResponse, rep_id: Optional[int] = None) -> dict:
    """user id -> rep row (id, name, role) of the reps the caller may see."""
    await require_view_any(db, user, ("reports",))
    scope = await get_customer_scope(db, user)
    q = select(Representatives.id, Representatives.user_id, Representatives.name, Representatives.role).where(
        Representatives.role.in_(("rep", "sales", "scientific")))
    rows = (await db.execute(q)).all()
    out = {}
    for rid, uid, name, role in rows:
        if not uid or (not scope.unrestricted and rid not in scope.rep_ids) or (rep_id is not None and rid != rep_id):
            continue
        out[uid] = {"rep_id": rid, "name": (name or "").strip() or f"مندوب #{rid}", "role": role}
    return out


def _bounds(month: Optional[str]):
    today = datetime.now(BAGHDAD).date()
    try:
        y, m = (int(x) for x in month.split("-")) if month else (today.year, today.month)
    except ValueError:
        raise HTTPException(status_code=400, detail="month must be YYYY-MM")
    start = datetime(y, m, 1, tzinfo=BAGHDAD)
    end = datetime(y + (m == 12), 1 if m == 12 else m + 1, 1, tzinfo=BAGHDAD)
    return f"{y}-{m:02d}", start.astimezone(timezone.utc), end.astimezone(timezone.utc)


@router.get("/summary")
async def summary(month: Optional[str] = None, rep_id: Optional[int] = None,
                  db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    users = await _scope_users(db, current_user, rep_id)
    label, start, end = _bounds(month)
    visits = await vi.visit_flags(db, start, end, list(users), with_duration=True)
    reps = {uid: {**r, "visits": 0, "flagged": 0, "reliable_pct": None, **{f: 0 for f in vi.FLAG_LABELS}, "unconfirmed_customer": 0}
            for uid, r in users.items()}
    for v in visits:
        r = reps.get(v["user_id"])
        if r is None:
            continue
        r["visits"] += 1
        if v["flags"]:
            r["flagged"] += 1
        for f in v["flags"]:
            r[f] += 1
        if v["customer_location"] != "confirmed":
            r["unconfirmed_customer"] += 1
    for r in reps.values():
        r["reliable_pct"] = round((r["visits"] - r["flagged"]) / r["visits"] * 100, 1) if r["visits"] else None
    flagged = [v for v in visits if v["flags"]]
    flagged.sort(key=lambda v: (v["timestamp"] or start, v["id"]), reverse=True)
    items = [{**v, "timestamp": _iso(v["timestamp"]),
              "rep_name": users.get(v["user_id"], {}).get("name"), "flag_labels": [vi.FLAG_LABELS[f] for f in v["flags"]]}
             for v in flagged[:LIST_LIMIT]]
    await vi.ensure_tables(db)
    burst_count, burst_window = await vi.burst_rule(db)
    return {"month": label, "flag_labels": vi.FLAG_LABELS,
            "rules": {"radius_m": vi.DEFAULT_RADIUS_M, "burst": f"أكثر من {burst_count} زيارات خلال {round(burst_window / 60, 1):g} دقايق",
                      "note": f"نفس الملاحظة ({vi.NOTE_MIN_CHARS} حرف أو أكثر) لـ{vi.NOTE_MIN_CUSTOMERS} زبائن أو أكثر بنفس اليوم",
                      "max_accuracy_m": vi.MAX_ACCURACY_M, "trusted_accuracy_m": vi.TRUSTED_ACCURACY_M,
                      "from": vi.RULES_FROM.date().isoformat()},
            "reps": sorted(reps.values(), key=lambda r: (-(r["flagged"]), r["name"])),
            "total_visits": len(visits), "total_flagged": len(flagged), "items": items}


@router.get("/location-status")
async def location_status(kind: str = Query(..., pattern="^(pharmacy|doctor)$"), customer_id: int = Query(...),
                          db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """For the visit form: does this customer already have a confirmed location? When not, the form asks
    the rep «are you at this customer now?», and «yes» saves the visit's fix as the customer's location."""
    await vi.ensure_tables(db)
    spot = (await vi.spots(db, [customer_id] if kind == "pharmacy" else [], [customer_id] if kind == "doctor" else [])).get((kind, customer_id))
    return {"location": "none" if spot is None else ("confirmed" if spot[2] else "unconfirmed"),
            "latitude": spot[0] if spot else None, "longitude": spot[1] if spot else None,
            "trusted_accuracy_m": vi.TRUSTED_ACCURACY_M}


@router.get("/rep-locations")
async def rep_locations(days: int = Query(60, ge=1, le=365), db: AsyncSession = Depends(get_db),
                        current_user: UserResponse = Depends(get_current_user)):
    """Customer locations the reps fixed themselves on a visit («أنا هنا»), newest first, for the manager."""
    users = await _scope_users(db, current_user)
    await vi.ensure_tables(db)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (await db.execute(select(LocationProposals).where(LocationProposals.status == "set_by_rep", LocationProposals.created_at >= since)
                             .order_by(LocationProposals.created_at.desc()))).scalars().all()
    rows = [p for p in rows if p.user_id in users]
    return {"items": [{"id": p.id, "kind": p.kind, "customer_id": p.customer_id, "customer_name": p.customer_name,
                       "latitude": p.latitude, "longitude": p.longitude, "accuracy_m": p.accuracy_m,
                       "rep_name": users[p.user_id]["name"], "created_at": _iso(p.created_at)} for p in rows[:LIST_LIMIT]],
            "total": len(rows)}


async def _name(db: AsyncSession, user: UserResponse) -> str:
    name = (await db.execute(select(App_users.name).where(App_users.user_id == str(user.id)))).scalar()
    return name or getattr(user, "name", None) or getattr(user, "email", None) or str(user.id)


@router.post("/rep-locations/{entry_id}/undo")
async def undo_rep_location(entry_id: int, reason: Optional[str] = Body(None, embed=True), db: AsyncSession = Depends(get_db),
                            current_user: UserResponse = Depends(get_current_user)):
    """The manager removes a location a rep fixed (wrong place): the customer has no location again, and
    the next visit asks the rep again."""
    role = await resolve_user_role(db, current_user)
    if role not in (None, "admin", "manager"):
        raise HTTPException(status_code=403, detail="إلغاء موقع الزبون للمدير بس")
    users = await _scope_users(db, current_user)
    await vi.ensure_tables(db)
    p = await db.get(LocationProposals, entry_id)
    if p is None or p.user_id not in users or p.status != "set_by_rep":
        raise HTTPException(status_code=404, detail="غير موجود أو انلغى قبل")
    model, key = (CustomerLocations, CustomerLocations.pharmacy_id) if p.kind == "pharmacy" else (DoctorLocations, DoctorLocations.doctor_id)
    row = (await db.execute(select(model).where(key == p.customer_id))).scalar_one_or_none()
    # only the point this rep set: if it was changed since, leave the newer one alone
    if row is not None and row.source == "visit_confirmed" and row.latitude == p.latitude and row.longitude == p.longitude:
        await db.delete(row)
    p.status, p.decided_by, p.decided_by_name = "undone", str(current_user.id), await _name(db, current_user)
    p.decided_at, p.reason = datetime.now(timezone.utc), (reason or "").strip() or None
    await db.commit()
    return {"ok": True}


# ---------- visit outcomes (services/visit_outcomes.py) ----------

@router.get("/outcomes")
async def outcomes(month: Optional[str] = None, rep_id: Optional[int] = None,
                   db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Per rep: visit results, why there was no order, payment-promise keeping, suspicious visits."""
    from services import visit_outcomes as vo

    users = await _scope_users(db, current_user, rep_id)
    label, start, end = _bounds(month)
    out = await vo.report(db, start, end, users)
    return {"month": label, "min_minutes": vo.MIN_DURATION_S // 60, "radius_m": vi.DEFAULT_RADIUS_M, **out}


@router.get("/held-cash")
async def held_cash(days: int = Query(3, ge=1, le=60), rep_id: Optional[int] = None,
                    db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Cash each rep collected and has not handed to accounting for more than `days` days."""
    from services import visit_outcomes as vo

    users = await _scope_users(db, current_user, rep_id)
    return await vo.held_cash(db, users, days)


@router.get("/planned")
async def planned(pharmacy_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """For the visit form: is this pharmacy in the caller's plan today? null = no plan / not a rep (no question asked)."""
    from services import visit_outcomes as vo

    return {"planned": await vo.planned_today(db, await vo.rep_of_user(db, current_user.id), pharmacy_id)}


@router.get("/visit/{log_id}")
async def visit_detail(log_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The details window of a pharmacy visit: everything recorded about it. Its own rep, or anyone who may
    view the pharmacy visits, the pharmacies or the reports (the admin always)."""
    from models.activity_logs import Activity_logs
    from services import visit_outcomes as vo

    log = await db.get(Activity_logs, log_id)
    if log is None or log.type != "pharmacy_visit":
        raise HTTPException(status_code=404, detail="الزيارة غير موجودة")
    if log.user_id != str(current_user.id):  # the window opens from the visits page, a pharmacy's history, the reports
        await require_view_any(db, current_user, ("pharmacy_visits", "pharmacies", "reports"))
    return await vo.visit_detail(db, log)
