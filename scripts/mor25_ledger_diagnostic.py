"""Read the existing G2 authorization using the pilot's runtime credentials."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path

from src.scientific_sources.attempt_budget import (
    LEDGER_SCHEMA_VERSION,
    AttemptBudgetError,
    parse_budget,
)
from src.scientific_sources.attempt_postgres_ledger import PostgresAttemptLedger

ACQUISITION = "mor25-openalex-port-pilot-v1"
BUDGET = "mor25-openalex-port-budget-v1"
DIGEST = "28e1010f25b6f61f7b7f2265f773f6bd197e93b443aee8b4d65c2b2f0cda778c"
# Authorization fields from the budget approved for the tagged pilot.
EXPECTED_AUTHORIZATION = (
    "physical_attempt_ledger/2",
    DIGEST,
    7,
    {
        "crossref": 0,
        "google_drive": 0,
        "microsoft_graph": 0,
        "openalex": 7,
        "scival": 0,
        "scopus": 0,
        "wos": 0,
    },
)
OPTIONS = "-c statement_timeout=10000 -c lock_timeout=5000"


CONNECTION_ERROR_MARKERS = {
    "tls_root_certificate": ("root certificate file", "could not load system root certificates"),
    "tls_verification": ("certificate verify failed", "does not match host name"),
    "pooler_tenant_or_role": ("tenant or user not found", "tenant not found"),
    "pooler_auth_query": ("eauthquery",),
    "authentication": ("password authentication failed", "no password supplied"),
    "dns": ("could not translate host name",),
    "network": ("connection timeout expired", "connection timed out", "connection refused", "network is unreachable"),
    "startup_parameter": ("unsupported startup parameter", "unrecognized configuration parameter"),
}


def connection_error_reason(error):
    # libpq can report connection errors without SQLSTATE. Never log the message itself.
    message = str(error).casefold()
    for reason, markers in CONNECTION_ERROR_MARKERS.items():
        if any(marker in message for marker in markers):
            return reason
    return "unknown"


def failed(stage, error):
    state = getattr(error, "sqlstate", None)
    state = state if isinstance(state, str) and len(state) == 5 and state.isalnum() else "unknown"
    reason = f" reason={connection_error_reason(error)}" if stage in ("pilot_connect", "control_connect") else ""
    print(f"stage={stage} error={type(error).__name__} sqlstate={state}{reason}")
    return 1


def diagnose(driver, dsn):
    if not dsn or not dsn.strip():
        print("stage=secret missing")
        return 1
    try:
        driver.conninfo.conninfo_to_dict(dsn)
    except Exception as error:
        return failed("parse", error)

    control = False
    try:
        conn = driver.connect(dsn, connect_timeout=5, options=OPTIONS)
    except Exception as error:
        failed("pilot_connect", error)
        control = True
        try:
            conn = driver.connect(dsn, connect_timeout=5)
        except Exception as error:
            return failed("control_connect", error)

    stage = "read_only_transaction"
    try:
        with conn:
            conn.execute("SET TRANSACTION READ ONLY")
            if control:
                stage = "control_set_timeouts"
                conn.execute("SET LOCAL statement_timeout = '10s'")
                conn.execute("SET LOCAL lock_timeout = '5s'")
            stage = "verify_session"
            session = conn.execute(
                "SELECT current_setting('transaction_read_only') = 'on', "
                "current_setting('statement_timeout')::interval = interval '10 seconds', "
                "current_setting('lock_timeout')::interval = interval '5 seconds', "
                "rolcanlogin AND (rolvaliduntil IS NULL OR rolvaliduntil > now()) "
                "FROM pg_catalog.pg_roles WHERE rolname = session_user"
            ).fetchone()
            if session != (True, True, True, True):
                raise ValueError()
            stage = "verify_authorization"
            row = conn.execute(
                "SELECT schema_version, budget_sha256, maximum_total_physical_attempts, provider_ceilings_json "
                "FROM mor26_private.authorizations WHERE acquisition_id=%s AND budget_id=%s",
                (ACQUISITION, BUDGET),
            ).fetchone()
            if row != EXPECTED_AUTHORIZATION:
                raise ValueError()
            # Numeric equality alone accepts JSON false as 0 and 7.0 as 7.
            if type(row[2]) is not int or any(type(value) is not int for value in row[3].values()):
                raise ValueError()
    except Exception as error:
        return failed(stage, error)
    print("control_read_ok" if control else "pilot_read_ok")
    return int(control)


def diagnose_budget(dsn, budget_json, budget_sha256, plan_sha256, expected_role):
    """Observe a specified authorization in one read-only database snapshot."""
    if not dsn or not dsn.strip():
        print("[ERROR] stage=credentials status=absent")
        return 1
    try:
        if not all(
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
            for value in (budget_sha256, plan_sha256)
        ):
            raise ValueError()
        if not isinstance(expected_role, str) or not expected_role.strip():
            raise ValueError()
        budget = parse_budget(json.loads(budget_json))
        if budget.sha256() != budget_sha256 or budget.plan_sha256 != plan_sha256:
            raise ValueError()
    except (AttemptBudgetError, ValueError, TypeError):
        print("[ERROR] stage=budget status=invalid")
        return 1

    stage = "connection"
    try:
        with PostgresAttemptLedger(dsn, budget)._open() as conn:
            stage = "visibility"
            conn.execute(
                "LOCK TABLE mor26_private.attempts, mor26_private.refusals IN ACCESS SHARE MODE"
            )
            stage = "transaction"
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            stage = "session"
            session = conn.execute(
                "SELECT session_user = %s AND current_user = session_user, rolcanlogin,"
                " (rolvaliduntil IS NULL OR rolvaliduntil > now()),"
                " current_setting('transaction_read_only') = 'on',"
                " current_setting('statement_timeout')::interval = interval '10 seconds',"
                " current_setting('lock_timeout')::interval = interval '5 seconds'"
                " FROM pg_catalog.pg_roles WHERE rolname = session_user",
                (expected_role,),
            ).fetchone()
            if (
                not isinstance(session, tuple)
                or session != (True, True, True, True, True, True)
                or any(type(value) is not bool for value in session)
            ):
                raise ValueError()
            stage = "authorization"
            key = (budget.acquisition_id, budget.budget_id)
            row = conn.execute(
                "SELECT schema_version, budget_sha256, maximum_total_physical_attempts,"
                " provider_ceilings_json FROM mor26_private.authorizations"
                " WHERE acquisition_id=%s AND budget_id=%s",
                key,
            ).fetchone()
            if (
                not isinstance(row, tuple)
                or len(row) != 4
                or row[0] != LEDGER_SCHEMA_VERSION
                or row[1] != budget_sha256
                or type(row[2]) is not int
                or row[2] != budget.maximum_total_physical_attempts
                or not isinstance(row[3], dict)
                or row[3] != dict(budget.provider_ceilings)
                or any(type(value) is not int for value in row[3].values())
            ):
                raise ValueError()
            stage = "visibility"
            visibility = conn.execute(
                "SELECT count(*) = 2 AND COALESCE(bool_and("
                " c.relkind = 'r' AND NOT c.relispartition AND NOT c.relhassubclass"
                " AND c.relrowsecurity AND has_table_privilege(c.oid, 'SELECT')"
                " AND EXISTS (SELECT 1 FROM pg_catalog.pg_policy p"
                " WHERE p.polrelid = c.oid AND p.polpermissive"
                " AND p.polcmd IN ('r', '*')"
                " AND pg_catalog.pg_get_expr(p.polqual, p.polrelid) = 'true'"
                " AND (0::oid = ANY(p.polroles)"
                " OR (SELECT r.oid FROM pg_catalog.pg_roles r"
                " WHERE r.rolname = current_user) = ANY(p.polroles)))"
                " AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_policy p"
                " WHERE p.polrelid = c.oid AND NOT p.polpermissive"
                " AND p.polcmd IN ('r', '*'))"
                " ), false)"
                " FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'mor26_private' AND c.relname IN ('attempts', 'refusals')"
            ).fetchone()
            if visibility != (True,) or type(visibility[0]) is not bool:
                raise ValueError()
            stage = "counters"
            counts = conn.execute(
                "SELECT"
                " (SELECT count(*) FROM mor26_private.attempts WHERE acquisition_id=%s AND budget_id=%s),"
                " (SELECT count(*) FROM mor26_private.refusals WHERE acquisition_id=%s AND budget_id=%s)",
                (*key, *key),
            ).fetchone()
            if (
                not isinstance(counts, tuple)
                or counts != (0, 0)
                or any(type(value) is not int for value in counts)
            ):
                raise ValueError()
    except (AttemptBudgetError, Exception) as error:
        state = getattr(error, "sqlstate", None)
        state = state if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state) else "unknown"
        reason = "unknown"
        if stage == "connection":
            match = re.search(r"\breason=([a-z_]+)\b", str(error))
            allowed_reasons = set(CONNECTION_ERROR_MARKERS) | {
                "unknown", "statement_timeout_setup", "lock_timeout_setup",
                "timeout_setup_rollback", "timeout_setup_close",
            }
            if match and match.group(1) in allowed_reasons:
                reason = match.group(1)
        print(
            f"[ERROR] stage={stage} status=invalid error={type(error).__name__}"
            f" sqlstate={state} reason={reason}"
        )
        return 1
    print("[OK] read-only ledger snapshot: role, authorization and zero counters verified")
    return 0


def diagnose_manifest_from_env():
    """Load a pinned, repository-relative budget manifest without logging it."""
    try:
        root = Path.cwd().resolve()
        relative = Path(os.environ["MOR25_BUDGET_PATH"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError()
        path = root / relative
        if any(part.is_symlink() for part in (path, *path.parents) if part != root):
            raise ValueError()
        raw = path.read_bytes()
        expected = os.environ["MOR25_BUDGET_FILE_SHA256"]
        if not re.fullmatch(r"[0-9a-f]{64}", expected) or hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError()
        return diagnose_budget(
            os.environ.get("ATTEMPT_LEDGER_DSN", ""),
            raw.decode("utf-8"),
            os.environ["MOR25_EXPECTED_BUDGET_SHA256"],
            os.environ["MOR25_EXPECTED_PLAN_SHA256"],
            os.environ["MOR25_EXPECTED_SESSION_ROLE"],
        )
    except (OSError, UnicodeError, KeyError, ValueError):
        print("[ERROR] stage=budget_file status=invalid")
        return 1


if __name__ == "__main__":
    sys.exit(diagnose_manifest_from_env())
