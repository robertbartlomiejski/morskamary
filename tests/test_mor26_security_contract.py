"""New MOR-26 offline twenty-case regression, NOT the original RED suite."""
import copy
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.scientific_sources import attempt_budget as ab
from src.scientific_sources.attempt_audit_validator import verify_audit_file
from src.scientific_sources.attempt_route_inventory import (
    find_unverified_network_routes,
    validate_route_dispositions,
)


def _raw():
    return {
        "schema_version": "physical_attempt_budget/2",
        "acquisition_id": "offline-acquisition",
        "budget_id": "approved-one",
        "plan_sha256": "a" * 64,
        "workflow_run_id": "runner-A",
        "run_attempt": 1,
        "unit": "physical_http_attempt",
        "maximum_total_physical_attempts": 7,
        "provider_ceilings": {"openalex": 7},
    }


@pytest.mark.parametrize("change", [
    {"schema_version": "physical_attempt_budget/1"},
    {"plan_sha256": "invalid"},
    {"acquisition_id": ""},
    {"budget_id": "space token"},
    {"maximum_total_physical_attempts": -1},
])
def test_v2_invalid_contract_rejected(change):
    data = _raw()
    data.update(change)
    with pytest.raises(ab.BudgetConfigurationError):
        ab.parse_budget(data)


def test_stable_digest_ignores_workflow_provenance():
    a = _raw()
    b = {**a, "workflow_run_id": "runner-B", "run_attempt": 2}
    assert ab.parse_budget(a).sha256() == ab.parse_budget(b).sha256()


@pytest.mark.parametrize("outcome", ["allowed", "denied", "other_error"])
def test_runtime_privilege_evidence_requires_actual_denials(monkeypatch, outcome):
    from scripts import mor26_runner_fixture as fixture

    class DatabaseError(Exception):
        sqlstate = "23505"

    class InsufficientPrivilege(DatabaseError):
        sqlstate = "42501"

    conn = MagicMock()
    driver = SimpleNamespace(
        Error=DatabaseError, errors=SimpleNamespace(InsufficientPrivilege=InsufficientPrivilege),
        connect=MagicMock(),
    )
    driver.connect.return_value.__enter__.return_value = conn
    monkeypatch.setattr(fixture.importlib, "import_module", lambda name: driver)
    role = MagicMock()
    role.fetchone.return_value = (170012, True, 4)
    conn.execute.side_effect = [None, role] + {
        "denied": [InsufficientPrivilege()] * 3,
        "allowed": [None],
        "other_error": [DatabaseError()],
    }[outcome]

    if outcome == "denied":
        result = fixture.runtime_privileges("fixture", "test")
        assert result["denied_sqlstates"] == dict.fromkeys(
            ("create_budget", "increase_budget", "delete_attempt"), "42501"
        )
    else:
        message = "missing runtime privilege denial" if outcome == "allowed" else "SQLSTATE 23505"
        with pytest.raises(RuntimeError, match=message):
            fixture.runtime_privileges("fixture", "test")
    assert all(c.kwargs == {"force_rollback": True} for c in conn.transaction.call_args_list)


@pytest.mark.parametrize("payload", [
    "import subprocess\nsubprocess.run(argv)\n",
    "import subprocess\nsubprocess.Popen(argv)\n",
    "import subprocess\nsubprocess.check_output(argv)\n",
    "import subprocess\nsubprocess.run(['curl', target])\n",
    "import os\nos.system(cmd)\n",
    "import importlib\nimportlib.import_module(target)\n",
])
def test_dynamic_process_route_reported_unverified(tmp_path, payload):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "route.py").write_text(payload, encoding="utf-8")
    hits = find_unverified_network_routes(tmp_path)
    assert hits and all("src/route.py" in hit for hit in hits)


def _audit(tmp_path):
    budget = ab.parse_budget(_raw())
    gov = ab.AttemptGovernor(budget, tmp_path / "ledger.sqlite")
    gov.ledger.initialize()
    gov.ledger.reserve("openalex", "acquisition")
    return ab.build_audit(gov, repo_root=tmp_path)


@pytest.mark.parametrize("tamper", [
    ("schema_version", "legacy"),
    ("budget_sha256", "f" * 64),
    ("counters.reserved_total", 4),
    ("counters.by_provider.openalex.reserved", 99),
    ("ledger_path", "/tmp/secret-postgresql-url"),
])
def test_written_audit_tampering_detected(tmp_path, tamper):
    payload = copy.deepcopy(_audit(tmp_path))
    key, value = tamper
    root = payload
    parts = key.split(".")
    for p in parts[:-1]:
        root = root[p]
    root[parts[-1]] = value
    file = tmp_path / "audit.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    assert verify_audit_file(file)


def test_written_audit_malformed_utf8_rejected(tmp_path):
    file = tmp_path / "invalid.json"
    file.write_bytes(b'{"bad": "\xff"}')
    assert verify_audit_file(file)


def test_missing_pg_dsn_refuses_before_governed_dispatch(tmp_path, monkeypatch):
    budget = ab.parse_budget(_raw())
    budget_path = tmp_path / "budget.json"
    budget_path.write_text(json.dumps(budget.to_dict()), encoding="utf-8")
    monkeypatch.setenv(ab.ENV_BUDGET_FILE, str(budget_path))
    monkeypatch.setenv(ab.ENV_LEDGER_BACKEND, "postgres")
    monkeypatch.setenv(ab.ENV_LEDGER_DSN, "")
    ab.reset_governor_cache()
    calls = []
    monkeypatch.setattr(
        ab, "_dispatch_request",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    with pytest.raises(ab.LedgerUnavailableError):
        ab.governed_urlopen(
            "https://example.invalid", timeout=1, provider="openalex"
        )
    assert calls == []


@pytest.mark.parametrize("marker,reason", [
    ("root certificate file does not exist", "tls_root_certificate"),
    ("certificate verify failed", "tls_verification"),
    ("Tenant or user not found", "pooler_tenant_or_role"),
    ("EAUTHQUERY", "pooler_auth_query"),
    ("PASSWORD AUTHENTICATION FAILED", "authentication"),
    ("no password supplied", "authentication"),
    ("could not translate host name", "dns"),
    ("connection timeout expired", "network"),
    ("connection refused", "network"),
    ("unsupported startup parameter", "startup_parameter"),
    ("unexpected driver response", "unknown"),
])
def test_postgres_connection_failure_reports_only_allowlisted_reason(monkeypatch, marker, reason):
    import traceback
    from src.scientific_sources import attempt_postgres_ledger as postgres

    dsn = "postgresql://fixture-user:do-not-log@private.invalid/database"
    detail = f"{marker}; {dsn}; password=fixture-secret; /private/fixture.pem"
    driver = SimpleNamespace(connect=MagicMock(side_effect=RuntimeError(detail)))
    monkeypatch.setattr(postgres.importlib, "import_module", lambda name: driver)
    ledger = postgres.PostgresAttemptLedger(dsn, ab.parse_budget(_raw()))
    with pytest.raises(ab.LedgerUnavailableError) as caught:
        ledger._open()
    assert str(caught.value) == f"shared ledger connection unavailable: RuntimeError reason={reason}"
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    for private_value in (dsn, detail, "do-not-log", "fixture-secret", "/private/fixture.pem"):
        assert private_value not in rendered
    assert caught.value.__suppress_context__ is True
    driver.connect.assert_called_once_with(
        dsn, connect_timeout=5, options="-c statement_timeout=10000 -c lock_timeout=5000",
    )


def test_valid_sanitized_audit_accepted(tmp_path):
    file = tmp_path / "ok.json"
    file.write_text(json.dumps(_audit(tmp_path)), encoding="utf-8")
    assert verify_audit_file(file) == []


def test_repository_dynamic_routes_are_fully_dispositioned():
    repo_root = Path(__file__).resolve().parents[1]
    errors = validate_route_dispositions(repo_root)
    assert errors == []


def test_route_disposition_manifest_fails_closed_on_unknown_finding(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "src" / "route.py").write_text(
        "import subprocess\nsubprocess.run(argv)\n",
        encoding="utf-8",
    )
    (tmp_path / "config" / "mor26_route_dispositions.json").write_text(
        json.dumps({
            "schema_version": "mor26_route_dispositions/1",
            "dispositions": [],
        }),
        encoding="utf-8",
    )
    errors = validate_route_dispositions(tmp_path)
    assert any(item.startswith("UNDISPOSITIONED:") for item in errors)


def test_route_disposition_manifest_rejects_changed_reviewed_source(tmp_path):
    source = tmp_path / "scripts" / "route.py"
    source.parent.mkdir()
    (tmp_path / "config").mkdir()
    source.write_text("import subprocess\nsubprocess.run(argv)\n", encoding="utf-8")
    (tmp_path / "config" / "mor26_route_dispositions.json").write_text(
        json.dumps({
            "schema_version": "mor26_route_dispositions/1",
            "dispositions": [{
                "key": "scripts/route.py|UNVERIFIED argv",
                "classification": "NON_PROVIDER_SCM_NETWORK",
                "scientific_provider_http_reachable": False,
                "rationale": "Reviewed SCM process.",
                "source_git_blob_sha1": "0" * 40,
            }],
        }),
        encoding="utf-8",
    )
    assert validate_route_dispositions(tmp_path) == [
        "SOURCE_CHANGED: scripts/route.py|UNVERIFIED argv"
    ]


def test_mor26_workflow_cannot_be_green_when_shared_acceptance_is_skipped():
    workflow = (
        Path(__file__).resolve().parents[1]
        / ".github"
        / "workflows"
        / "mor26-runner-acceptance.yml"
    ).read_text(encoding="utf-8")
    assert "acceptance-status:" in workflow
    assert "G2_NOT_APPROVED_EXTERNAL_BLOCK" in workflow
    assert 'RUNNER_A_RESULT: ${{ needs.runner-a.result }}' in workflow
    assert 'VERIFY_RESULT: ${{ needs.verify.result }}' in workflow
    assert '"$RUNNER_A_RESULT" == "skipped"' in workflow
    assert '"$VERIFY_RESULT" != "success"' in workflow


def test_mor26_route_audit_checks_exact_pull_request_head() -> None:
    text = (
        Path(__file__).resolve().parents[1]
        / ".github" / "workflows" / "mor26-route-audit.yml"
    ).read_text(encoding="utf-8")
    route = text.split("  route-audit:", 1)[1].split("  outage-fail-closed:", 1)[0]
    assert "MOR26_HEAD: ${{ github.event.pull_request.head.sha }}" in route
    assert "ref: ${{ env.MOR26_HEAD }}" in route
    assert '"commit_sha": os.environ["MOR26_HEAD"]' in route


def test_mor26_race_requires_shared_rendezvous() -> None:
    workflow = (
        Path(__file__).resolve().parents[1]
        / ".github" / "workflows" / "mor26-runner-acceptance.yml"
    ).read_text(encoding="utf-8")
    fixture = (
        Path(__file__).resolve().parents[1] / "scripts" / "mor26_runner_fixture.py"
    ).read_text(encoding="utf-8")
    assert "MOR26_RACE_CONTENDER" in workflow
    assert 'all(d["rendezvous_count"] == 2 for d in race)' in workflow
    assert "mor26_private.rendezvous" in fixture
    assert "race contenders did not rendezvous" in fixture


def test_audit_rejects_undeclared_nested_reservation_fields(tmp_path):
    payload = _audit(tmp_path)
    payload["reservations"][0]["headers"] = {"Authorization": "Basic YWJj"}
    file = tmp_path / "audit-extra.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    assert "audit reservation schema mismatch" in verify_audit_file(file)


def test_audit_rejects_impossible_global_refusal_counts(tmp_path):
    payload = _audit(tmp_path)
    payload["refusals"] = [{
        "provider": "openalex",
        "purpose": "acquisition",
        "stop_reason": ab.REFUSAL_GLOBAL,
        "refused_at_utc": "2026-11-16T00:00:00+00:00",
        "global_count": 0,
        "provider_count": 0,
        "workflow_run_id": payload["workflow_run_id"],
        "run_attempt": payload["run_attempt"],
    }]
    payload["counters"]["refused_total"] = 1
    payload["counters"]["by_provider"]["openalex"]["refused"] = 1
    payload["stop_reasons"] = {ab.REFUSAL_GLOBAL: 1}
    payload["status"] = "ceiling_reached"
    file = tmp_path / "audit-refusal.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    errors = verify_audit_file(file)
    assert "audit global refusal does not show exhausted ceiling" in errors


def _audit_with_global_refusal(tmp_path):
    raw = _raw()
    raw.update(maximum_total_physical_attempts=1, provider_ceilings={"openalex": 1})
    governor = ab.AttemptGovernor(ab.parse_budget(raw), tmp_path / "ledger.sqlite")
    governor.ledger.initialize()
    reservation = governor.ledger.reserve("openalex", "acquisition")
    governor.ledger.complete(reservation, "success", 200)
    with pytest.raises(ab.AttemptBudgetExhausted):
        governor.ledger.reserve("openalex", "acquisition")
    return ab.build_audit(governor, repo_root=tmp_path)


@pytest.mark.parametrize("field", [
    "reserved_at_utc", "completed_at_utc", "refused_at_utc",
])
@pytest.mark.parametrize("value", [
    "Basic YWJj",
    "2026-02-30T00:00:00+00:00",
    "2026-12-03T19:00:00",
    "2026-12-03T19:00:00+01:00",
    "2026-12-03T19:00:00+00:00\nBasic YWJj",
    "2026-12-03T19:00:00.1234567Z",
    "2026-12-03T19:00:00.Z",
    "2026-12-03 19:00:00Z",
])
def test_audit_rejects_invalid_or_credential_like_utc_timestamps(tmp_path, field, value):
    payload = _audit_with_global_refusal(tmp_path)
    rows = payload["refusals" if field == "refused_at_utc" else "reservations"]
    rows[0][field] = value
    file = tmp_path / "audit-timestamp.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    errors = verify_audit_file(file)
    assert errors
    assert value not in "\n".join(errors)


@pytest.mark.parametrize("field", [
    "reserved_at_utc", "completed_at_utc", "refused_at_utc",
])
@pytest.mark.parametrize("value", [
    "2026-12-03T19:00:00" + fraction + suffix
    for fraction in ("", ".1", ".12", ".123", ".1234", ".12345", ".123456")
    for suffix in ("Z", "+00:00")
])
def test_audit_preserves_valid_utc_timestamp_formats(tmp_path, field, value):
    payload = _audit_with_global_refusal(tmp_path)
    rows = payload["refusals" if field == "refused_at_utc" else "reservations"]
    rows[0][field] = value
    file = tmp_path / "audit-valid-timestamp.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    assert verify_audit_file(file) == []


def test_audit_rejects_global_refusal_with_understated_provider_history(tmp_path):
    payload = _audit_with_global_refusal(tmp_path)
    payload["refusals"][0]["provider_count"] = 0
    file = tmp_path / "audit-global-history.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    assert "audit refusal counts contradict reservation history" in verify_audit_file(file)


@pytest.mark.parametrize("global_count,valid", [(2, True), (1, False)])
def test_audit_provider_refusal_matches_its_reservation_prefix(tmp_path, global_count, valid):
    raw = _raw()
    raw.update(
        maximum_total_physical_attempts=3,
        provider_ceilings={"openalex": 1, "crossref": 2},
    )
    governor = ab.AttemptGovernor(ab.parse_budget(raw), tmp_path / "ledger.sqlite")
    governor.ledger.initialize()
    governor.ledger.reserve("crossref", "acquisition")
    governor.ledger.reserve("openalex", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted):
        governor.ledger.reserve("openalex", "acquisition")
    governor.ledger.reserve("crossref", "acquisition")
    payload = ab.build_audit(governor, repo_root=tmp_path)
    payload["refusals"][0]["global_count"] = global_count
    file = tmp_path / "audit-provider-history.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    errors = verify_audit_file(file)
    if valid:
        assert errors == []  # Later reservations do not invalidate an earlier refusal.
    else:
        assert "audit refusal counts contradict reservation history" in errors


def test_sqlite_same_named_ineffective_trigger_is_rejected(tmp_path):
    approved = ab.parse_budget(_raw())
    path = tmp_path / "ledger.sqlite"
    ledger = ab.AttemptLedger(path, approved)
    ledger.initialize()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER attempts_no_delete")
        conn.execute(
            "CREATE TRIGGER attempts_no_delete BEFORE DELETE ON attempts "
            "BEGIN SELECT 1; END"
        )
    with pytest.raises(ab.LedgerCorruptError):
        ledger.verify()


@pytest.mark.parametrize("name,definition", [
    (
        "attempts_no_delete",
        "BEFORE DELETE ON attempts WHEN 0 "
        "BEGIN SELECT RAISE(ABORT, 'attempts are append-only: no refunds'); END",
    ),
    (
        "attempts_immutable_identity",
        "BEFORE UPDATE OF attempt_id ON attempts "
        "BEGIN SELECT RAISE(ABORT, 'attempt reservation fields are immutable'); END",
    ),
    (
        "attempts_no_reopen",
        "BEFORE UPDATE ON attempts WHEN OLD.status = 'completed' AND 0 "
        "BEGIN SELECT RAISE(ABORT, 'completed attempts are immutable'); END",
    ),
    (
        "attempts_no_reopen",
        "BEFORE UPDATE ON attempts WHEN OLD.status = 'COMPLETED' "
        "BEGIN SELECT RAISE(ABORT, 'completed attempts are immutable'); END",
    ),
], ids=["delete-when-zero", "identity-missing-columns", "reopen-when-zero", "reopen-literal-case"])
def test_sqlite_rejects_weakened_complete_trigger_definitions(tmp_path, name, definition):
    path = tmp_path / "ledger.sqlite"
    ledger = ab.AttemptLedger(path, ab.parse_budget(_raw()))
    ledger.initialize()
    reservation = ledger.reserve("openalex", "acquisition")
    ledger.complete(reservation, "success", 200)
    with sqlite3.connect(path) as conn:
        conn.execute(f"DROP TRIGGER {name}")
        conn.execute(f"CREATE TRIGGER {name} {definition}")
    with pytest.raises(ab.LedgerCorruptError, match="protection"):
        ledger.verify()
    # Cached prior verification cannot permit another grant under a weakened trigger.
    with pytest.raises(ab.LedgerCorruptError, match="protection"):
        ledger.reserve("openalex", "acquisition")
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM attempts").fetchone() == (1,)


def test_sqlite_accepts_complete_trigger_definitions_with_harmless_formatting(tmp_path):
    path = tmp_path / "ledger.sqlite"
    ledger = ab.AttemptLedger(path, ab.parse_budget(_raw()))
    ledger.initialize()
    with sqlite3.connect(path) as conn:
        definitions = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        for name, definition in definitions:
            conn.execute(f"DROP TRIGGER {name}")
            # SQLite preserves SQL casing and internal whitespace but omits the final ';'.
            conn.execute("\n" + definition.lower().replace(" before ", "\nbefore\n") + ";\n")
    ledger.verify()
    reservation = ledger.reserve("openalex", "acquisition")
    ledger.complete(reservation, "success", 200)
    with sqlite3.connect(path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="no refunds"):
            conn.execute("DELETE FROM attempts")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE attempts SET status='reserved'")
    assert len(ledger.snapshot()["attempts"]) == 1


def test_sqlite_reservation_revalidates_protections_after_prior_success(tmp_path):
    approved = ab.parse_budget(_raw())
    path = tmp_path / "ledger.sqlite"
    ledger = ab.AttemptLedger(path, approved)
    ledger.initialize()
    ledger.reserve("openalex", "acquisition")
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER attempts_no_delete")
    with pytest.raises(ab.LedgerCorruptError):
        ledger.reserve("openalex", "acquisition")


def test_postgres_snapshot_declares_repeatable_read_and_authorization_lock() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "src" / "scientific_sources" / "attempt_postgres_ledger.py"
    ).read_text(encoding="utf-8")
    snapshot = source.split("    def snapshot(", 1)[1]
    assert "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" in snapshot
    assert "self._check_authorization(cur, lock=True)" in snapshot
