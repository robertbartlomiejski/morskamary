"""Real PostgreSQL role/RLS checks on a new loopback-only disposable database."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts import mor26_runner_fixture as fixture
from src.scientific_sources import attempt_budget as physical
from src.scientific_sources import attempt_postgres_ledger as postgres
from tests.postgres_test_support import isolated_postgres_dsn as _isolated_postgres_dsn  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]
TABLES = ("authorizations", "attempts", "refusals", "rendezvous")


@contextmanager
def _test_roles(dsn, *groups):
    """Temporary NOLOGIN members; no production logins or passwords are created."""
    import psycopg
    from psycopg import sql

    roles = ["mor26_test_" + uuid4().hex for _ in groups]
    with psycopg.connect(dsn) as admin:
        for role, group in zip(roles, groups):
            admin.execute(sql.SQL(
                "CREATE ROLE {} NOLOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            ).format(sql.Identifier(role)))
            if group:
                admin.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(group), sql.Identifier(role)))
    try:
        yield roles
    finally:
        with psycopg.connect(dsn) as admin:
            for role in roles:
                admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def _connector(role):
    import psycopg

    def connect(dsn, **kwargs):
        # The fixed UUID role is selected at startup, before production _open's
        # SET LOCAL statements. No data query or commit precedes those bounds.
        kwargs["options"] = kwargs.get("options", "") + f" -c role={role}"
        return psycopg.connect(dsn, **kwargs)

    return connect


def _assert_denied(connect, dsn, statement, params=()):
    import psycopg

    with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
        with connect(dsn) as conn:
            conn.execute(statement, params)
    assert denied.value.sqlstate == "42501"


def test_private_schema_is_closed_before_role_provisioning(isolated_postgres_dsn):
    import psycopg
    from psycopg import sql

    dsn = isolated_postgres_dsn
    approval = fixture.budget("mor26-default-deny", "runner-a", "race")
    with psycopg.connect(dsn) as admin:
        admin.execute((ROOT / "sql/mor26_private_attempt_ledger.sql").read_text())
        assert admin.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace"
            " WHERE n.nspname='mor26_private' AND c.relkind='r' AND c.relrowsecurity"
        ).fetchone() == (4,)
        assert admin.execute("SELECT count(*) FROM pg_policies WHERE schemaname='mor26_private'").fetchone() == (0,)
    fixture.seed(approval, dsn)
    with _test_roles(dsn, None) as (outsider,):
        with psycopg.connect(dsn) as admin:
            admin.execute(sql.SQL("GRANT USAGE ON SCHEMA mor26_private TO {}").format(sql.Identifier(outsider)))
            admin.execute(sql.SQL("GRANT SELECT, INSERT ON mor26_private.authorizations TO {}").format(
                sql.Identifier(outsider)
            ))
        connect = _connector(outsider)
        with connect(dsn) as conn:
            assert conn.execute("SELECT row_security_active('mor26_private.authorizations')").fetchone() == (True,)
            assert conn.execute("SELECT count(*) FROM mor26_private.authorizations").fetchone() == (0,)
        _assert_denied(connect, dsn,
                       "INSERT INTO mor26_private.authorizations"
                       " (acquisition_id,budget_id,schema_version,budget_sha256,"
                       " maximum_total_physical_attempts,provider_ceilings_json)"
                       " VALUES ('denied','denied','physical_attempt_ledger/2',repeat('a',64),0,'{}')")


def test_provisioned_roles_consume_but_cannot_mint_authorizations(isolated_postgres_dsn, monkeypatch):
    import psycopg

    dsn = isolated_postgres_dsn
    with psycopg.connect(dsn) as admin:
        # Reapplying both files must preserve the same effective policy set.
        for _ in range(2):
            admin.execute((ROOT / "sql/mor26_private_attempt_ledger.sql").read_text())
            admin.execute((ROOT / "sql/mor26_private_attempt_roles.sql").read_text())
        assert admin.execute("SELECT count(*) FROM pg_policies WHERE schemaname='mor26_private'").fetchone() == (11,)
    with _test_roles(dsn, "mor26_acceptance_runtime", "mor26_acceptance_authorizer") as (runtime, authorizer):
        runtime_connect = _connector(runtime)
        authorizer_connect = _connector(authorizer)
        for role, connect in ((runtime, runtime_connect), (authorizer, authorizer_connect)):
            with connect(dsn) as conn:
                assert conn.execute(
                    "SELECT current_user,rolsuper,rolbypassrls,rolcanlogin FROM pg_roles WHERE rolname=current_user"
                ).fetchone() == (role, False, False, False)
                for table in TABLES:
                    qualified = "mor26_private." + table
                    assert conn.execute("SELECT row_security_active(%s::regclass)", (qualified,)).fetchone() == (True,)
                    assert conn.execute(
                        "SELECT pg_get_userbyid(relowner)=current_user FROM pg_class WHERE oid=%s::regclass",
                        (qualified,),
                    ).fetchone() == (False,)

        approval = fixture.budget("mor26-provisioning", "runner-a", "race")
        monkeypatch.setattr(fixture, "importlib", SimpleNamespace(
            import_module=lambda name: SimpleNamespace(connect=authorizer_connect)
        ))
        # Exercise the real ON CONFLICT seed as the restricted authorizer,
        # including the second invocation's conflict-key SELECT permission.
        fixture.seed(approval, dsn)
        fixture.seed(approval, dsn)
        key = (approval.acquisition_id, approval.budget_id)
        with authorizer_connect(dsn) as conn:
            assert conn.execute(
                "SELECT acquisition_id,budget_id FROM mor26_private.authorizations"
            ).fetchall() == [key]
        _assert_denied(authorizer_connect, dsn, "SELECT maximum_total_physical_attempts FROM mor26_private.authorizations")
        _assert_denied(authorizer_connect, dsn,
                       "INSERT INTO mor26_private.authorizations"
                       " (acquisition_id,budget_id,schema_version,budget_sha256,"
                       " maximum_total_physical_attempts,provider_ceilings_json,created_at)"
                       " VALUES ('denied','denied','physical_attempt_ledger/2',repeat('a',64),0,'{}',now())")

        monkeypatch.setattr(postgres, "importlib", SimpleNamespace(
            import_module=lambda name: SimpleNamespace(connect=runtime_connect)
        ))
        ledger = postgres.PostgresAttemptLedger(dsn, approval)
        reservation = ledger.reserve("openalex", "acquisition")
        assert reservation.global_count == 1
        ledger.complete(reservation, "success", 200)
        with pytest.raises(physical.AttemptBudgetExhausted, match=physical.REFUSAL_GLOBAL):
            ledger.reserve("openalex", "acquisition")
        snapshot = ledger.snapshot()
        assert len(snapshot["attempts"]) == len(snapshot["refusals"]) == 1
        assert snapshot["attempts"][0][3:6] == ("completed", "success", 200)
        with runtime_connect(dsn) as conn:
            conn.execute(
                "INSERT INTO mor26_private.rendezvous (acquisition_id,budget_id,contender) VALUES (%s,%s,'fixture')",
                key,
            )
            assert conn.execute("SELECT contender FROM mor26_private.rendezvous").fetchall() == [("fixture",)]

        _assert_denied(runtime_connect, dsn,
                       "INSERT INTO mor26_private.authorizations"
                       " (acquisition_id,budget_id,schema_version,budget_sha256,"
                       " maximum_total_physical_attempts,provider_ceilings_json)"
                       " VALUES ('denied','denied','physical_attempt_ledger/2',repeat('a',64),0,'{}')")
        _assert_denied(runtime_connect, dsn,
                       "UPDATE mor26_private.authorizations SET maximum_total_physical_attempts=99"
                       " WHERE acquisition_id=%s AND budget_id=%s", key)
        _assert_denied(runtime_connect, dsn,
                       "DELETE FROM mor26_private.attempts WHERE acquisition_id=%s AND budget_id=%s", key)

        attempt_insert = (
            "INSERT INTO mor26_private.attempts"
            " (acquisition_id,budget_id,seq,attempt_id,provider,purpose,status,outcome,http_status,"
            " reserved_at,completed_at,global_count_after,provider_count_after)"
            " VALUES (%s,%s,2,'invalid','openalex','acquisition',%s,%s,%s,'2026-01-01T00:00:00Z',%s,2,2)"
        )
        for status, outcome, http_status, completed_at in (
            ("completed", "success", 200, "2026-01-01T00:00:01Z"),
            ("completed", None, None, None),
            ("reserved", "success", None, None),
            ("reserved", None, 200, None),
            ("reserved", None, None, "2026-01-01T00:00:01Z"),
        ):
            _assert_denied(runtime_connect, dsn, attempt_insert, (*key, status, outcome, http_status, completed_at))
        _assert_denied(authorizer_connect, dsn, attempt_insert, (*key, "reserved", None, None, None))
        assert ledger.snapshot() == snapshot
