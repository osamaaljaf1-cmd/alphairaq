"""Where the bytes of the detailing slides live. Today: in the database (material_files.data), like the
chat attachments. Everything else only knows a file id, so moving to a bucket later changes this file
alone (store the key in material_files, the bytes in the bucket)."""
import hashlib
from datetime import datetime, timezone
from typing import Optional, Tuple

from fastapi import HTTPException, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from models.detailing import MaterialFiles

MB = 1024 * 1024
LIMITS = {"image": 1 * MB, "video": 30 * MB}
IMAGE_MIMES = ("image/jpeg", "image/png", "image/webp")
VIDEO_MIMES = ("video/mp4", "video/quicktime")


def sniff(head: bytes) -> Optional[str]:
    """The real kind of a file from its first bytes (the browser's content type can lie)."""
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":
        return "video/quicktime" if head[8:10] == b"qt" else "video/mp4"
    return None


async def read_upload(file: UploadFile, kind: str) -> Tuple[bytes, str]:
    """The bytes and mime of an uploaded slide (kind image / video), or a 413 / 422."""
    limit = LIMITS[kind]
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail=f"الملف أكبر من {limit // MB} ميغابايت")
    if not data:
        raise HTTPException(status_code=422, detail="الملف فارغ")
    mime = sniff(data[:16])
    allowed = IMAGE_MIMES if kind == "image" else VIDEO_MIMES
    if mime not in allowed:
        raise HTTPException(status_code=422, detail="الصور JPG أو PNG أو WEBP، والفيديو MP4 أو MOV")
    return data, mime


async def save(db: AsyncSession, data: bytes, mime: str, user_id: str) -> MaterialFiles:
    row = MaterialFiles(mime=mime, size=len(data), sha256=hashlib.sha256(data).hexdigest(), storage="db", data=data,
                        created_by=user_id, created_at=datetime.now(timezone.utc))
    db.add(row)
    await db.flush()
    return row


async def load(db: AsyncSession, file_id: int) -> Tuple[bytes, str, str]:
    row = await db.get(MaterialFiles, file_id)
    if row is None or row.data is None:
        raise HTTPException(status_code=404, detail="الملف غير موجود")
    return row.data, row.mime, row.sha256


async def drop(db: AsyncSession, file_id: int) -> None:
    """Remove the bytes of a slide that never left a draft (no iPad ever had it)."""
    row = await db.get(MaterialFiles, file_id)
    if row is not None:
        await db.delete(row)
