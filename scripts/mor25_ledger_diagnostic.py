"""Read the existing G2 authorization using the pilot's runtime credentials."""

import os
import sys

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


if __name__ == "__main__":
    import psycopg  # type: ignore[import-not-found]  # Installed by the protected workflow.

    sys.exit(diagnose(psycopg, os.environ.get("ATTEMPT_LEDGER_DSN")))
