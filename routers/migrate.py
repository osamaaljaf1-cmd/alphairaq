import logging
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from core.database import get_db
from services.access import require_admin
from schemas.auth import UserResponse
from dependencies.auth import get_current_user

logger = logging.getLogger(__name__)

from services.feature_permissions import FEATURES, default_for_seed

router = APIRouter(prefix="/api/v1/migrate", tags=["migrate"])

# Whitelist of allowed table names and column definitions for migration safety
ALLOWED_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "doctors": [
        ("customer_number", "VARCHAR"),
        ("area", "VARCHAR"),
        ("area_id", "INTEGER"),
        ("representative_id", "INTEGER"),
        ("status", "VARCHAR"),
        ("doctor_class", "VARCHAR"),
    ],
    "pharmacies": [
        ("customer_number", "VARCHAR"),
        ("area_id", "INTEGER"),
        ("representative_id", "INTEGER"),
        ("status", "VARCHAR"),
        ("credit_limit", "FLOAT"),
    ],
    "agreements": [
        ("bonus_qty_threshold", "INTEGER"),
        ("bonus_qty", "INTEGER"),
    ],
    "order_items": [
        ("gift_qty", "INTEGER DEFAULT 0"),
        ("has_deal", "BOOLEAN DEFAULT FALSE"),
    ],
    "orders": [
        ("manager_approved_at", "TIMESTAMP WITH TIME ZONE"),
        ("manager_approved_by", "VARCHAR"),
        ("accounting_approved_at", "TIMESTAMP WITH TIME ZONE"),
        ("accounting_approved_by", "VARCHAR"),
        ("printed_at", "TIMESTAMP WITH TIME ZONE"),
        ("printed_by", "VARCHAR"),
        ("delivered_at", "TIMESTAMP WITH TIME ZONE"),
        ("delivered_by", "VARCHAR"),
    ],
    "permissions": [
        ("can_import", "BOOLEAN DEFAULT FALSE"),
        ("can_export", "BOOLEAN DEFAULT FALSE"),
    ],
    "activity_logs": [
        ("item_id", "INTEGER"),
        ("item_name", "VARCHAR"),
        ("latitude", "FLOAT"),
        ("longitude", "FLOAT"),
    ],
    "payments": [
        ("rep_name", "VARCHAR"),
        ("receipt_image", "TEXT"),
        ("receipt_captured_at", "TIMESTAMP WITH TIME ZONE"),
        ("status", "VARCHAR"),
        ("canceled_at", "TIMESTAMP WITH TIME ZONE"),
        ("canceled_by", "VARCHAR"),
        ("cancel_reason", "VARCHAR"),
        ("handed_over", "BOOLEAN"),
        ("handed_over_at", "TIMESTAMP WITH TIME ZONE"),
        ("handed_over_by", "VARCHAR"),
    ],
}

# Allowed table names for validation
ALLOWED_TABLE_NAMES = frozenset(ALLOWED_MIGRATIONS.keys())

# Allowed column name pattern (alphanumeric + underscore only)
import re
SAFE_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

# Allowed SQL types for column definitions
ALLOWED_SQL_TYPES = frozenset([
    "VARCHAR",
    "INTEGER",
    "FLOAT",
    "BOOLEAN",
    "TEXT",
    "TIMESTAMP WITH TIME ZONE",
    "INTEGER DEFAULT 0",
    "BOOLEAN DEFAULT FALSE",
])


def _validate_identifier(name: str) -> bool:
    """Validate that an identifier is safe (alphanumeric + underscore only)."""
    return bool(SAFE_IDENTIFIER_RE.match(name)) and len(name) <= 64


def _build_alter_sql(table_name: str, col_name: str, col_type: str) -> str | None:
    """Build a safe ALTER TABLE SQL statement using whitelisted values only."""
    if table_name not in ALLOWED_TABLE_NAMES:
        return None
    if not _validate_identifier(col_name):
        return None
    if col_type not in ALLOWED_SQL_TYPES:
        return None
    # All values are from the hardcoded whitelist, safe to interpolate
    return f'ALTER TABLE "{table_name}" ADD COLUMN "{col_name}" {col_type}'


@router.post("/add_columns")
async def add_missing_columns(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await require_admin(db, current_user, strict=True)
    """Add missing columns to all tables and create messages table"""
    results = []

    for table_name, columns in ALLOWED_MIGRATIONS.items():
        for col_name, col_type in columns:
            sql = _build_alter_sql(table_name, col_name, col_type)
            if sql is None:
                results.append(f"{table_name}.{col_name}: skipped (validation failed)")
                continue
            try:
                await db.execute(text(sql))
                await db.commit()
                results.append(f"{table_name}.{col_name}: added")
            except Exception as e:
                await db.rollback()
                if "already exists" in str(e).lower() or "duplicate" in str(e).lower():
                    results.append(f"{table_name}.{col_name}: already exists")
                else:
                    results.append(f"{table_name}.{col_name}: error - {str(e)}")

    # Set default status for existing records using parameterized queries
    try:
        await db.execute(
            text("UPDATE doctors SET status = :status WHERE status IS NULL"),
            {"status": "active"},
        )
        await db.execute(
            text("UPDATE pharmacies SET status = :status WHERE status IS NULL"),
            {"status": "active"},
        )
        await db.commit()
        results.append("default status set to 'active' for existing records")
    except Exception as e:
        await db.rollback()
        results.append(f"default status error: {str(e)}")

    # Backfill: existing pharmacies created before the credit-limit feature
    # existed get the same 1,000,000 default new ones get.
    try:
        await db.execute(
            text("UPDATE pharmacies SET credit_limit = :limit WHERE credit_limit IS NULL"),
            {"limit": 1_000_000},
        )
        await db.commit()
        results.append("pharmacies.credit_limit backfilled to 1,000,000 for existing records")
    except Exception as e:
        await db.rollback()
        results.append(f"credit_limit backfill error: {str(e)}")

    # Backfill: payments recorded before the cash-handover feature existed
    # are treated as already settled (handed_over=TRUE), not as newly-pending
    # rep collections. Only rows genuinely created after this point via
    # POST /debts/pay are meant to start out pending (handed_over=FALSE).
    try:
        await db.execute(
            text("UPDATE payments SET handed_over = TRUE WHERE handed_over IS NULL")
        )
        await db.commit()
        results.append("payments.handed_over backfilled to TRUE for pre-existing rows")
    except Exception as e:
        await db.rollback()
        results.append(f"payments.handed_over backfill error: {str(e)}")

    # Create messages table if not exists (static DDL, no user input)
    try:
        await db.execute(text("""
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                user_id VARCHAR NOT NULL,
                doctor_id INTEGER NOT NULL,
                pharmacy_id INTEGER,
                product_id INTEGER,
                return_id INTEGER,
                order_id INTEGER,
                message_type VARCHAR NOT NULL DEFAULT 'whatsapp',
                message_content TEXT NOT NULL,
                doctor_phone VARCHAR,
                doctor_name VARCHAR,
                product_name VARCHAR,
                pharmacy_name VARCHAR,
                status VARCHAR DEFAULT 'sent',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """))
        await db.commit()
        results.append("messages table: created or already exists")
    except Exception as e:
        await db.rollback()
        results.append(f"messages table: error - {str(e)}")

    # Create custom_roles table if not exists (static DDL, no user input)
    try:
        await db.execute(text("""
            CREATE TABLE IF NOT EXISTS custom_roles (
                id SERIAL PRIMARY KEY,
                name VARCHAR NOT NULL UNIQUE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """))
        await db.commit()
        results.append("custom_roles table: created or already exists")
    except Exception as e:
        await db.rollback()
        results.append(f"custom_roles table: error - {str(e)}")

    # Create rep_targets table if not exists (static DDL, no user input)
    try:
        await db.execute(text("""
            CREATE TABLE IF NOT EXISTS rep_targets (
                id SERIAL PRIMARY KEY,
                representative_id INTEGER NOT NULL,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                product_id INTEGER,
                target_qty FLOAT,
                target_amount FLOAT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """))
        await db.commit()
        results.append("rep_targets table: created or already exists")
    except Exception as e:
        await db.rollback()
        results.append(f"rep_targets table: error - {str(e)}")

    # Create debt_return_applications table if not exists (static DDL, no user input)
    try:
        await db.execute(text("""
            CREATE TABLE IF NOT EXISTS debt_return_applications (
                id SERIAL PRIMARY KEY,
                user_id VARCHAR NOT NULL,
                return_id INTEGER NOT NULL,
                debt_id INTEGER NOT NULL,
                amount_applied FLOAT NOT NULL,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """))
        await db.commit()
        results.append("debt_return_applications table: created or already exists")
    except Exception as e:
        await db.rollback()
        results.append(f"debt_return_applications table: error - {str(e)}")

    return {"results": results}


# Hardcoded list of roles and pages for permission seeding
_SEED_ROLES = ("admin", "manager", "rep", "accounting", "delivery", "printing", "scientific", "sales")
_SEED_PAGES = (
    "dashboard", "orders", "returns", "agreements", "target", "customers",
    "items", "map", "chat", "admin_users", "permissions", "areas",
    "rep_operations", "doctor_visits", "pharmacy_visits", "debts",
    "rep_activity_map", "rep_areas", "coaching", "rep_evaluation", "cycle_plan", "campaigns", "reports",
    "audit_log", "representatives",
)

# A newly added page starts out with the same rights each role already has on
# another page, so nobody loses access they had before the page was split off.
_INHERIT_FROM = {"rep_areas": "permissions", "coaching": "target", "cycle_plan": "target", "representatives": "admin_users"}

# Action permissions (services/feature_permissions): seeded with what each role could already do
_FEATURE_PAGES = tuple(FEATURES)

# Pages that should have can_view=True for ALL roles by default
_DEFAULT_VIEW_ALL_PAGES = frozenset({"doctor_visits", "pharmacy_visits"})

# Pages a few roles see from the start (the admin always does); the rest get them in the matrix
_DEFAULT_VIEW_ROLES = {"rep_evaluation": frozenset({"manager"})}


@router.post("/seed-permissions")
async def seed_permissions(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """
    Seed missing permission records for all role+page combinations.
    Only inserts rows that don't already exist (idempotent).
    Admin role gets can_view=True by default for all pages.
    doctor_visits and pharmacy_visits get can_view=True for ALL roles.

    Does one SELECT to see what already exists, then a single bulk INSERT for
    whatever is missing, instead of a round trip per role/page combo (this
    endpoint is called on every /permissions page load, so 100+ sequential
    queries was adding tens of seconds to the page load).
    """
    # It writes the permission matrix: any logged-in user used to be able to call it.
    await require_admin(db, current_user, strict=True)
    return {"success": True, "results": await seed_missing_permissions(db)}


async def seed_missing_permissions(db: AsyncSession) -> list:
    """Insert the permission rows missing for any role + page (existing rows are never changed).
    Runs at startup too, so a new page opens for the admin without first visiting the Permissions
    page (the frontend shows a page only when its row says can_view)."""
    results = []

    # Custom roles (added via /api/v1/custom-roles) also need a row per page —
    # this matters when a new page is added later and this endpoint re-runs.
    all_roles = list(_SEED_ROLES)
    try:
        custom_result = await db.execute(text("SELECT name FROM custom_roles"))
        all_roles.extend(row[0] for row in custom_result.fetchall())
    except Exception:
        pass  # custom_roles table not migrated yet on this environment

    existing_result = await db.execute(
        text("SELECT role, page, can_view, can_add, can_edit, can_delete, can_import, can_export FROM permissions")
    )
    existing_rows = existing_result.fetchall()
    existing_pairs = {(row[0], row[1]) for row in existing_rows}
    flags_by_pair = {
        (row[0], row[1]): {
            "can_view": bool(row[2]), "can_add": bool(row[3]), "can_edit": bool(row[4]),
            "can_delete": bool(row[5]), "can_import": bool(row[6]), "can_export": bool(row[7]),
        }
        for row in existing_rows
    }

    def _defaults(role: str, page: str) -> dict:
        if page in FEATURES:
            allowed = default_for_seed(role, page, flags_by_pair)
            return {
                "can_view": allowed, "can_add": False, "can_edit": allowed, "can_delete": False,
                "can_import": False, "can_export": False,
            }
        inherited = flags_by_pair.get((role, _INHERIT_FROM.get(page, "")))
        if inherited is not None:
            return dict(inherited)
        return {
            "can_view": role == "admin" or page in _DEFAULT_VIEW_ALL_PAGES or role in _DEFAULT_VIEW_ROLES.get(page, ()),
            "can_add": False, "can_edit": False, "can_delete": False,
            "can_import": False, "can_export": False,
        }

    to_insert = [
        {"role": role, "page": page, **_defaults(role, page)}
        for role in all_roles
        for page in _SEED_PAGES + _FEATURE_PAGES
        if (role, page) not in existing_pairs
    ]

    # Importing debts used to ride on "add" (and the page showed the button to everyone).
    # It is now the "import" checkbox. Once, give it to the roles that could import
    # before and manage the debts (add + edit), so the daily import keeps working;
    # a marker row records that this ran, so later changes in the matrix are kept.
    marker = ("__migrations__", "debts_import_from_add")
    if marker not in existing_pairs:
        try:
            await db.execute(
                text("UPDATE permissions SET can_import = :on WHERE page = 'debts' AND can_add = :on AND can_edit = :on AND (can_import IS NULL OR can_import = :off)"),
                {"on": True, "off": False},
            )
            await db.execute(
                text(
                    "INSERT INTO permissions (role, page, can_view, can_add, can_edit, can_delete, can_import, can_export) "
                    "VALUES (:role, :page, :off, :off, :off, :off, :off, :off)"
                ),
                {"role": marker[0], "page": marker[1], "off": False},
            )
            await db.commit()
            results.append("debts import: granted to roles with add+edit on debts (one-time)")
        except Exception as e:
            await db.rollback()
            results.append(f"debts import backfill error: {str(e)}")

    if to_insert:
        try:
            await db.execute(
                text(
                    "INSERT INTO permissions (role, page, can_view, can_add, can_edit, can_delete, can_import, can_export) "
                    "VALUES (:role, :page, :can_view, :can_add, :can_edit, :can_delete, :can_import, :can_export)"
                ),
                to_insert,
            )
            await db.commit()
            results.extend(
                f"{item['role']}/{item['page']}: added (can_view={item['can_view']})"
                for item in to_insert
            )
        except Exception as e:
            await db.rollback()
            results.append(f"bulk insert error: {str(e)}")
    else:
        results.append("All permission records already exist")

    return results


@router.post("/grant-visit-permissions")
async def grant_visit_permissions(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    """
    Grant can_view=True for doctor_visits and pharmacy_visits to ALL existing roles.
    This updates existing permission records that have can_view=False, and creates
    missing records for any role that doesn't have them yet.
    Idempotent - safe to call multiple times.
    """
    # It writes the permission matrix: any logged-in user used to be able to call it.
    await require_admin(db, current_user, strict=True)
    results = []

    # Step 1: Update existing records where can_view is False
    for page in ("doctor_visits", "pharmacy_visits"):
        try:
            update_result = await db.execute(
                text(
                    "UPDATE permissions SET can_view = true "
                    "WHERE page = :page AND (can_view = false OR can_view IS NULL)"
                ),
                {"page": page},
            )
            await db.commit()
            count = update_result.rowcount
            if count > 0:
                results.append(f"{page}: updated {count} roles to can_view=true")
            else:
                results.append(f"{page}: all roles already have can_view=true")
        except Exception as e:
            await db.rollback()
            results.append(f"{page}: update error - {str(e)}")

    # Step 2: Create missing records for roles that don't have these pages at all
    for role in _SEED_ROLES:
        for page in ("doctor_visits", "pharmacy_visits"):
            try:
                check = await db.execute(
                    text("SELECT id FROM permissions WHERE role = :role AND page = :page LIMIT 1"),
                    {"role": role, "page": page},
                )
                if check.scalar_one_or_none():
                    continue  # Already exists

                await db.execute(
                    text(
                        "INSERT INTO permissions (role, page, can_view, can_add, can_edit, can_delete, can_import, can_export) "
                        "VALUES (:role, :page, true, false, false, false, false, false)"
                    ),
                    {"role": role, "page": page},
                )
                await db.commit()
                results.append(f"{role}/{page}: created with can_view=true")
            except Exception as e:
                await db.rollback()
                if "duplicate" in str(e).lower():
                    continue
                results.append(f"{role}/{page}: insert error - {str(e)}")

    return {"success": True, "results": results}


@router.post("/backfill-area-ids")
async def backfill_area_ids(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await require_admin(db, current_user, strict=True)
    """One-time bridge for the new area-based visibility restriction: pharmacies
    and doctors only ever had a free-text `area` string, unrelated to the
    `areas` table used by the rep-area assignment feature. For every
    pharmacy/doctor with a non-empty `area` and no `area_id` yet, find (or
    create, as a new top-level area) a matching row in `areas` by
    case/whitespace-insensitive name match, and link it via `area_id`.
    Idempotent — safe to re-run; only touches rows where area_id IS NULL.

    Batched rather than one row at a time: with several thousand customers
    the original row-by-row version was slow enough to hit the platform's
    upstream request timeout mid-run, and since it only committed once at
    the very end of each table's loop, a cut-off request lost all of that
    table's progress. Now new areas are created in one pass and every row's
    area_id is written via a single multi-row UPDATE per table.
    """
    results = []

    try:
        existing_areas_result = await db.execute(text("SELECT id, name FROM areas"))
        name_to_id = {
            (row[1] or "").strip().lower(): row[0] for row in existing_areas_result.fetchall()
        }

        for table in ("pharmacies", "doctors"):
            rows_result = await db.execute(
                text(
                    f'SELECT id, area FROM "{table}" '
                    f"WHERE area_id IS NULL AND area IS NOT NULL AND trim(area) != ''"
                )
            )
            rows = rows_result.fetchall()

            # Pass 1: create any missing areas (one insert per distinct new name)
            created_areas = 0
            seen_new: set[str] = set()
            for _, area_name in rows:
                key = (area_name or "").strip().lower()
                if not key or key in name_to_id or key in seen_new:
                    continue
                seen_new.add(key)
                insert_result = await db.execute(
                    text("INSERT INTO areas (name, parent_area_id) VALUES (:name, NULL) RETURNING id"),
                    {"name": area_name.strip()},
                )
                name_to_id[key] = insert_result.scalar_one()
                created_areas += 1

            # Pass 2: one batched UPDATE for every row instead of one round-trip each
            updates = [
                {"row_id": row_id, "area_id": name_to_id[(area_name or "").strip().lower()]}
                for row_id, area_name in rows
                if (area_name or "").strip()
            ]
            if updates:
                await db.execute(
                    text(f'UPDATE "{table}" SET area_id = :area_id WHERE id = :row_id'),
                    updates,
                )
            await db.commit()
            results.append(
                f"{table}: linked {len(updates)} rows to areas ({created_areas} new areas created)"
            )
    except Exception as e:
        await db.rollback()
        results.append(f"backfill error: {str(e)}")

    return {"success": True, "results": results}


# Hardcoded ids of known test/seed payment rows, identified by inspection:
# customer_name literally "TEST - احذف بعد الاختبار", a note reading
# "اختبار تلقائي من Claude - سيتم إلغاؤه فوراً" that was never actually
# canceled, and a batch of round-number seed payments (id 1-3) sharing the
# same admin user_id, null rep_name, and zero applied invoices. These are
# exactly what was inflating the cash-handover "confirmed" total with
# non-existent money. One-time cleanup, not a general-purpose endpoint.
# User-confirmed before running.
TEST_PAYMENT_IDS = [1, 2, 3, 4, 5, 6, 7]


@router.post("/cleanup-test-payments")
async def cleanup_test_payments(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(get_current_user),
):
    await require_admin(db, current_user, strict=True)
    """Cancel the known test/seed payment rows so they stop counting toward
    the cash-handover confirmed_total. Idempotent: already-canceled rows are
    skipped. None of these rows have any applied_invoices, so canceling them
    cannot affect any real debt balance."""
    results = []
    try:
        result = await db.execute(
            text(
                "UPDATE payments SET status = 'canceled', canceled_at = NOW(), "
                "canceled_by = 'cleanup', cancel_reason = 'بيانات تجريبية' "
                "WHERE id = ANY(:ids) AND (status IS NULL OR status != 'canceled') "
                "RETURNING id"
            ),
            {"ids": TEST_PAYMENT_IDS},
        )
        canceled_ids = [row[0] for row in result.fetchall()]
        await db.commit()
        results.append(f"canceled test payments: {canceled_ids}")
    except Exception as e:
        await db.rollback()
        results.append(f"cleanup error: {str(e)}")

    return {"success": True, "results": results}