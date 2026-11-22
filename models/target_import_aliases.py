"""A name used in a target Excel file and what it means here: «Atrorvastatin 40mg» = product 12,
«مصطفى احمد الجبوري» = representative 7. Saved when the user links it by hand during an import, so the
next file with the same spelling matches by itself."""
from core.database import Base
from sqlalchemy import Column, Integer, String, UniqueConstraint


class Target_import_aliases(Base):
    __tablename__ = "target_import_aliases"
    __table_args__ = (UniqueConstraint("kind", "alias", name="uq_target_import_alias"), {"extend_existing": True})

    id = Column(Integer, primary_key=True, index=True, autoincrement=True, nullable=False)
    kind = Column(String, nullable=False)  # product | rep
    alias = Column(String, nullable=False)  # the name as written in the file, normalized
    target_id = Column(Integer, nullable=False)
