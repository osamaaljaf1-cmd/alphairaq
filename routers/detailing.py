"""The detailing library (CLM) of the doctor calls (permission page "doctor_visits"). See models/detailing.py.

* manager / admin: upload decks (slide images; a PDF is split into images in the browser) and videos per
  product, order the slides and write their key messages, approve, make a new version, stop;
* everyone with the page: the library the iPad syncs (approved materials, in their dates) and the files.

A draft is edited in place. An approved material only changes its title and dates; anything else is a
new version, so the calls that showed the old one keep reading it."""
import logging
from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.detailing import DetailingMaterials, MaterialFiles, MaterialSlides
from models.products import Products
from routers.doctor_calls import PAGE, _lead
from schemas.auth import UserResponse
from services import doctor_calls as rules
from services import material_storage as storage
from services.access import require_view_any

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/detailing", tags=["detailing"])

MAX_SLIDES = 80


async def _material(db: AsyncSession, material_id: int) -> DetailingMaterials:
    m = await db.get(DetailingMaterials, material_id)
    if m is None:
        raise HTTPException(status_code=404, detail="المادة غير موجودة")
    return m


async def _slides(db: AsyncSession, material_ids) -> dict:
    """{material id: [(slide, file meta)]} in order, without the bytes."""
    out = {i: [] for i in material_ids}
    if not out:
        return out
    rows = (await db.execute(
        select(MaterialSlides, MaterialFiles.mime, MaterialFiles.size, MaterialFiles.sha256)
        .join(MaterialFiles, MaterialFiles.id == MaterialSlides.file_id)
        .where(MaterialSlides.material_id.in_(out.keys()))
        .order_by(MaterialSlides.material_id, MaterialSlides.sort_order, MaterialSlides.id))).all()
    for s, mime, size, sha in rows:
        out[s.material_id].append({"id": s.id, "sort_order": s.sort_order, "key_message": s.key_message,
                                   "file_id": s.file_id, "mime": mime, "size": size, "sha256": sha})
    return out


async def _outs(db: AsyncSession, materials: List[DetailingMaterials]) -> List[dict]:
    slides = await _slides(db, [m.id for m in materials])
    names = dict((await db.execute(select(Products.id, Products.name).where(
        Products.id.in_({m.item_id for m in materials} or {-1})))).all())
    return [{
        "id": m.id, "family_id": m.family_id or m.id, "item_id": m.item_id, "item_name": names.get(m.item_id),
        "title": m.title, "type": m.type, "version": m.version, "status": m.status,
        "active_from": m.active_from, "active_to": m.active_to, "approved_by": m.approved_by, "approved_at": m.approved_at,
        "retired_at": m.retired_at, "created_by": m.created_by, "created_at": m.created_at, "updated_at": m.updated_at,
        "slides": slides[m.id], "total_size": sum(s["size"] for s in slides[m.id]),
    } for m in materials]


# ---------------------------------------------------------------- the iPad

@router.get("/library")
async def library(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """What the iPad keeps: every approved material whose dates include today (Baghdad)."""
    await require_view_any(db, current_user, (PAGE,))
    today = rules.today()
    materials = (await db.execute(select(DetailingMaterials).where(
        DetailingMaterials.status == "approved",
        or_(DetailingMaterials.active_from.is_(None), DetailingMaterials.active_from <= today),
        or_(DetailingMaterials.active_to.is_(None), DetailingMaterials.active_to >= today),
    ).order_by(DetailingMaterials.item_id, DetailingMaterials.id))).scalars().all()
    return {"day": today, "materials": await _outs(db, list(materials))}


@router.get("/files/{file_id:int}")
async def get_file(file_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await require_view_any(db, current_user, (PAGE,))
    data, mime, sha = await storage.load(db, file_id)
    # a file never changes (a new upload is a new id): the browser may keep it
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=31536000, immutable", "ETag": f'"{sha}"'})


# ---------------------------------------------------------------- the manager

@router.get("/materials")
async def list_materials(item_id: Optional[int] = None, include_retired: bool = False, db: AsyncSession = Depends(get_db),
                         current_user: UserResponse = Depends(get_current_user)):
    await _lead(db, current_user)
    q = select(DetailingMaterials)
    if item_id is not None:
        q = q.where(DetailingMaterials.item_id == item_id)
    if not include_retired:
        q = q.where(DetailingMaterials.status != "retired")
    materials = (await db.execute(q.order_by(DetailingMaterials.item_id, DetailingMaterials.family_id, DetailingMaterials.version))).scalars().all()
    return await _outs(db, list(materials))


class MaterialIn(BaseModel):
    item_id: int
    title: str = Field(..., min_length=1, max_length=120)
    type: str
    active_from: Optional[date] = None
    active_to: Optional[date] = None


def _check_dates(active_from: Optional[date], active_to: Optional[date]) -> None:
    if active_from and active_to and active_to < active_from:
        raise HTTPException(status_code=422, detail="تاريخ النهاية قبل تاريخ البداية")


@router.post("/materials", status_code=201)
async def create_material(data: MaterialIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _lead(db, current_user)
    if data.type not in ("slides", "video"):
        raise HTTPException(status_code=422, detail="النوع شرائح أو فيديو")
    if await db.get(Products, data.item_id) is None:
        raise HTTPException(status_code=422, detail="صنف غير معروف")
    _check_dates(data.active_from, data.active_to)
    stamp = rules.now()
    m = DetailingMaterials(item_id=data.item_id, title=data.title.strip(), type=data.type, version=1, status="draft",
                           active_from=data.active_from, active_to=data.active_to, created_by=str(current_user.id),
                           created_at=stamp, updated_at=stamp)
    db.add(m)
    await db.flush()
    m.family_id = m.id
    await db.commit()
    return (await _outs(db, [m]))[0]


@router.post("/materials/{material_id:int}/files", status_code=201)
async def upload_file(material_id: int, file: UploadFile = File(...), db: AsyncSession = Depends(get_db),
                      current_user: UserResponse = Depends(get_current_user)):
    """One slide (an image) at the end of a draft deck, or the video of a draft video material."""
    await _lead(db, current_user)
    m = await _material(db, material_id)
    if m.status != "draft":
        raise HTTPException(status_code=409, detail="المادة معتمدة: سوّ نسخة جديدة حتى تغيّر الشرائح")
    count = (await db.execute(select(func.count()).select_from(MaterialSlides).where(MaterialSlides.material_id == m.id))).scalar() or 0
    if m.type == "video" and count >= 1:
        raise HTTPException(status_code=409, detail="مادة الفيديو بيها فيديو واحد: احذف القديم أول")
    if count >= MAX_SLIDES:
        raise HTTPException(status_code=409, detail=f"لحد {MAX_SLIDES} شريحة بالمادة")
    data, mime = await storage.read_upload(file, "video" if m.type == "video" else "image")
    row = await storage.save(db, data, mime, str(current_user.id))
    last = (await db.execute(select(func.max(MaterialSlides.sort_order)).where(MaterialSlides.material_id == m.id))).scalar() or 0
    db.add(MaterialSlides(material_id=m.id, sort_order=last + 1, file_id=row.id))
    m.updated_at = rules.now()
    await db.commit()
    return (await _outs(db, [m]))[0]


class SlideEdit(BaseModel):
    id: int
    key_message: Optional[str] = Field(None, max_length=300)


class MaterialEdit(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=120)
    active_from: Optional[date] = None
    active_to: Optional[date] = None
    slides: Optional[List[SlideEdit]] = None  # the slides in their new order; one left out is removed


@router.put("/materials/{material_id:int}")
async def edit_material(material_id: int, data: MaterialEdit, db: AsyncSession = Depends(get_db),
                        current_user: UserResponse = Depends(get_current_user)):
    await _lead(db, current_user)
    m = await _material(db, material_id)
    if m.status == "retired":
        raise HTTPException(status_code=409, detail="المادة موقوفة")
    sent = data.model_fields_set
    if data.slides is not None:
        if m.status != "draft":
            raise HTTPException(status_code=409, detail="المادة معتمدة: سوّ نسخة جديدة حتى تغيّر الشرائح")
        rows = {s.id: s for s in (await db.execute(select(MaterialSlides).where(MaterialSlides.material_id == m.id))).scalars().all()}
        ids = [s.id for s in data.slides]
        if len(set(ids)) != len(ids) or set(ids) - rows.keys():
            raise HTTPException(status_code=422, detail="شريحة غير معروفة")
        keep_files = {rows[i].file_id for i in ids}
        for sid, row in rows.items():
            if sid not in ids:
                await db.delete(row)
                await db.flush()
                # the bytes go too, unless another version (a copy) still shows them
                used = (await db.execute(select(func.count()).select_from(MaterialSlides).where(
                    MaterialSlides.file_id == row.file_id))).scalar()
                if not used and row.file_id not in keep_files:
                    await storage.drop(db, row.file_id)
        for n, s in enumerate(data.slides, start=1):
            rows[s.id].sort_order = n
            rows[s.id].key_message = (s.key_message or "").strip() or None
    if data.title is not None:
        m.title = data.title.strip()
    if "active_from" in sent:
        m.active_from = data.active_from
    if "active_to" in sent:
        m.active_to = data.active_to
    _check_dates(m.active_from, m.active_to)
    m.updated_at = rules.now()
    await db.commit()
    return (await _outs(db, [m]))[0]


@router.post("/materials/{material_id:int}/approve")
async def approve_material(material_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The draft goes to the iPads; the version it replaces stops (it stays for the old calls)."""
    await _lead(db, current_user)
    m = await _material(db, material_id)
    if m.status != "draft":
        raise HTTPException(status_code=409, detail="بس المسودة تنعتمد")
    count = (await db.execute(select(func.count()).select_from(MaterialSlides).where(MaterialSlides.material_id == m.id))).scalar() or 0
    if count == 0:
        raise HTTPException(status_code=422, detail="ارفع الشرائح أو الفيديو أول")
    stamp = rules.now()
    for old in (await db.execute(select(DetailingMaterials).where(
            DetailingMaterials.family_id == m.family_id, DetailingMaterials.status == "approved"))).scalars().all():
        old.status, old.retired_by, old.retired_at, old.updated_at = "retired", str(current_user.id), stamp, stamp
    m.status, m.approved_by, m.approved_at, m.updated_at = "approved", current_user.name or str(current_user.id), stamp, stamp
    await db.commit()
    return (await _outs(db, [m]))[0]


@router.post("/materials/{material_id:int}/new-version", status_code=201)
async def new_version(material_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """A draft copy of an approved material (same slides, version + 1); the approved one stays on the
    iPads until the copy is approved. One draft per material at a time: an open one is returned."""
    await _lead(db, current_user)
    m = await _material(db, material_id)
    if m.status != "approved":
        raise HTTPException(status_code=409, detail="النسخة الجديدة تنعمل من مادة معتمدة")
    draft = (await db.execute(select(DetailingMaterials).where(
        DetailingMaterials.family_id == m.family_id, DetailingMaterials.status == "draft"))).scalars().first()
    if draft is None:
        top = (await db.execute(select(func.max(DetailingMaterials.version)).where(DetailingMaterials.family_id == m.family_id))).scalar() or m.version
        stamp = rules.now()
        draft = DetailingMaterials(family_id=m.family_id, item_id=m.item_id, title=m.title, type=m.type, version=top + 1, status="draft",
                                   active_from=m.active_from, active_to=m.active_to, created_by=str(current_user.id),
                                   created_at=stamp, updated_at=stamp)
        db.add(draft)
        await db.flush()
        for s in (await db.execute(select(MaterialSlides).where(MaterialSlides.material_id == m.id).order_by(MaterialSlides.sort_order))).scalars().all():
            db.add(MaterialSlides(material_id=draft.id, sort_order=s.sort_order, key_message=s.key_message, file_id=s.file_id))
        await db.commit()
    return (await _outs(db, [draft]))[0]


@router.post("/materials/{material_id:int}/retire")
async def retire_material(material_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Stop a material: it leaves the iPads at their next sync (kept for the calls that showed it)."""
    await _lead(db, current_user)
    m = await _material(db, material_id)
    if m.status == "retired":
        raise HTTPException(status_code=409, detail="المادة موقوفة من قبل")
    stamp = rules.now()
    m.status, m.retired_by, m.retired_at, m.updated_at = "retired", str(current_user.id), stamp, stamp
    await db.commit()
    return (await _outs(db, [m]))[0]
