"""Pinned CA, unchanged connection identity and read-only hosted TLS control."""
import copy
import json
import re
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from scripts import mor26_runner_fixture as fixture


ROOT = Path(__file__).resolve().parents[1]
CA = ROOT / "config/ssl/supabase-prod-ca-2021.crt"


def _configuration():
    return {
        "ca_sha256": fixture.TLS_CA_SHA256,
        "verify_full": True, "non_tls_parameters_preserved": True,
    }


def _observation(counts=(0, 0, 0, 0)):
    return {
        "client_tls_active": True, "backend_tls_active": True,
        "expected_runtime_role": True, "transaction_read_only": True,
        "statement_timeout_ok": True, "lock_timeout_ok": True,
        "readonly_control_passed": True,
        "fixture_counts": dict(zip(("authorizations", "attempts", "refusals", "rendezvous"), counts)),
    }


def _document():
    return {
        "phase": "seed-a", "acquisition_id": "mor26-123", "budget_sha256": "a" * 64,
        "runtime_tls": {
            "schema": "mor26_runtime_tls/1", "acquisition_id": "mor26-123",
            "budget_sha256": "a" * 64, **_configuration(), **_observation(),
        },
    }


def _conninfo_stub(monkeypatch, changes=None):
    original = {
        "host": "fixture.invalid", "port": "5432", "user": "fixture-user",
        "password": "synthetic-password", "dbname": "fixture-db", "options": "-c application_name=fixture",
    }
    configured = {**original, "sslmode": "verify-full", "sslrootcert": str(CA.resolve()), **(changes or {})}
    conninfo = SimpleNamespace(
        conninfo_to_dict=MagicMock(side_effect=[original, configured]),
        make_conninfo=MagicMock(return_value="effective-dsn"),
    )
    monkeypatch.setattr(fixture.importlib, "import_module", lambda name: conninfo)
    return conninfo


@pytest.mark.parametrize("original", [
    "postgresql://fixture:synthetic%3Apassword@fixture.invalid:5432/fixture_db"
    "?sslmode=require&sslrootcert=system&application_name=fixture",
    "host=fixture.invalid port=5432 dbname=fixture_db user=fixture password='synthetic password'"
    " options='-c application_name=fixture' sslmode=require sslrootcert=system",
], ids=("uri-dsn", "keyword-dsn"))
def test_real_conninfo_changes_only_explicit_tls_parameters(original):
    # psycopg is intentionally optional in ordinary offline CI. The hosted
    # PostgreSQL acceptance and rehearsal install the pinned driver explicitly.
    conninfo = pytest.importorskip("psycopg.conninfo")
    effective, metadata = fixture.configured_runtime_dsn(original, str(CA))
    before, after = conninfo.conninfo_to_dict(original), conninfo.conninfo_to_dict(effective)
    assert {k: v for k, v in after.items() if k not in {"sslmode", "sslrootcert"}} == {
        k: v for k, v in before.items() if k not in {"sslmode", "sslrootcert"}
    }
    assert after["sslmode"] == "verify-full" and after["sslrootcert"] == str(CA.resolve())
    assert metadata == _configuration()
    assert not any(value in json.dumps(metadata) for value in ("fixture.invalid", "synthetic", "password"))


def test_configuration_uses_driver_conninfo_and_explicit_pinned_ca(monkeypatch):
    conninfo = _conninfo_stub(monkeypatch)
    effective, metadata = fixture.configured_runtime_dsn("original-dsn", str(CA))
    conninfo.make_conninfo.assert_called_once_with(
        "original-dsn", sslmode="verify-full", sslrootcert=str(CA.resolve()),
    )
    assert effective == "effective-dsn" and metadata == _configuration()


@pytest.mark.parametrize("field", ["host", "hostaddr", "port", "user", "password", "dbname", "options", "service"])
def test_any_non_tls_connection_change_is_rejected(monkeypatch, field):
    _conninfo_stub(monkeypatch, {field: "unexpected-change"})
    with pytest.raises(fixture.FixtureControlError, match="reason=connection_identity_changed"):
        fixture.configured_runtime_dsn("original-dsn", str(CA))


@pytest.mark.parametrize("changes", [{"sslmode": "require"}, {"sslrootcert": "system"}])
def test_driver_cannot_silently_discard_explicit_tls_parameters(monkeypatch, changes):
    _conninfo_stub(monkeypatch, changes)
    with pytest.raises(fixture.FixtureControlError, match="reason=explicit_tls_missing"):
        fixture.configured_runtime_dsn("original-dsn", str(CA))


@pytest.mark.parametrize("exists", [False, True])
def test_missing_or_changed_ca_fails_before_driver_use(monkeypatch, tmp_path, exists):
    certificate = tmp_path / "ca.crt"
    if exists:
        certificate.write_bytes(CA.read_bytes() + b"\n")
    load_driver = MagicMock(side_effect=AssertionError("driver must not be loaded"))
    monkeypatch.setattr(fixture.importlib, "import_module", load_driver)
    reason = "ca_checksum_mismatch" if exists else "ca_unavailable"
    with pytest.raises(fixture.FixtureControlError, match=f"reason={reason}"):
        fixture.configured_runtime_dsn("original-dsn", str(certificate))
    load_driver.assert_not_called()


def test_conninfo_exception_cannot_expose_connection_values(monkeypatch):
    conninfo = _conninfo_stub(monkeypatch)
    conninfo.conninfo_to_dict.side_effect = ValueError("synthetic-password fixture.invalid original-dsn")
    with pytest.raises(fixture.FixtureControlError, match="reason=conninfo_parse_failed") as caught:
        fixture.configured_runtime_dsn("original-dsn", str(CA))
    assert "synthetic" not in str(caught.value) and "fixture.invalid" not in str(caught.value)
    assert caught.value.__suppress_context__


def _probe_connection(monkeypatch, *, session=(True, True, True, True, True), counts=(0, 0, 0, 0)):
    connection, cursor = MagicMock(), MagicMock()
    connection.pgconn.ssl_in_use = True
    connection.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchone.side_effect = [session, counts]
    driver = SimpleNamespace(connect=MagicMock(return_value=connection))
    monkeypatch.setattr(fixture.importlib, "import_module", lambda name: driver)
    return driver, connection, cursor


def test_control_uses_real_production_open_only_readonly_queries_and_rollback(monkeypatch):
    driver, connection, cursor = _probe_connection(
        monkeypatch, session=(False, True, True, True, True), counts=(1, 3, 0, 0),
    )
    approval = fixture.budget("mor26-123", "runner-b")
    result = fixture.runtime_tls_control("effective-dsn", approval)
    driver.connect.assert_called_once_with(
        "effective-dsn", connect_timeout=5,
        options="-c statement_timeout=10000 -c lock_timeout=5000",
    )
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert len(statements) == 3 and all(sql.startswith("SELECT") for sql in statements[1:])
    assert not any(re.search(r"\b(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE)\b", sql) for sql in statements)
    assert cursor.execute.call_args_list[-1].args[1] == ("mor26-123", "fixture-only") * 4
    connection.rollback.assert_called_once_with()
    connection.close.assert_called_once_with()
    connection.commit.assert_not_called()
    assert result["readonly_control_passed"] is True and result["client_tls_active"] is True
    # pg_stat_ssl describes the backend hop; it must not be mislabeled as
    # client-to-pooler TLS or substitute for libpq's own ssl_in_use observation.
    assert result["backend_tls_active"] is False
    assert result["fixture_counts"] == dict(zip(fixture.TLS_COUNT_FIELDS, (1, 3, 0, 0)))


@pytest.mark.parametrize("failed_flag,reason", [
    ("client", "client_tls_not_active"), ("backend", "backend_tls_type_invalid"),
    ("role", "runtime_role_mismatch"), ("readonly", "transaction_not_readonly"),
    ("statement_timeout", "statement_timeout_mismatch"), ("lock_timeout", "lock_timeout_mismatch"),
])
def test_session_invariant_failure_closes_and_rolls_back(monkeypatch, failed_flag, reason):
    session = [True] * 5
    if failed_flag == "backend":
        session[0] = "unknown"
    elif failed_flag != "client":
        session[["backend", "role", "readonly", "statement_timeout", "lock_timeout"].index(failed_flag)] = False
    _, connection, cursor = _probe_connection(monkeypatch, session=tuple(session))
    if failed_flag == "client":
        connection.pgconn.ssl_in_use = False
    with pytest.raises(fixture.FixtureControlError, match=f"reason={reason}"):
        fixture.runtime_tls_control("effective-dsn", fixture.budget("mor26-123", "runner-a"))
    assert len(cursor.execute.call_args_list) == 2
    connection.rollback.assert_called_once_with()
    connection.close.assert_called_once_with()


@pytest.mark.parametrize("failure,reason", [
    ("readonly_begin", "readonly_begin_failed"), ("session_read", "session_read_failed"),
    ("counts_read", "counts_read_failed"), ("rollback", "readonly_rollback_failed"),
    ("close", "readonly_close_failed"),
])
def test_sql_and_cleanup_errors_are_sanitized(monkeypatch, failure, reason):
    _, connection, cursor = _probe_connection(monkeypatch)
    error = RuntimeError("synthetic-password fixture.invalid")
    if failure in {"readonly_begin", "session_read", "counts_read"}:
        cursor.execute.side_effect = [None] * ["readonly_begin", "session_read", "counts_read"].index(failure) + [error]
    else:
        getattr(connection, failure).side_effect = error
    with pytest.raises(fixture.FixtureControlError, match=f"reason={reason}") as caught:
        fixture.runtime_tls_control("effective-dsn", fixture.budget("mor26-123", "runner-a"))
    assert "synthetic" not in str(caught.value) and caught.value.__suppress_context__
    connection.rollback.assert_called_once_with()
    connection.close.assert_called_once_with()


@pytest.mark.parametrize("operation", ["acquire", "exit"])
def test_cursor_errors_have_a_closed_stage_and_cleanup(monkeypatch, operation):
    _, connection, _ = _probe_connection(monkeypatch)
    error = RuntimeError("fixture-sensitive-secret fixture-private.invalid")
    if operation == "acquire":
        connection.cursor.side_effect = error
    else:
        connection.cursor.return_value.__exit__.side_effect = error
    with pytest.raises(fixture.FixtureControlError, match="reason=readonly_cursor_failed") as caught:
        fixture.runtime_tls_control("effective-dsn", fixture.budget("mor26-123", "runner-a"))
    assert caught.value.__suppress_context__
    connection.rollback.assert_called_once_with()
    connection.close.assert_called_once_with()


@pytest.mark.parametrize("counts", [(0, 0), (0, -1, 0, 0), (True, 0, 0, 0), None],
                         ids=("short-row", "negative-count", "boolean-count", "missing-row"))
def test_malformed_counts_have_one_closed_reason_and_still_rollback(monkeypatch, counts):
    _, connection, _ = _probe_connection(monkeypatch, counts=counts)
    with pytest.raises(fixture.FixtureControlError, match="reason=fixture_counts_invalid"):
        fixture.runtime_tls_control("effective-dsn", fixture.budget("mor26-123", "runner-a"))
    connection.rollback.assert_called_once_with()
    connection.close.assert_called_once_with()


@pytest.mark.parametrize("value", [
    "fixture-sensitive-secret fixture-private.invalid", "statement_timeout_mismatch extra",
    ["statement_timeout_mismatch"], {"reason": "statement_timeout_mismatch"}, None, True,
], ids=("sensitive-string", "nonexact-code", "list", "mapping", "none", "boolean"))
def test_control_error_constructor_never_preserves_arbitrary_input(value):
    error = fixture.FixtureControlError(value)
    assert error.reason == "unknown_control"
    assert str(error) == "MOR-26 fixture control failed reason=unknown_control"
    assert error.args == ("MOR-26 fixture control failed reason=unknown_control",)


def test_control_error_constructor_does_not_stringify_unknown_objects():
    class Unprintable:
        def __str__(self):
            raise AssertionError("must not inspect arbitrary diagnostic input")

    assert fixture.FixtureControlError(Unprintable()).reason == "unknown_control"


def test_cli_preserves_controlled_timeout_reason_without_seed_or_raw_values(monkeypatch, tmp_path):
    _, connection, _ = _probe_connection(monkeypatch, session=(True, True, True, False, True))
    monkeypatch.setattr(fixture, "configured_runtime_dsn", lambda *args: ("effective-dsn", _configuration()))
    seed = MagicMock()
    monkeypatch.setattr(fixture, "seed", seed)
    output = tmp_path / "evidence.json"
    monkeypatch.setattr(sys, "argv", [
        "mor26_runner_fixture.py", "--phase", "seed-a", "--acquisition-id", "mor26-123",
        "--head", "a" * 40, "--output", str(output),
    ])
    with pytest.raises(RuntimeError) as caught:
        fixture.main()
    assert str(caught.value) == (
        "MOR-26 fixture failed: phase=seed-a error=FixtureControlError reason=statement_timeout_mismatch"
    )
    assert caught.value.__suppress_context__
    connection.rollback.assert_called_once_with()
    connection.close.assert_called_once_with()
    seed.assert_not_called()
    assert not output.exists()


def test_cli_rechecks_control_reason_even_after_exception_mutation(monkeypatch, tmp_path):
    error = fixture.FixtureControlError("statement_timeout_mismatch")
    error._reason = "fixture-sensitive-secret fixture-private.invalid"
    error.args = ("fixture-sensitive-secret fixture-private.invalid",)

    def fail(*args):
        raise error

    monkeypatch.setattr(fixture, "run", fail)
    output = tmp_path / "evidence.json"
    monkeypatch.setattr(sys, "argv", [
        "mor26_runner_fixture.py", "--phase", "seed-a", "--acquisition-id", "mor26-123",
        "--head", "a" * 40, "--output", str(output),
    ])
    with pytest.raises(RuntimeError) as caught:
        fixture.main()
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert "fixture-sensitive-secret" not in rendered and "fixture-private.invalid" not in rendered
    assert str(caught.value).endswith("error=FixtureControlError reason=unknown_control")
    assert caught.value.__suppress_context__ and not output.exists()


def test_production_connect_error_keeps_only_allowlisted_reason(monkeypatch):
    driver, _, _ = _probe_connection(monkeypatch)
    driver.connect.side_effect = RuntimeError("certificate verify failed synthetic-password fixture.invalid")
    with pytest.raises(fixture.LedgerUnavailableError, match="reason=tls_verification") as caught:
        fixture.runtime_tls_control("effective-dsn", fixture.budget("mor26-123", "runner-a"))
    assert "synthetic" not in str(caught.value) and "fixture.invalid" not in str(caught.value)


def test_production_open_sets_local_timeouts_without_early_query_or_commit(monkeypatch):
    driver, connection, _ = _probe_connection(monkeypatch)
    ledger = fixture.PostgresAttemptLedger("effective-dsn", fixture.budget("mor26-123", "runner-a"))
    assert ledger._open() is connection
    assert [call.args for call in connection.execute.call_args_list] == [
        ("SET LOCAL statement_timeout = '10s'",), ("SET LOCAL lock_timeout = '5s'",),
    ]
    driver.connect.assert_called_once_with(
        "effective-dsn", connect_timeout=5,
        options="-c statement_timeout=10000 -c lock_timeout=5000",
    )
    connection.commit.assert_not_called()
    connection.rollback.assert_not_called()
    connection.close.assert_not_called()


@pytest.mark.parametrize("stage", ["statement", "lock"])
@pytest.mark.parametrize("cleanup", ["ok", "rollback", "close", "both"])
def test_timeout_setup_failure_is_sanitized_and_prevents_http(monkeypatch, tmp_path, stage, cleanup):
    from src.scientific_sources import attempt_budget as physical

    _, connection, _ = _probe_connection(monkeypatch)
    sensitive = "fixture-sensitive-secret fixture-private.invalid"
    connection.execute.side_effect = [RuntimeError(sensitive)] if stage == "statement" else [
        MagicMock(), RuntimeError(sensitive),
    ]
    if cleanup in {"rollback", "both"}:
        connection.rollback.side_effect = RuntimeError(sensitive)
    if cleanup in {"close", "both"}:
        connection.close.side_effect = RuntimeError(sensitive)
    approval = fixture.budget("mor26-timeout-denied", "runner-a")
    budget_path = tmp_path / "budget.json"
    budget_path.write_text(json.dumps(approval.to_dict()))
    monkeypatch.setenv(physical.ENV_BUDGET_FILE, str(budget_path))
    monkeypatch.setenv(physical.ENV_LEDGER_BACKEND, "postgres")
    monkeypatch.setenv(physical.ENV_LEDGER_DSN, "effective-dsn")
    dispatch = MagicMock()
    monkeypatch.setattr(physical, "_dispatch_request", dispatch)
    physical.reset_governor_cache()
    try:
        with pytest.raises(fixture.LedgerUnavailableError) as caught:
            physical.governed_urlopen("https://example.invalid", provider="openalex", timeout=1)
    finally:
        physical.reset_governor_cache()
    expected = f"{stage}_timeout_setup"
    if cleanup in {"rollback", "both"}:
        expected = "timeout_setup_rollback"
    if cleanup in {"close", "both"}:
        expected = "timeout_setup_close"
    assert str(caught.value) == f"shared ledger transaction unavailable: reason={expected}"
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert "fixture-sensitive-secret" not in rendered and "fixture-private.invalid" not in rendered
    assert caught.value.__suppress_context__
    connection.rollback.assert_called_once_with()
    connection.close.assert_called_once_with()
    connection.commit.assert_not_called()
    dispatch.assert_not_called()


@pytest.mark.parametrize("failure", ["readonly", "nonempty_fixture"])
def test_failed_preseed_control_cannot_seed_or_reserve(monkeypatch, failure):
    session = (True, True, failure != "readonly", True, True)
    counts = (1, 0, 0, 0) if failure == "nonempty_fixture" else (0, 0, 0, 0)
    _, connection, _ = _probe_connection(monkeypatch, session=session, counts=counts)
    monkeypatch.setattr(fixture, "configured_runtime_dsn", lambda *args: ("effective-dsn", _configuration()))
    seed, reserve = MagicMock(), MagicMock()
    monkeypatch.setattr(fixture, "seed", seed)
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "reserve", reserve)
    with pytest.raises((RuntimeError, ValueError)):
        fixture.run("seed-a", "mor26-123", "a" * 40)
    seed.assert_not_called()
    reserve.assert_not_called()
    connection.rollback.assert_called_once_with()


def test_successful_control_finishes_before_any_seed(monkeypatch):
    _, connection, _ = _probe_connection(monkeypatch)
    events = []
    connection.rollback.side_effect = lambda: events.append("rollback")
    connection.close.side_effect = lambda: events.append("close")
    monkeypatch.setattr(fixture, "configured_runtime_dsn", lambda *args: ("effective-dsn", _configuration()))
    monkeypatch.setattr(fixture, "seed", lambda *args: events.append("seed"))
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "initialize", lambda self: events.append("initialize"))
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "reserve", lambda *args: events.append("reserve"))
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "snapshot", MagicMock(side_effect=[
        {"attempts": []}, {"attempts": [None] * 3, "refusals": []},
    ]))
    doc = fixture.run("seed-a", "mor26-123", "a" * 40)
    assert events[:5] == ["rollback", "close", "seed", "seed", "seed"]
    assert doc["runtime_tls"]["readonly_control_passed"] is True
    fixture.validate_runtime_tls(doc)


def test_runner_b_ledger_and_privilege_probe_share_effective_dsn(monkeypatch):
    monkeypatch.setattr(fixture, "configured_runtime_dsn", lambda *args: ("effective-dsn", _configuration()))
    monkeypatch.setattr(fixture, "runtime_tls_control", lambda *args: _observation((1, 3, 0, 0)))
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "initialize", lambda self: None)
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "snapshot", MagicMock(side_effect=[
        {"attempts": [None] * 3},
        {"attempts": [[None, None, None, "completed"]] * 4 + [[None, None, None, "reserved"]] * 3,
         "refusals": [["crossref", "acquisition", "global_ceiling_exhausted", "fixture", 7, 0]]},
    ]))
    seen = []

    def reserve(ledger, *args):
        seen.append(ledger._dsn)
        if len(seen) == 5:
            raise fixture.AttemptBudgetExhausted("global_ceiling_exhausted", "crossref", "fixture limit")

    monkeypatch.setattr(fixture.PostgresAttemptLedger, "reserve", reserve)
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "complete", lambda *args: None)
    privileges = MagicMock(return_value={})
    monkeypatch.setattr(fixture, "runtime_privileges", privileges)
    fixture.run("b", "mor26-123", "a" * 40)
    assert seen == ["effective-dsn"] * 5
    privileges.assert_called_once_with("effective-dsn", "mor26-123")


def test_race_connections_never_revert_to_original_dsn(monkeypatch):
    driver, connection, cursor = _probe_connection(monkeypatch)
    connection.__enter__.return_value = connection
    cursor.fetchone.side_effect = None
    cursor.fetchone.return_value = (2,)
    monkeypatch.setenv("MOR26_ACCEPTANCE_RUNTIME_DSN", "original-dsn")
    monkeypatch.setenv("MOR26_RACE_CONTENDER", "one")
    monkeypatch.setattr(fixture, "configured_runtime_dsn", lambda *args: ("effective-dsn", _configuration()))
    monkeypatch.setattr(fixture, "runtime_tls_control", lambda *args: _observation((1, 0, 0, 0)))
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "initialize", lambda self: None)
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "snapshot", MagicMock(side_effect=[
        {"attempts": []}, {"attempts": [None], "refusals": []},
    ]))

    def reserve(ledger, *args):
        assert ledger._dsn == "effective-dsn"
        ledger.lock_overlap = {"test": "routing only; overlap is tested separately"}

    monkeypatch.setattr(fixture.ObservedRaceLedger, "reserve", reserve)
    fixture.run("race", "mor26-123", "a" * 40)
    assert len(driver.connect.call_args_list) == 2
    assert all(call.args == ("effective-dsn",) for call in driver.connect.call_args_list)


@pytest.mark.parametrize("block", ["insert", "poll"])
@pytest.mark.parametrize("operation", ["connect", "query", "cleanup"])
def test_cli_sanitizes_actual_rendezvous_failures(monkeypatch, tmp_path, block, operation):
    driver, connection, cursor = _probe_connection(monkeypatch)
    connection.__enter__.return_value = connection
    cursor.fetchone.side_effect = None
    cursor.fetchone.return_value = (2,)
    error = RuntimeError("fixture-sensitive-secret fixture-private.invalid")
    if operation == "connect":
        driver.connect.side_effect = [error] if block == "insert" else [connection, error]
    elif operation == "query":
        cursor.execute.side_effect = [error] if block == "insert" else [None, error]
    else:
        connection.__exit__.side_effect = [error] if block == "insert" else [None, error]
    monkeypatch.setenv("MOR26_RACE_CONTENDER", "one")
    monkeypatch.setattr(fixture, "configured_runtime_dsn", lambda *args: ("effective-dsn", _configuration()))
    monkeypatch.setattr(fixture, "runtime_tls_control", lambda *args: _observation((1, 0, 0, 0)))
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "initialize", lambda self: None)
    monkeypatch.setattr(fixture.PostgresAttemptLedger, "snapshot", lambda self: {"attempts": []})
    reserve = MagicMock()
    monkeypatch.setattr(fixture.ObservedRaceLedger, "reserve", reserve)
    output = tmp_path / "evidence.json"
    monkeypatch.setattr(sys, "argv", [
        "mor26_runner_fixture.py", "--phase", "race", "--acquisition-id", "mor26-123",
        "--head", "a" * 40, "--output", str(output),
    ])
    with pytest.raises(RuntimeError) as caught:
        fixture.main()
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert "fixture-sensitive-secret" not in rendered
    assert "fixture-private.invalid" not in rendered
    assert str(caught.value) == "MOR-26 fixture failed: phase=race error=RuntimeError reason=unknown"
    assert caught.value.__suppress_context__ is True
    reserve.assert_not_called()
    assert not output.exists()


@pytest.mark.parametrize("field,value", [
    ("ca_sha256", "0" * 64), ("verify_full", False), ("non_tls_parameters_preserved", False),
    ("client_tls_active", False), ("expected_runtime_role", False), ("transaction_read_only", False),
    ("statement_timeout_ok", False), ("lock_timeout_ok", False), ("readonly_control_passed", False),
    ("acquisition_id", "another-fixture"), ("budget_sha256", "0" * 64),
    ("backend_tls_active", "unknown"), ("fixture_counts", {"authorizations": True}),
    ("host", "unexpected-sensitive-field"),
])
def test_unverified_uncorrelated_or_extra_tls_evidence_is_rejected(field, value):
    doc = copy.deepcopy(_document())
    doc["runtime_tls"][field] = value
    with pytest.raises(ValueError):
        fixture.validate_runtime_tls(doc)


def test_readonly_tls_metadata_accepts_separate_backend_hop_observation():
    doc = _document()
    doc["runtime_tls"]["backend_tls_active"] = False
    fixture.validate_runtime_tls(doc)


def test_workflow_binds_all_runners_to_pinned_ca_and_preserves_import_path():
    workflow = yaml.safe_load((ROOT / ".github/workflows/mor26-runner-acceptance.yml").read_text())
    assert set(workflow.get("on", workflow.get(True))) == {"workflow_dispatch"}
    ordinary = yaml.safe_load((ROOT / ".github/workflows/mor26-route-audit.yml").read_text())
    paths = ordinary.get("on", ordinary.get(True))["pull_request"]["paths"]
    assert "config/ssl/supabase-prod-ca-2021.crt" in paths
    assert "tests/test_mor26_*.py" in paths
    for job in ("runner-a", "runner-b", "race", "provider-ceiling"):
        assert workflow["jobs"][job]["env"]["MOR26_ACCEPTANCE_SSLROOTCERT"] == (
            "${{ github.workspace }}/controller/config/ssl/supabase-prod-ca-2021.crt"
        )
        assert workflow["jobs"][job]["timeout-minutes"] <= 5
    assert workflow["jobs"]["verify"]["env"]["PYTHONPATH"] == "${{ github.workspace }}"
