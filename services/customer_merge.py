"""Merging a duplicate customer: everything recorded against it moves to the one that stays.

routers/pharmacy_merge.py moves the main records itself (orders, returns, messages, agreements, visit
reports, debts, payments). This module moves the rest, found in the live database rather than listed
by hand, so a table added later is not forgotten: every table with a `pharmacy_id` (`doctor_id`)
column, and every table with `kind` + `customer_id` (kind 'pharmacy' / 'doctor').

A table that allows one row per customer (a unique key holding the customer column, e.g. the
location, the classification, one day's plan item) keeps the row of the customer that stays; the
duplicate's row is left on the duplicate (which is soft-deleted, never erased) and counted as `kept`.
Name copies on the moved rows (pharmacy_name / doctor_name, customer_name next to a kind) take the
kept customer's name.
"""
import json
import logging
from datetime import datetime, timezone
from typing import Dict, List, Tuple

from sqlalchemy import inspect as sa_inspect, insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.data_guard import current_actor
from models.audit_log import AuditLog

logger = logging.getLogger(__name__)

# moved by the router itself, or never per customer
_SKIP = {
    "pharmacies", "doctors", "pharmacy_name_aliases", "audit_log",
    "orders", "returns", "messages", "agreements", "activity_logs", "debts", "payments", "visits",
}


def _plan(sync_conn, kind: str) -> List[dict]:
    """The tables to move: {table, col, kind_col (or None), name_col (or None), uniques: [[other cols]]}."""
    insp = sa_inspect(sync_conn)
    id_col = "pharmacy_id" if kind == "pharmacy" else "doctor_id"
    name_col = "pharmacy_name" if kind == "pharmacy" else "doctor_name"
    plan = []
    for table in insp.get_table_names():
        if table in _SKIP:
            continue
        cols = {c["name"] for c in insp.get_columns(table)}
        if "id" not in cols:
            continue
        if id_col in cols:
            col, kind_col, names = id_col, None, name_col if name_col in cols else None
        elif {"kind", "customer_id"} <= cols:
            col, kind_col, names = "customer_id", "kind", "customer_name" if "customer_name" in cols else None
        else:
            continue
        uniques = [u["column_names"] for u in insp.get_unique_constraints(table)]
        uniques += [ix["column_names"] for ix in insp.get_indexes(table) if ix.get("unique")]
        uniques = [[c for c in u if c != col] for u in uniques if col in u]
        plan.append({"table": table, "col": col, "kind_col": kind_col, "name_col": names, "uniques": uniques})
    return plan


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _move(sync_conn, kind: str, src: int, dst: int, dst_name: str, dry_run: bool) -> Tuple[Dict[str, int], Dict[str, int]]:
    moved: Dict[str, int] = {}
    kept: Dict[str, int] = {}
    pg = sync_conn.dialect.name == "postgresql"
    if pg and not dry_run:  # the doctor-call guard lets a merge move a frozen call's doctor
        sync_conn.execute(text("SELECT set_config('app.merge', 'on', true)"))
    for p in _plan(sync_conn, kind):
        t, col = _q(p["table"]), _q(p["col"])
        where = f"{col} = :src" + (f" AND {_q(p['kind_col'])} = :kind" if p["kind_col"] else "")
        params = {"src": src, "dst": dst, "kind": kind, "name": dst_name}
        sets = f"{col} = :dst" + (f", {_q(p['name_col'])} = :name" if p["name_col"] else "")
        if not p["uniques"]:
            n = sync_conn.execute(text(f"SELECT count(*) FROM {t} WHERE {where}"), params).scalar() or 0
            if n and not dry_run:
                sync_conn.execute(text(f"UPDATE {t} SET {sets} WHERE {where}"), params)
            if n:
                moved[p["table"]] = n
            continue
        others = sorted({c for u in p["uniques"] for c in u})
        rows = sync_conn.execute(
            text(f"SELECT id{''.join(', ' + _q(c) for c in others)} FROM {t} WHERE {where}"), params
        ).mappings().all()
        for row in rows:
            clash = False
            for u in p["uniques"]:
                cond = f"{col} = :dst" + "".join(f" AND {_q(c)} IS NOT DISTINCT FROM :u_{c}" for c in u)
                if sync_conn.dialect.name == "sqlite":
                    cond = cond.replace("IS NOT DISTINCT FROM", "IS")
                if sync_conn.execute(text(f"SELECT 1 FROM {t} WHERE {cond} LIMIT 1"), {"dst": dst, **{f"u_{c}": row[c] for c in u}}).first():
                    clash = True
                    break
            if clash:
                kept[p["table"]] = kept.get(p["table"], 0) + 1
                continue
            moved[p["table"]] = moved.get(p["table"], 0) + 1
            if not dry_run:
                sync_conn.execute(text(f"UPDATE {t} SET {sets} WHERE id = :rid"), {**params, "rid": row["id"]})
    if pg and not dry_run:
        sync_conn.execute(text("SELECT set_config('app.merge', 'off', true)"))
    return moved, kept


async def move_the_rest(
    db: AsyncSession, *, kind: str, src_id: int, src_name: str, dst_id: int, dst_name: str, dry_run: bool
) -> Tuple[Dict[str, int], Dict[str, int]]:
    """Move (or with dry_run count) the rows of the other tables; returns (moved, kept) per table.
    In the caller's transaction; the merge itself is written to the audit log."""
    moved, kept = await db.run_sync(lambda s: _move(s.connection(), kind, src_id, dst_id, dst_name, dry_run))
    if not dry_run:
        uid, actor = current_actor()
        await db.execute(
            insert(AuditLog.__table__),
            [{
                "at": datetime.now(timezone.utc), "actor_id": uid, "actor_name": actor, "action": "merge",
                "table_name": "pharmacies" if kind == "pharmacy" else "doctors", "record_id": str(dst_id),
                "before": json.dumps({"removed_id": src_id, "removed_name": src_name}, ensure_ascii=False),
                "after": json.dumps({"kept_name": dst_name, "moved": moved, "left_on_duplicate": kept}, ensure_ascii=False),
            }],
        )
        logger.info("Merge %s %s -> %s: moved %s, left on the duplicate %s", kind, src_id, dst_id, moved, kept)
    return moved, kept
