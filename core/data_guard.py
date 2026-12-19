"""Nothing is erased for good, and every change says who made it.

Two things hooked on every ORM session (any router, any job), so no query has to remember them:

1. Soft delete. Orders, customers (pharmacies), debt invoices and products have deleted_at /
   deleted_by. A deleted row stays in the database and is hidden from every ORM SELECT (lists,
   reports, the dashboard, the sync, Session.get) by a criteria added here. A query that must see
   deleted rows (the audit screen, restoring an invoice from the Phenix sync) passes
   execution_options(include_deleted=True).

2. Audit log. Every create / edit / delete / status change of the tracked tables is written to
   audit_log in the same transaction: who (the login account of the request, "system" for jobs),
   what, which record, the changed columns before and after. Bulk UPDATE / DELETE statements are
   logged too (with their SQL, since their rows are not loaded).

The columns are added to the existing tables at startup (ensure_columns), idempotently.
"""
import contextvars
import json
import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional, Tuple

from sqlalchemy import event, insert, inspect as sa_inspect, select, text
from sqlalchemy.orm import Session, with_loader_criteria
from sqlalchemy.sql.selectable import Join

from models.app_users import App_users
from models.audit_log import AuditLog
from models.debts import Debts
from models.doctors import Doctors
from models.order_items import Order_items
from models.orders import Orders
from models.payments import Payments
from models.pharmacies import Pharmacies
from models.products import Products
from models.representatives import Representatives
from models.returns import Returns

logger = logging.getLogger(__name__)

SOFT_DELETE_MODELS = (Orders, Pharmacies, Debts, Products)
# a deleted order / invoice is gone from everything (lists, totals, reports, joins)
HIDDEN_EVERYWHERE = (Orders, Debts)
# a deleted customer / product leaves the lists and pickers, but the orders, invoices and sales made
# with it stay whole: hidden only when a query starts from it (its own list, count, get by id),
# never inside a query that starts from orders / items / invoices and joins it
HIDDEN_AS_SUBJECT = (Pharmacies, Products)
AUDITED = {Orders, Order_items, Pharmacies, Doctors, Debts, Products, App_users, Representatives, Payments, Returns}
_HIDDEN = {"password_hash"}  # never copied into the log
_MAX_TEXT = 300  # long values (images as text, long notes) are cut in the log

# ---------- who is acting ----------
_actor: contextvars.ContextVar = contextvars.ContextVar("audit_actor", default=None)
SYSTEM = ("system", "النظام")


def set_actor(user_id: Optional[str], name: Optional[str]) -> None:
    """Called by the auth dependency for every authenticated request."""
    if user_id:
        _actor.set((str(user_id), name or str(user_id)))


def current_actor() -> Tuple[str, str]:
    return _actor.get() or SYSTEM


def actor_label() -> str:
    """For deleted_by / canceled_by: the account's name (its id when it has none)."""
    uid, name = current_actor()
    return name or uid


# ---------- soft delete ----------
def soft_delete(obj) -> None:
    """Mark a record deleted (stamped with who and when); the caller commits."""
    obj.deleted_at = datetime.now(timezone.utc)
    obj.deleted_by = actor_label()


def _not_deleted(cls):
    return cls.deleted_at.is_(None)


_orders_t = Orders.__table__  # core columns: the criteria below is not applied to this subquery itself


def _items_of_live_orders(cls):
    """An order's lines stay with it: hidden while the order is deleted."""
    return ~cls.order_id.in_(select(_orders_t.c.id).where(_orders_t.c.deleted_at.isnot(None)))


def _subject_table(stmt):
    """The table a SELECT starts from (its first FROM, the left end of a join chain)."""
    try:
        froms = stmt.get_final_froms()
    except Exception:
        return None
    if not froms:
        return None
    f = froms[0]
    while isinstance(f, Join):
        f = f.left
    return f


@event.listens_for(Session, "do_orm_execute")
def _on_execute(state):
    if state.is_select:
        if state.is_column_load or state.is_relationship_load or state.execution_options.get("include_deleted", False):
            return
        subject = _subject_table(state.statement)
        state.statement = state.statement.options(
            *[with_loader_criteria(m, _not_deleted, include_aliases=True) for m in HIDDEN_EVERYWHERE],
            *[
                with_loader_criteria(m, _not_deleted, include_aliases=True)
                for m in HIDDEN_AS_SUBJECT
                if subject is m.__table__
            ],
            with_loader_criteria(Order_items, _items_of_live_orders, include_aliases=True),
        )
        return
    if state.is_update or state.is_delete:
        mapper = state.bind_mapper
        if mapper is not None and mapper.class_ in AUDITED:
            _log_bulk(state, mapper)


def _log_bulk(state, mapper) -> None:
    try:
        try:
            sql = str(state.statement.compile(dialect=state.session.get_bind().dialect, compile_kwargs={"literal_binds": True}))
        except Exception:
            sql = str(state.statement)
        uid, name = current_actor()
        state.session.connection().execute(
            insert(AuditLog.__table__),
            [{
                "at": datetime.now(timezone.utc), "actor_id": uid, "actor_name": name,
                "action": "bulk_delete" if state.is_delete else "bulk_update",
                "table_name": mapper.local_table.name, "record_id": None, "before": None,
                "after": json.dumps({"sql": sql[:4000]}, ensure_ascii=False),
            }],
        )
    except Exception:  # the change itself must not fail because of its log line
        logger.warning("Audit log of a bulk statement failed", exc_info=True)


# ---------- audit log ----------
def _plain(v):
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    s = str(v)
    return s if len(s) <= _MAX_TEXT else s[:_MAX_TEXT] + "…"


def _row(state) -> dict:
    """The loaded column values (nothing is loaded from the database for the log)."""
    return {
        a.key: _plain(state.dict.get(a.key))
        for a in state.mapper.column_attrs
        if a.key not in _HIDDEN and a.key in state.dict
    }


def _changes(state) -> Tuple[dict, dict]:
    before, after = {}, {}
    for a in state.mapper.column_attrs:
        h = state.attrs[a.key].history
        if not h.added and not h.deleted:
            continue
        if a.key in _HIDDEN:
            if h.added:
                after["password"] = "تغيّرت"
            continue
        old = _plain(h.deleted[0]) if h.deleted else None
        new = _plain(h.added[0]) if h.added else None
        if old != new:
            before[a.key], after[a.key] = old, new
    return before, after


def _action(before: dict, after: dict) -> str:
    if "is_active" in after:  # services/customer_status.py
        return "reactivate" if after["is_active"] else "deactivate"
    if "deleted_at" in after:
        return "delete" if after["deleted_at"] else "restore"
    if after.get("status") == "canceled" and "canceled_at" in after:
        return "cancel"
    if "status" in after:
        return "status"
    return "update"


@event.listens_for(Session, "before_flush")
def _collect(session, flush_context, instances):
    pending = []
    for obj in session.new:
        if type(obj) in AUDITED:
            pending.append(("create", obj, None, None))
    for obj in session.dirty:
        if type(obj) not in AUDITED:
            continue
        before, after = _changes(sa_inspect(obj))
        if after:
            pending.append((_action(before, after), obj, before, after))
    for obj in session.deleted:
        if type(obj) in AUDITED:
            pending.append(("hard_delete", obj, _row(sa_inspect(obj)), None))
    session.info["_audit_pending"] = pending


@event.listens_for(Session, "after_flush")
def _write(session, flush_context):
    pending = session.info.pop("_audit_pending", None)
    if not pending:
        return
    uid, name = current_actor()
    now = datetime.now(timezone.utc)
    rows = []
    for action, obj, before, after in pending:
        state = sa_inspect(obj)
        if action == "create":
            after = _row(state)
        pk = state.identity or (getattr(obj, "id", None),)
        rows.append({
            "at": now, "actor_id": uid, "actor_name": name, "action": action,
            "table_name": state.mapper.local_table.name,
            "record_id": ",".join(str(p) for p in pk if p is not None) or None,
            "before": json.dumps(before, ensure_ascii=False) if before else None,
            "after": json.dumps(after, ensure_ascii=False) if after else None,
        })
    session.connection().execute(insert(AuditLog.__table__), rows)


# ---------- the new columns on the existing tables ----------
_STATUS_COLS = ["is_active", "deactivation_reason", "deactivation_note", "deactivated_by", "deactivated_at", "reactivate_on"]
_NEW_COLUMNS = {
    "orders": ["deleted_at", "deleted_by", "canceled_at", "canceled_by", "cancel_reason"],
    "pharmacies": ["deleted_at", "deleted_by"] + _STATUS_COLS,
    "doctors": _STATUS_COLS,
    "debts": ["deleted_at", "deleted_by"],
    "products": ["deleted_at", "deleted_by"],
    "coaching_visits": ["doctor_id"],  # a double visit at a doctor (pharmacy_id 0)
    "call_objections": ["slide_id"],  # the slide on screen when the doctor objected
    "call_samples": ["lot_id"],  # the lot out of the rep's sample stock
    "return_items": ["bonus_quantity"],  # free goods returned with an item
    "cycle_week_days": ["shift_split", "evening_area_id"],  # shift_split unused; evening_area_id: a two-shift rep's evening area
}


def _col_type(col: str, pg: bool) -> str:
    if col == "is_active":
        return "BOOLEAN"
    if col == "reactivate_on":
        return "DATE"
    if col.endswith("_id") or col == "bonus_quantity":
        return "INTEGER"
    if col.endswith("_at"):
        return "TIMESTAMP WITH TIME ZONE" if pg else "DATETIME"
    return "VARCHAR"


def ensure_columns(sync_conn) -> None:
    """Add the soft-delete / cancel / deactivation columns to existing tables (a fresh database gets
    them from create_all). Nullable columns, no default: no rewrite of the table, nothing else touched.
    Then the old «حظر» of a pharmacy / doctor becomes a deactivation (services/customer_status.py,
    reason legacy_blocked), once: only rows that never had is_active."""
    insp = sa_inspect(sync_conn)
    pg = sync_conn.dialect.name == "postgresql"
    for table, cols in _NEW_COLUMNS.items():
        if not insp.has_table(table):
            continue
        have = {c["name"] for c in insp.get_columns(table)}
        for col in cols:
            if col in have:
                continue
            exists = " IF NOT EXISTS" if pg else ""
            sync_conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN{exists} "{col}" {_col_type(col, pg)}'))
            logger.info("Added column %s.%s", table, col)
    for table in ("pharmacies", "doctors"):
        if insp.has_table(table) and "status" in {c["name"] for c in sa_inspect(sync_conn).get_columns(table)}:
            sync_conn.execute(text(
                f"UPDATE {table} SET is_active = false, deactivation_reason = 'legacy_blocked', status = 'inactive' "
                "WHERE status = 'blocked' AND is_active IS NULL"))
