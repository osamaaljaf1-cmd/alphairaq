"""Startup step of the doctor calls (core/database.initialize_database, after create_all):

* seeds the objection list once (the manager edits it later);
* copies doctor_pharmacy_links into doctor_pharmacies (rows not there yet), so the switch loses
  nothing; the old table is left alone (it is dropped later, by hand, once confirmed empty);
* on Postgres, the second guard of the rules the API already enforces:
  - doctor calls and their audit rows are never deleted;
  - a submitted call is frozen: the only change is a manager's unlock (status back to saved);
    first_submitted_at never changes once set; a cancelled call never changes;
  - the parts (products, objections, samples, slides shown, the doctor's signature) of a submitted /
    cancelled call cannot be added, changed or removed (a draft's can);
  - the sample stock ledger (sample_transactions) is only ever added to: a correction is a new row;
  - no call in the future (the call's day after today in Baghdad).
  A customer merge moves the doctor of every call (services/customer_merge.py sets app.merge).

Each step runs in its own savepoint: a failure is logged and never stops the server."""
import logging

from sqlalchemy import inspect as sa_inspect, text

logger = logging.getLogger(__name__)

OBJECTIONS = (
    ("price", "Price"),
    ("alternative_available", "Alternative Available"),
    ("needs_clinical_studies", "Needs Clinical Studies"),
    ("side_effects", "Side Effects"),
    ("other", "Other"),
)
CHILDREN = ("call_products", "call_objections", "call_samples", "call_key_messages", "call_signatures")
LEDGER = ("sample_transactions",)  # only ever added to
NO_DELETE = ("doctor_calls", "call_audit_log")

_FUNCTIONS = [
    """CREATE OR REPLACE FUNCTION doctor_calls_no_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'doctor calls are never deleted; cancel the call instead';
END $$""",
    """CREATE OR REPLACE FUNCTION doctor_calls_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.planned_date > (now() AT TIME ZONE INTERVAL '+03:00')::date THEN  -- Baghdad, no DST
    RAISE EXCEPTION 'a call cannot be in the future';
  END IF;
  IF TG_OP = 'INSERT' THEN
    RETURN NEW;
  END IF;
  IF coalesce(current_setting('app.merge', true), '') = 'on' THEN
    RETURN NEW;  -- a customer merge moves the doctor; nothing else changes
  END IF;
  IF OLD.first_submitted_at IS NOT NULL AND NEW.first_submitted_at IS DISTINCT FROM OLD.first_submitted_at THEN
    RAISE EXCEPTION 'first_submitted_at never changes';
  END IF;
  IF OLD.status = 'cancelled' THEN
    RAISE EXCEPTION 'a cancelled call cannot change';
  END IF;
  IF OLD.status = 'submitted' THEN
    IF NEW.status <> 'saved'
       OR (NEW.doctor_id, NEW.rep_id, NEW.user_id, NEW.planned_date, NEW.call_type, NEW.notes,
           NEW.check_in_lat, NEW.check_in_lng, NEW.check_in_accuracy_m, NEW.check_in_at,
           NEW.submit_lat, NEW.submit_lng, NEW.submit_at, NEW.submitted_at, NEW.distance_to_doctor_m,
           NEW.manager_id, NEW.flags, NEW.is_late, NEW.client_uuid, NEW.activity_log_id,
           NEW.visit_purpose, NEW.pharmacy_id, NEW.pharmacy_name)
          IS DISTINCT FROM
          (OLD.doctor_id, OLD.rep_id, OLD.user_id, OLD.planned_date, OLD.call_type, OLD.notes,
           OLD.check_in_lat, OLD.check_in_lng, OLD.check_in_accuracy_m, OLD.check_in_at,
           OLD.submit_lat, OLD.submit_lng, OLD.submit_at, OLD.submitted_at, OLD.distance_to_doctor_m,
           OLD.manager_id, OLD.flags, OLD.is_late, OLD.client_uuid, OLD.activity_log_id,
           OLD.visit_purpose, OLD.pharmacy_id, OLD.pharmacy_name) THEN
      RAISE EXCEPTION 'a submitted call cannot be edited; a manager unlocks it first';
    END IF;
  END IF;
  RETURN NEW;
END $$""",
    """CREATE OR REPLACE FUNCTION sample_ledger_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'the sample stock ledger is only added to; record a reversing row instead';
END $$""",
    """CREATE OR REPLACE FUNCTION doctor_call_child_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE st VARCHAR;
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.call_id IS DISTINCT FROM OLD.call_id THEN
    RAISE EXCEPTION 'a part of a call cannot move to another call';
  END IF;
  SELECT status INTO st FROM doctor_calls WHERE id = (CASE WHEN TG_OP = 'DELETE' THEN OLD.call_id ELSE NEW.call_id END);
  IF st IN ('submitted', 'cancelled') THEN
    RAISE EXCEPTION 'the call is locked (%)', st;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END $$""",
]


def _triggers() -> list:
    out = []
    for t in NO_DELETE:
        out.append((t, f"trg_{t}_no_delete", f"BEFORE DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION doctor_calls_no_delete()"))
    out.append(("doctor_calls", "trg_doctor_calls_guard",
                "BEFORE INSERT OR UPDATE ON doctor_calls FOR EACH ROW EXECUTE FUNCTION doctor_calls_guard()"))
    for t in CHILDREN:
        out.append((t, f"trg_{t}_lock", f"BEFORE INSERT OR UPDATE OR DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION doctor_call_child_guard()"))
    for t in LEDGER:
        out.append((t, f"trg_{t}_frozen", f"BEFORE UPDATE OR DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION sample_ledger_frozen()"))
    return out


def _step(sync_conn, name: str, fn) -> None:
    try:
        with sync_conn.begin_nested():
            fn()
    except Exception as e:  # never stop the server for this
        logger.error("doctor calls schema step %s failed: %s", name, e)


def ensure_doctor_calls_schema(sync_conn) -> None:
    insp = sa_inspect(sync_conn)
    if not insp.has_table("doctor_calls"):
        return
    pg = sync_conn.dialect.name == "postgresql"

    def seed():
        have = {r[0] for r in sync_conn.execute(text("SELECT code FROM objection_codes"))}
        for i, (code, name) in enumerate(OBJECTIONS):
            if code not in have:
                sync_conn.execute(text("INSERT INTO objection_codes (code, name, active, sort) VALUES (:c, :n, :a, :s)"),
                                  {"c": code, "n": name, "a": True, "s": i + 1})
    _step(sync_conn, "objections", seed)

    if insp.has_table("doctor_pharmacy_links"):
        def copy_links():
            n = sync_conn.execute(text(
                "INSERT INTO doctor_pharmacies (doctor_id, pharmacy_id, created_by, created_at) "
                "SELECT l.doctor_id, l.pharmacy_id, l.created_by, l.created_at FROM doctor_pharmacy_links l "
                "WHERE EXISTS (SELECT 1 FROM doctors d WHERE d.id = l.doctor_id) "
                "AND EXISTS (SELECT 1 FROM pharmacies p WHERE p.id = l.pharmacy_id) "
                "AND NOT EXISTS (SELECT 1 FROM doctor_pharmacies x WHERE x.doctor_id = l.doctor_id AND x.pharmacy_id = l.pharmacy_id)"
            )).rowcount
            if n:
                logger.info("Copied %s doctor-pharmacy links into doctor_pharmacies", n)
        _step(sync_conn, "links", copy_links)

    if not pg:
        return

    def guards():
        for sql in _FUNCTIONS:
            sync_conn.execute(text(sql))
        have = {r[0] for r in sync_conn.execute(text(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE 'trg_%'"))}
        for table, name, body in _triggers():
            if name not in have:
                sync_conn.execute(text(f"CREATE TRIGGER {name} {body}"))
                logger.info("Created trigger %s on %s", name, table)
    _step(sync_conn, "guards", guards)
