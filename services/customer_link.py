"""Debts, payments and credit notes belong to a pharmacy by its id, not by how its name is written.

The three tables came with the customer's name only (that is how the accounting program, Phenix,
sends them). They now carry pharmacy_id too; the name stays on the row for display and is kept equal
to the pharmacy's current name:

- at startup the column is added and every row without a pharmacy_id gets one from its name, when
  exactly one live pharmacy has that name (ensure_link_schema);
- a new or re-named row gets its pharmacy_id when it is saved (the before_flush hook below);
- renaming a pharmacy (or merging a duplicate into it) moves its rows with it — by id, and the rows not
  linked yet by the old name when only this pharmacy has it — and keeps the old name as an alias
  (pharmacy_name_aliases), so the Phenix sync still reads the old spelling as this pharmacy and the old
  name cannot be given to another customer (relink, alias_owner, services.customer_names.pharmacy_index).
"""
import logging
from typing import Dict, Iterable, Optional, Tuple

from sqlalchemy import and_, delete, event, func, inspect as sa_inspect, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from models.activity_logs import Activity_logs
from models.debt_credits import CustomerCredits
from models.debts import Debts
from models.payments import Payments
from models.pharmacies import Pharmacies
from models.pharmacy_name_aliases import PharmacyNameAliases
from models.visits import Visits
from services.customer_names import clean_name, name_sql, normalize_name

logger = logging.getLogger(__name__)

LINKED = (Debts, Payments, CustomerCredits)
_LABELS = {Debts: "debts", Payments: "payments", CustomerCredits: "credits"}
_CHUNK = 500


_ALIAS_READY: set = set()


def ensure_alias_table(sync_conn) -> None:
    """The former-names table, created on first use (startup creates it too); once per engine."""
    key = id(sync_conn.engine)
    if key not in _ALIAS_READY:
        PharmacyNameAliases.__table__.create(sync_conn, checkfirst=True)
        _ALIAS_READY.add(key)


async def _ensure_aliases(db: AsyncSession) -> None:
    await db.run_sync(lambda s: ensure_alias_table(s.connection()))


# ---------- startup: the column, and the rows written before it ----------
def _live_name_ids(conn) -> Dict[str, int]:
    """normalized name -> pharmacy id, for names exactly one live pharmacy has; then former names."""
    cols = {c["name"] for c in sa_inspect(conn).get_columns("pharmacies")}
    where = " WHERE deleted_at IS NULL" if "deleted_at" in cols else ""
    ids: Dict[str, int] = {}
    shared = set()
    for pid, name in conn.execute(text(f"SELECT id, name FROM pharmacies{where}")):
        k = normalize_name(name)
        if not k:
            continue
        if k in ids and ids[k] != pid:
            shared.add(k)
        ids.setdefault(k, pid)
    for k in shared:
        ids.pop(k)
    if sa_inspect(conn).has_table("pharmacy_name_aliases"):
        for pid, key in conn.execute(text("SELECT pharmacy_id, alias_key FROM pharmacy_name_aliases")):
            if key not in shared:
                ids.setdefault(key, pid)
    return ids


def ensure_link_schema(sync_conn) -> None:
    """Add pharmacy_id (nullable, no default: the table is not rewritten) and link the rows that have
    none. Idempotent; a failure is logged and never stops the app (inside a savepoint)."""
    try:
        with sync_conn.begin_nested():
            ensure_alias_table(sync_conn)
            insp = sa_inspect(sync_conn)
            pg = sync_conn.dialect.name == "postgresql"
            tables = [m.__tablename__ for m in LINKED if insp.has_table(m.__tablename__)]
            for t in tables:
                if "pharmacy_id" not in {c["name"] for c in insp.get_columns(t)}:
                    sync_conn.execute(text(f'ALTER TABLE "{t}" ADD COLUMN{" IF NOT EXISTS" if pg else ""} "pharmacy_id" INTEGER'))
                    logger.info("Added column %s.pharmacy_id", t)
                sync_conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_{t}_pharmacy_id" ON "{t}" ("pharmacy_id")'))
            ids = _live_name_ids(sync_conn)
            linked = {}
            for t in tables:
                n = 0
                for (raw,) in sync_conn.execute(text(f'SELECT DISTINCT customer_name FROM "{t}" WHERE pharmacy_id IS NULL')).all():
                    pid = ids.get(normalize_name(raw))
                    if pid is not None:
                        n += sync_conn.execute(
                            text(f'UPDATE "{t}" SET pharmacy_id = :pid WHERE pharmacy_id IS NULL AND customer_name = :raw'),
                            {"pid": pid, "raw": raw},
                        ).rowcount or 0
                linked[t] = n
            if any(linked.values()):
                logger.info("Linked rows to their pharmacy by name: %s", linked)
    except Exception:
        logger.warning("Linking debts/payments to pharmacies failed (the app runs on, by name)", exc_info=True)


# ---------- name -> pharmacy ----------
def _resolve(session: Session, names: Iterable[str]) -> Dict[str, int]:
    """normalized name -> pharmacy id: a live pharmacy's current name when only one has it, else a
    former name (alias). Names matching nothing, or two pharmacies, are left out."""
    keys = sorted({normalize_name(n) for n in names if n and normalize_name(n)})
    found: Dict[str, set] = {}
    for i in range(0, len(keys), _CHUNK):
        part = keys[i:i + _CHUNK]
        key = name_sql(Pharmacies.name)
        for pid, k in session.execute(select(Pharmacies.id, key).where(key.in_(part))).all():
            found.setdefault(k, set()).add(pid)
    ids = {k: next(iter(p)) for k, p in found.items() if len(p) == 1}
    missing = [k for k in keys if k not in found]
    if missing:
        ensure_alias_table(session.connection())
    for i in range(0, len(missing), _CHUNK):
        part = missing[i:i + _CHUNK]
        for pid, k in session.execute(
            select(PharmacyNameAliases.pharmacy_id, PharmacyNameAliases.alias_key).where(PharmacyNameAliases.alias_key.in_(part))
        ).all():
            ids[k] = pid
    return ids


async def resolve_ids(db: AsyncSession, names: Iterable[str]) -> Dict[str, int]:
    names = list(names)
    return await db.run_sync(lambda s: _resolve(s, names))


@event.listens_for(Session, "before_flush")
def _link_rows(session, flush_context, instances):
    """A row saved with a customer name (new, or moved to another name) gets that customer's id."""
    todo = []
    for obj in list(session.new) + list(session.dirty):
        if not isinstance(obj, LINKED) or not obj.customer_name:
            continue
        if obj in session.new:
            if obj.pharmacy_id is None:
                todo.append(obj)
            continue
        attrs = sa_inspect(obj).attrs
        if attrs.customer_name.history.has_changes() and not attrs.pharmacy_id.history.has_changes():
            todo.append(obj)
    if not todo:
        return
    ids = _resolve(session, {o.customer_name for o in todo})
    for obj in todo:
        obj.pharmacy_id = ids.get(normalize_name(obj.customer_name))


# ---------- rename / merge ----------
async def alias_owner(db: AsyncSession, name: Optional[str]) -> Optional[Tuple[int, str]]:
    """(pharmacy id, its current name) when this is a former name of a live pharmacy."""
    key = normalize_name(name)
    if not key:
        return None
    await _ensure_aliases(db)
    row = (
        await db.execute(
            select(Pharmacies.id, Pharmacies.name)
            .join(PharmacyNameAliases, PharmacyNameAliases.pharmacy_id == Pharmacies.id)
            .where(PharmacyNameAliases.alias_key == key)
        )
    ).first()
    return (row[0], row[1]) if row else None


async def _has_table(db: AsyncSession, name: str) -> bool:
    return await db.run_sync(lambda s: sa_inspect(s.connection()).has_table(name))


async def relink(
    db: AsyncSession,
    *,
    src_id: int,
    src_name: Optional[str],
    dst_id: int,
    dst_name: str,
    reason: str,
    actor: Optional[str] = None,
    match_old_name: Optional[bool] = None,
) -> Dict[str, int]:
    """Move what is recorded against pharmacy `src_id` (named `src_name`) to `dst_id` named `dst_name`:
    a rename (src == dst) or a merge. In the caller's transaction (it commits). Rows without a
    pharmacy_id move too when they carry the old name and no other live pharmacy has it
    (`match_old_name` forces it, e.g. a merge of two same-named duplicates). The old name is kept as
    an alias of `dst_id`. Returns how many rows of each kind now carry the new name."""
    await _ensure_aliases(db)
    old_key, new_name = normalize_name(src_name), clean_name(dst_name)
    new_key = normalize_name(new_name)
    if match_old_name is None:
        holders = (
            await db.execute(select(func.count()).select_from(Pharmacies).where(name_sql(Pharmacies.name) == old_key))
        ).scalar_one() if old_key else 0
        match_old_name = holders <= 1
    by_old_name = bool(match_old_name and old_key)

    moved: Dict[str, int] = {}
    for model in LINKED:
        if not await _has_table(db, model.__tablename__):
            continue  # customer_credits is created on first use
        cond = model.pharmacy_id == src_id
        if by_old_name:
            cond = or_(cond, and_(model.pharmacy_id.is_(None), name_sql(model.customer_name) == old_key))
        res = await db.execute(
            update(model).where(cond).values(pharmacy_id=dst_id, customer_name=new_name).execution_options(synchronize_session=False)
        )
        moved[_LABELS[model]] = res.rowcount or 0
    if by_old_name:  # the old visit reports table has the name only
        await db.execute(
            update(Visits).where(name_sql(Visits.customer_name) == old_key).values(customer_name=new_name).execution_options(synchronize_session=False)
        )
    await db.execute(
        update(Activity_logs)
        .where(Activity_logs.pharmacy_id == src_id)
        .values(pharmacy_id=dst_id, pharmacy_name=new_name)
        .execution_options(synchronize_session=False)
    )

    # former names: the old one now points here; the new one is a current name again
    if src_id != dst_id:
        await db.execute(update(PharmacyNameAliases).where(PharmacyNameAliases.pharmacy_id == src_id).values(pharmacy_id=dst_id))
    await db.execute(delete(PharmacyNameAliases).where(PharmacyNameAliases.alias_key == new_key))
    if old_key and old_key != new_key:
        alias = (await db.execute(select(PharmacyNameAliases).where(PharmacyNameAliases.alias_key == old_key))).scalar_one_or_none()
        if alias is None:
            db.add(PharmacyNameAliases(pharmacy_id=dst_id, alias=clean_name(src_name), alias_key=old_key, reason=reason, created_by=actor))
        else:
            alias.pharmacy_id, alias.reason = dst_id, reason
    logger.info("Relinked pharmacy %s «%s» -> %s «%s» (%s): %s", src_id, src_name, dst_id, new_name, reason, moved)
    return moved
