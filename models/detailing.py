"""The detailing library (CLM): what the medical rep shows the doctor on the iPad, and what was shown.

* detailing_materials: one approved deck (slides) or video per product, with a version. A change to an
  approved material is a new version (a draft copy); approving it replaces the old one, which stays
  for the reports of the calls that showed it. Nothing is deleted: a material is stopped (retired).
* material_slides: the pages of a material, in order, each with its key message. A video material
  has one slide (the video).
* material_files: the bytes of each slide, kept apart (services/material_storage.py) so they can move
  to a bucket later without touching the rest.
* call_key_messages: each slide shown in a call (2 s or more, or the doctor reacted), with its
  version, start, duration and reaction (locked with the call, services/doctor_calls_schema.py)."""
from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKey, Integer, LargeBinary, SmallInteger, String

from core.database import Base

MATERIAL_TYPES = ("slides", "video")
MATERIAL_STATUSES = ("draft", "approved", "retired")


def _in(col: str, values: tuple) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


class DetailingMaterials(Base):
    __tablename__ = "detailing_materials"
    __table_args__ = (
        CheckConstraint(_in("type", MATERIAL_TYPES), name="ck_detailing_materials_type"),
        CheckConstraint(_in("status", MATERIAL_STATUSES), name="ck_detailing_materials_status"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    family_id = Column(Integer, nullable=True, index=True)  # the first version's id: every version shares it
    item_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    title = Column(String, nullable=False)
    type = Column(String, nullable=False)  # slides | video
    version = Column(Integer, nullable=False, default=1)
    status = Column(String, nullable=False, default="draft")
    active_from = Column(Date, nullable=True)  # NULL = from now on
    active_to = Column(Date, nullable=True)  # NULL = no end
    approved_by = Column(String, nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    retired_by = Column(String, nullable=True)
    retired_at = Column(DateTime(timezone=True), nullable=True)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=True)


class MaterialFiles(Base):
    __tablename__ = "material_files"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    mime = Column(String, nullable=False)
    size = Column(Integer, nullable=False)
    sha256 = Column(String, nullable=False)
    storage = Column(String, nullable=False, default="db")  # db (bytes in data) | later: a bucket key
    data = Column(LargeBinary, nullable=True)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True)


class MaterialSlides(Base):
    __tablename__ = "material_slides"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    material_id = Column(Integer, ForeignKey("detailing_materials.id"), nullable=False, index=True)
    sort_order = Column(SmallInteger, nullable=False)
    key_message = Column(String, nullable=True)
    file_id = Column(Integer, ForeignKey("material_files.id"), nullable=False)


class CallKeyMessages(Base):
    __tablename__ = "call_key_messages"
    __table_args__ = (
        CheckConstraint("reaction IS NULL OR " + _in("reaction", ("positive", "neutral", "negative")), name="ck_call_key_messages_reaction"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    call_id = Column(Integer, ForeignKey("doctor_calls.id"), nullable=False, index=True)
    slide_id = Column(Integer, ForeignKey("material_slides.id"), nullable=False, index=True)
    material_id = Column(Integer, ForeignKey("detailing_materials.id"), nullable=False)
    item_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    version = Column(Integer, nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=True)
    duration_sec = Column(Integer, nullable=False)
    reaction = Column(String, nullable=True)
    sort = Column(SmallInteger, nullable=False)  # the order it was shown in
