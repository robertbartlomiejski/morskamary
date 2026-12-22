"""Real PostgreSQL role/RLS checks on a new loopback-only disposable database."""
from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts import mor26_runner_fixture as fixture
from scripts.mor25_ledger_diagnostic import diagnose_budget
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


@pytest.mark.parametrize("nonzero_table", ["attempts", "refusals"])
def test_diagnose_budget_with_postgres_runtime_login(isolated_postgres_dsn, nonzero_table, capsys, monkeypatch):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    dsn = isolated_postgres_dsn
    role = "mor25_test_" + uuid4().hex
    payload = {
        "schema_version": "physical_attempt_budget/2",
        "acquisition_id": "diagnostic-fixture",
        "budget_id": "diagnostic-budget",
        "plan_sha256": "a" * 64,
        "maximum_total_physical_attempts": 7,
        "provider_ceilings": {"openalex": 7},
    }
    budget = physical.parse_budget(payload)
    key = (budget.acquisition_id, budget.budget_id)
    with psycopg.connect(dsn) as admin:
        admin.execute((ROOT / "sql/mor26_private_attempt_ledger.sql").read_text())
        admin.execute((ROOT / "sql/mor26_private_attempt_roles.sql").read_text())
        admin.execute(sql.SQL(
            "CREATE ROLE {} LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        ).format(sql.Identifier(role)))
        admin.execute(sql.SQL("GRANT mor26_acceptance_runtime TO {}").format(sql.Identifier(role)))
    try:
        fixture.seed(budget, dsn)
        runtime_dsn = make_conninfo(dsn, user=role)
        with psycopg.connect(runtime_dsn) as runtime:
            assert runtime.execute(
                "SELECT session_user = %s, current_user = session_user, rolcanlogin,"
                " NOT rolsuper, NOT rolbypassrls"
                " FROM pg_catalog.pg_roles WHERE rolname = session_user", (role,),
            ).fetchone() == (True, True, True, True, True)
            for table in ("authorizations", "attempts", "refusals"):
                assert runtime.execute(
                    "SELECT row_security_active(%s::regclass)", ("mor26_private." + table,)
                ).fetchone() == (True,)

        def check(expected_role):
            status = diagnose_budget(
                runtime_dsn, json.dumps(payload), budget.sha256(), payload["plan_sha256"], expected_role
            )
            output = capsys.readouterr().out
            assert runtime_dsn not in output
            assert role not in output
            return status, output

        status, output = check(role)
        assert status == 1
        assert "stage=visibility" in output
        with psycopg.connect(dsn) as admin:
            for name in ("attempts", "refusals"):
                admin.execute(sql.SQL(
                    "CREATE POLICY direct_read ON {} FOR SELECT TO {} USING (true)"
                ).format(sql.Identifier("mor26_private", name), sql.Identifier(role)))
        assert check(role) == (
            0, "[OK] read-only ledger snapshot: role, authorization and zero counters verified\n"
        )
        status, output = check("wrong-fixture-role")
        assert status == 1
        assert "stage=session" in output

        def switched_connect(dsn, **kwargs):
            kwargs["options"] += " -c role=mor26_acceptance_runtime"
            return psycopg.connect(dsn, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr(postgres, "importlib", SimpleNamespace(
                import_module=lambda name: SimpleNamespace(connect=switched_connect)
            ))
            status, output = check(role)
        assert status == 1
        assert "stage=session" in output

        with psycopg.connect(dsn) as admin:
            if nonzero_table == "attempts":
                admin.execute(
                    "INSERT INTO mor26_private.attempts"
                    " (acquisition_id,budget_id,seq,attempt_id,provider,purpose,status,"
                    " reserved_at,global_count_after,provider_count_after)"
                    " VALUES (%s,%s,1,'fixture-attempt','openalex','acquisition','reserved',"
                    " '2026-01-01T00:00:00Z',1,1)", key
                )
            else:
                admin.execute(
                    "INSERT INTO mor26_private.refusals"
                    " (acquisition_id,budget_id,provider,purpose,reason,refused_at,global_count,provider_count)"
                    " VALUES (%s,%s,'openalex','acquisition','fixture',"
                    " '2026-01-01T00:00:00Z',0,0)", key
                )
        status, output = check(role)
        assert status == 1
        assert "stage=counters" in output
        with psycopg.connect(dsn) as admin:
            assert admin.execute(
                "SELECT (SELECT count(*) FROM mor26_private.attempts WHERE acquisition_id=%s AND budget_id=%s),"
                " (SELECT count(*) FROM mor26_private.refusals WHERE acquisition_id=%s AND budget_id=%s)",
                key * 2,
            ).fetchone() == ((1, 0) if nonzero_table == "attempts" else (0, 1))
    finally:
        with psycopg.connect(dsn) as admin:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.mark.parametrize("hidden_table", ["attempts", "refusals"])
@pytest.mark.parametrize("policy_change", ["restrictive", "missing"])
def test_diagnose_budget_rejects_rls_hidden_counts(
    isolated_postgres_dsn, hidden_table, policy_change, capsys
):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    dsn = isolated_postgres_dsn
    role = "mor25_test_" + uuid4().hex
    payload = {
        "schema_version": "physical_attempt_budget/2",
        "acquisition_id": "diagnostic-fixture",
        "budget_id": "diagnostic-budget",
        "plan_sha256": "a" * 64,
        "maximum_total_physical_attempts": 7,
        "provider_ceilings": {"openalex": 7},
    }
    budget = physical.parse_budget(payload)
    key = (budget.acquisition_id, budget.budget_id)
    with psycopg.connect(dsn) as admin:
        admin.execute((ROOT / "sql/mor26_private_attempt_ledger.sql").read_text())
        admin.execute((ROOT / "sql/mor26_private_attempt_roles.sql").read_text())
        admin.execute(sql.SQL(
            "CREATE ROLE {} LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        ).format(sql.Identifier(role)))
        admin.execute(sql.SQL("GRANT mor26_acceptance_runtime TO {}").format(sql.Identifier(role)))
    try:
        fixture.seed(budget, dsn)
        with psycopg.connect(dsn) as admin:
            for name in ("attempts", "refusals"):
                admin.execute(sql.SQL(
                    "CREATE POLICY direct_read ON {} FOR SELECT TO {} USING (true)"
                ).format(sql.Identifier("mor26_private", name), sql.Identifier(role)))
            if hidden_table == "attempts":
                admin.execute(
                    "INSERT INTO mor26_private.attempts"
                    " (acquisition_id,budget_id,seq,attempt_id,provider,purpose,status,"
                    " reserved_at,global_count_after,provider_count_after)"
                    " VALUES (%s,%s,1,'fixture-attempt','openalex','acquisition','reserved',"
                    " '2026-01-01T00:00:00Z',1,1)", key
                )
            else:
                admin.execute(
                    "INSERT INTO mor26_private.refusals"
                    " (acquisition_id,budget_id,provider,purpose,reason,refused_at,global_count,provider_count)"
                    " VALUES (%s,%s,'openalex','acquisition','fixture',"
                    " '2026-01-01T00:00:00Z',0,0)", key
                )
        runtime_dsn = make_conninfo(dsn, user=role)
        assert diagnose_budget(
            runtime_dsn, json.dumps(payload), budget.sha256(), payload["plan_sha256"], role
        ) == 1
        assert "stage=counters" in capsys.readouterr().out

        with psycopg.connect(dsn) as admin:
            table = sql.Identifier("mor26_private", hidden_table)
            if policy_change == "restrictive":
                admin.execute(sql.SQL(
                    "CREATE POLICY hidden_counts ON {} AS RESTRICTIVE"
                    " FOR SELECT TO mor26_acceptance_runtime USING (false)"
                ).format(table))
            else:
                admin.execute(sql.SQL("DROP POLICY {} ON {}").format(
                    sql.Identifier("mor26_runtime_read_" + hidden_table), table
                ))
                admin.execute(sql.SQL("DROP POLICY direct_read ON {}").format(table))

        with psycopg.connect(runtime_dsn) as runtime:
            assert runtime.execute(
                "SELECT session_user = %s, current_user = session_user, rolcanlogin,"
                " NOT rolsuper, NOT rolbypassrls"
                " FROM pg_catalog.pg_roles WHERE rolname = session_user", (role,),
            ).fetchone() == (True, True, True, True, True)
            for name in ("attempts", "refusals"):
                qualified = "mor26_private." + name
                assert runtime.execute(
                    "SELECT has_table_privilege(current_user, %s, 'SELECT'),"
                    " row_security_active(%s::regclass)", (qualified, qualified),
                ).fetchone() == (True, True)
                count = runtime.execute(sql.SQL(
                    "SELECT count(*) FROM {} WHERE acquisition_id=%s AND budget_id=%s"
                ).format(sql.Identifier("mor26_private", name)), key).fetchone()
                assert count == (0,)

        status = diagnose_budget(
            runtime_dsn, json.dumps(payload), budget.sha256(), payload["plan_sha256"], role
        )
        output = capsys.readouterr().out
        assert status == 1
        assert "stage=visibility" in output
        assert runtime_dsn not in output
        assert role not in output
        with psycopg.connect(dsn) as admin:
            assert admin.execute(
                "SELECT (SELECT count(*) FROM mor26_private.attempts WHERE acquisition_id=%s AND budget_id=%s),"
                " (SELECT count(*) FROM mor26_private.refusals WHERE acquisition_id=%s AND budget_id=%s)",
                key * 2,
            ).fetchone() == ((1, 0) if hidden_table == "attempts" else (0, 1))
    finally:
        with psycopg.connect(dsn) as admin:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
