"""The doctor's card: what `doctors` holds plus doctor_profiles (workplace, availability), its class
A/B/C (customer_classifications), its location (doctor_locations) and its pharmacies
(doctor_pharmacies). One place for each fact; this router reads them together.

Plus the Excel import of doctors (page "customers", can_import): a check run lists every row it
would refuse and why; the real run adds only the accepted rows."""
import io
import json
import logging
import re
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.cycle import TIERS, Customer_classifications
from models.doctor_calls import WORKPLACES, DoctorProfiles
from models.doctors import Doctors
from models.representatives import Representatives
from models.visit_integrity import DoctorLocations
from schemas.auth import UserResponse
from services.access import require_view_any
from services.area_scope import area_ids_by_name, get_customer_scope
from services.customer_names import clean_name, normalize_name
from services.cycle_plan import doctor_links
from services.permission_check import require_permission

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/doctor-profiles", tags=["doctor-profiles"])

DAYS = ("sat", "sun", "mon", "tue", "wed", "thu", "fri")
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
TEMPLATE = ("name", "specialty", "phone", "area", "workplace_type", "workplace_name", "class", "rep")
TEMPLATE_AR = ("اسم الطبيب", "الاختصاص", "الهاتف", "المنطقة", "مكان العمل (عيادة/مستشفى)", "اسم العيادة أو المستشفى", "التصنيف (A/B/C)", "المندوب المسؤول")
WORKPLACE_WORDS = {"clinic": "clinic", "عيادة": "clinic", "hospital": "hospital", "مستشفى": "hospital", "مستشفي": "hospital"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _phone_key(value) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-10:] if len(digits) >= 7 else ""


async def _visible_doctor(db: AsyncSession, user: UserResponse, doctor_id: int) -> Doctors:
    await require_view_any(db, user, ("customers", "doctor_visits", "cycle_plan"))
    doctor = await db.get(Doctors, doctor_id)
    scope = await get_customer_scope(db, user)
    if doctor is None or not scope.covers(doctor.area_id, doctor.representative_id):
        raise HTTPException(status_code=404, detail="الطبيب غير موجود")
    return doctor


@router.get("/{doctor_id:int}")
async def get_profile(doctor_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    doctor = await _visible_doctor(db, current_user, doctor_id)
    profile = (await db.execute(select(DoctorProfiles).where(DoctorProfiles.doctor_id == doctor_id))).scalars().first()
    cls = (await db.execute(select(Customer_classifications).where(
        Customer_classifications.kind == "doctor", Customer_classifications.customer_id == doctor_id))).scalars().first()
    loc = (await db.execute(select(DoctorLocations).where(DoctorLocations.doctor_id == doctor_id))).scalars().first()
    rep = await db.get(Representatives, doctor.representative_id) if doctor.representative_id else None
    return {
        "doctor_id": doctor.id, "name": doctor.name, "specialty": doctor.specialty, "phone": doctor.phone,
        "area": doctor.area, "area_id": doctor.area_id, "representative_id": doctor.representative_id,
        "rep_name": rep.name if rep else None,
        "workplace_type": profile.workplace_type if profile else None,
        "workplace_name": (profile.workplace_name if profile and profile.workplace_name else doctor.hospital),
        "availability": json.loads(profile.availability) if profile and profile.availability else [],
        "class": cls.tier if cls else None,
        "latitude": loc.latitude if loc else None, "longitude": loc.longitude if loc else None,
        "location_source": loc.source if loc else None,
        "pharmacies": (await doctor_links(db, [doctor_id])).get(doctor_id, []),
    }


class Slot(BaseModel):
    day: str
    from_: str = Field(..., alias="from")
    to: str

    model_config = {"populate_by_name": True}


class ProfileRequest(BaseModel):
    specialty: Optional[str] = Field(None, max_length=100)
    representative_id: Optional[int] = None
    workplace_type: Optional[str] = None
    workplace_name: Optional[str] = Field(None, max_length=150)
    availability: Optional[List[Slot]] = None


@router.put("/{doctor_id:int}")
async def save_profile(doctor_id: int, data: ProfileRequest, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Specialty and rep go to `doctors`; workplace and availability to doctor_profiles. The class is
    set from the cycle plan (PUT /api/v1/cycle/classification), the location from a visit."""
    await require_permission(db, current_user, "customers", "edit")
    doctor = await _visible_doctor(db, current_user, doctor_id)
    if data.workplace_type is not None and data.workplace_type not in WORKPLACES:
        raise HTTPException(status_code=422, detail="مكان العمل: clinic أو hospital")
    for s in data.availability or []:
        if s.day not in DAYS or not _TIME.match(s.from_) or not _TIME.match(s.to) or s.from_ >= s.to:
            raise HTTPException(status_code=422, detail="أوقات التواجد: يوم ووقت من وإلى بصيغة 16:00")
    if data.representative_id is not None and await db.get(Representatives, data.representative_id) is None:
        raise HTTPException(status_code=422, detail="المندوب غير موجود")
    if data.specialty is not None:
        doctor.specialty = clean_name(data.specialty) or None
    if data.representative_id is not None:
        doctor.representative_id = data.representative_id
    profile = (await db.execute(select(DoctorProfiles).where(DoctorProfiles.doctor_id == doctor_id))).scalars().first()
    if profile is None:
        profile = DoctorProfiles(doctor_id=doctor_id)
        db.add(profile)
    if data.workplace_type is not None:
        profile.workplace_type = data.workplace_type
    if data.workplace_name is not None:
        profile.workplace_name = clean_name(data.workplace_name) or None
    if data.availability is not None:
        profile.availability = json.dumps([{"day": s.day, "from": s.from_, "to": s.to} for s in data.availability])
    profile.updated_by, profile.updated_at = str(current_user.id), _now()
    await db.commit()
    return await get_profile(doctor_id, db, current_user)


# ---------------------------------------------------------------- Excel import

@router.get("/import-template")
async def import_template(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await require_permission(db, current_user, "customers", "import")
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "doctors"
    ws.sheet_view.rightToLeft = True
    ws.append(list(TEMPLATE_AR))
    ws.append(list(TEMPLATE))
    ws.append(["د. مثال", "باطنية", "07701234567", "الكرادة", "عيادة", "عيادة الأمل", "B", ""])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": "attachment; filename=doctors_template.xlsx"})


def _rows(content: bytes) -> List[tuple]:
    """(row number, {field: value}) for every filled row under the English header row."""
    from openpyxl import load_workbook

    try:
        ws = load_workbook(io.BytesIO(content), read_only=True, data_only=True).worksheets[0]
    except Exception:
        raise HTTPException(status_code=422, detail="الملف مو Excel صحيح (xlsx)")
    rows = list(ws.iter_rows(values_only=True))
    head = next((i for i, r in enumerate(rows[:5]) if r and [str(c or "").strip().lower() for c in r[:len(TEMPLATE)]] == list(TEMPLATE)), None)
    if head is None:
        raise HTTPException(status_code=422, detail="استخدم القالب: لازم سطر العناوين " + "، ".join(TEMPLATE))
    out = []
    for n, r in enumerate(rows[head + 1:], start=head + 2):
        values = {f: (r[i] if r and i < len(r) else None) for i, f in enumerate(TEMPLATE)}
        if any(v not in (None, "") for v in values.values()):
            out.append((n, values))
    return out


@router.post("/import")
async def import_doctors(dry_run: bool = Query(True), file: UploadFile = File(...),
                         db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """A duplicate is a doctor with the same name, or the same phone, already in the system or
    earlier in the file. An unknown area / rep or a wrong class / workplace refuses the row."""
    await require_permission(db, current_user, "customers", "import")
    rows = _rows(await file.read())
    if len(rows) > 2000:
        raise HTTPException(status_code=422, detail="لحد 2000 طبيب بالملف")
    areas = await area_ids_by_name(db)
    reps = {normalize_name(n): i for i, n in (await db.execute(select(Representatives.id, Representatives.name))).all()}
    names, phones = {}, {}
    for did, name, phone in (await db.execute(select(Doctors.id, Doctors.name, Doctors.phone))).all():
        names.setdefault(normalize_name(name), did)
        if _phone_key(phone):
            phones.setdefault(_phone_key(phone), did)
    accepted, rejected = [], []
    for n, v in rows:
        name = clean_name(str(v["name"] or ""))
        why = []
        if not name:
            why.append("الاسم فارغ")
        elif normalize_name(name) in names:
            why.append("مكرر: نفس الاسم موجود")
        phone = clean_name(str(v["phone"] or "")) or None
        if phone and _phone_key(phone) in phones:
            why.append("مكرر: نفس الهاتف لطبيب ثاني")
        area_name = clean_name(str(v["area"] or ""))
        area_id = areas.get(normalize_name(area_name)) if area_name else None
        if not area_name:
            why.append("المنطقة فارغة")
        elif area_id is None:
            why.append(f"منطقة غير موجودة: {area_name}")
        wp_raw = normalize_name(str(v["workplace_type"] or ""))
        workplace = WORKPLACE_WORDS.get(wp_raw) if wp_raw else None
        if wp_raw and workplace is None:
            why.append("مكان العمل لازم عيادة أو مستشفى")
        tier = clean_name(str(v["class"] or "")).upper() or None
        if tier and tier not in TIERS:
            why.append("التصنيف لازم A أو B أو C")
        rep_name = clean_name(str(v["rep"] or ""))
        rep_id = reps.get(normalize_name(rep_name)) if rep_name else None
        if rep_name and rep_id is None:
            why.append(f"مندوب غير موجود: {rep_name}")
        if why:
            rejected.append({"row": n, "name": name or None, "reasons": why})
            continue
        names[normalize_name(name)] = -n  # a later row with the same name / phone is a duplicate too
        if phone and _phone_key(phone):
            phones[_phone_key(phone)] = -n
        accepted.append({"row": n, "name": name, "specialty": clean_name(str(v["specialty"] or "")) or None, "phone": phone,
                         "area": area_name, "area_id": area_id, "workplace_type": workplace,
                         "workplace_name": clean_name(str(v["workplace_name"] or "")) or None, "class": tier,
                         "representative_id": rep_id})
    if not dry_run and accepted:
        now = _now()
        for a in accepted:
            doctor = Doctors(name=a["name"], specialty=a["specialty"], phone=a["phone"], area=a["area"], area_id=a["area_id"],
                             representative_id=a["representative_id"], hospital=a["workplace_name"], status="active", is_active=True)
            db.add(doctor)
            await db.flush()
            db.add(DoctorProfiles(doctor_id=doctor.id, workplace_type=a["workplace_type"], workplace_name=a["workplace_name"],
                                  updated_by=str(current_user.id), updated_at=now))
            if a["class"]:
                db.add(Customer_classifications(kind="doctor", customer_id=doctor.id, tier=a["class"], set_by=str(current_user.id), set_at=now))
            a["doctor_id"] = doctor.id
        await db.commit()
    return {"dry_run": dry_run, "total": len(rows), "accepted": accepted, "rejected": rejected}
