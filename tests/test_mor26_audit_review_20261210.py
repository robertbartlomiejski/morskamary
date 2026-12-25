"""Fixture-only regressions for audit identity, sanitization and run provenance."""
from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

from scripts import manage_physical_attempt_budget as manager
from src.scientific_sources import attempt_budget as ab
from src.scientific_sources.attempt_audit_validator import verify_audit_file
from src.scientific_sources.attempt_postgres_ledger import PostgresAttemptLedger


def _budget(run_id: str = "run-a", run_attempt: int = 1):
    return ab.parse_budget({
        "schema_version": ab.BUDGET_SCHEMA_VERSION,
        "acquisition_id": "audit-review-acquisition",
        "budget_id": "audit-review-budget",
        "plan_sha256": "a" * 64,
        "workflow_run_id": run_id,
        "run_attempt": run_attempt,
        "maximum_total_physical_attempts": 2,
        "provider_ceilings": {"openalex": 1},
    })


def _audit(root: Path) -> dict:
    governor = ab.AttemptGovernor(_budget(), root / "ledger.sqlite")
    governor.ledger.initialize()
    reservation = governor.ledger.reserve("openalex", "acquisition")
    governor.ledger.complete(reservation, "success", 200)
    with pytest.raises(ab.AttemptBudgetExhausted):
        governor.ledger.reserve("openalex", "acquisition")
    governor.ledger.reserve("crossref", "acquisition")
    payload = ab.build_audit(governor, repo_root=root)
    assert _verify(root, payload) == []
    return payload


def _verify(root: Path, payload: dict, **kwargs) -> list[str]:
    path = root / "audit.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return verify_audit_file(path, **kwargs)


@pytest.mark.parametrize("location", [
    "D:/private/ledger.sqlite", r"D:\private\ledger.sqlite",
    "Z:ledger.sqlite", "d:relative/ledger.sqlite", "A:",
    "/opt/private/ledger.sqlite", r"\private\ledger.sqlite",
    r"\\server\share\ledger.sqlite", "//server/share/ledger.sqlite",
    r"\\?\D:\private\ledger.sqlite", r"\\.\D:\private\ledger.sqlite",
    "../ledger.sqlite", "nested/../../ledger.sqlite", r"nested\..\ledger.sqlite",
])
def test_audit_rejects_all_rooted_drive_qualified_and_parent_paths(tmp_path, location):
    payload = _audit(tmp_path)
    payload["ledger_path"] = location
    errors = _verify(tmp_path, payload)
    assert "audit ledger path is invalid" in errors
    assert location not in "\n".join(errors)


@pytest.mark.parametrize("location", [
    "outputs/governance/ledger.sqlite", "ledger.sqlite",
    "[redacted-out-of-repository]", "shared-postgresql-ledger",
])
def test_audit_preserves_relative_and_redacted_ledger_locations(tmp_path, location):
    payload = _audit(tmp_path)
    payload["ledger_path"] = location
    assert _verify(tmp_path, payload) == []


@pytest.mark.parametrize("attempt_id", [
    "different-budget:000099", "audit-review-budget:000099",
    "audit-review-budget:000000", "audit-review-budget:1",
    "audit-review-budget:0000001", "audit-review-budget:000001\n",
    "audit-review-budget:000001-extra", 1, None, ["audit-review-budget:000001"],
])
def test_audit_requires_exact_budget_and_ordinal_reservation_id(tmp_path, attempt_id):
    payload = _audit(tmp_path)
    payload["reservations"][0]["attempt_id"] = attempt_id
    assert "audit reservation identity or status invalid" in _verify(tmp_path, payload)


def test_audit_rejects_swapped_unique_reservation_ids(tmp_path):
    payload = _audit(tmp_path)
    first, second = payload["reservations"]
    first["attempt_id"], second["attempt_id"] = second["attempt_id"], first["attempt_id"]
    assert "audit reservation identity or status invalid" in _verify(tmp_path, payload)


@pytest.mark.parametrize("collection", ["reservations", "refusals"])
@pytest.mark.parametrize("field,value", [
    ("workflow_run_id", None), ("workflow_run_id", 42),
    ("workflow_run_id", "bad/run"), ("workflow_run_id", "bad\nrun"),
    ("workflow_run_id", "x" * 129), ("workflow_run_id", ["run-a"]),
    ("run_attempt", True), ("run_attempt", -1),
    ("run_attempt", 1.0), ("run_attempt", "1"),
])
def test_audit_validates_each_stored_execution_origin(tmp_path, collection, field, value):
    payload = _audit(tmp_path)
    payload[collection][0][field] = value
    assert _verify(tmp_path, payload)


@pytest.mark.parametrize("value", [True, 1.0])
def test_current_audit_run_attempt_requires_an_integer_not_numeric_equality(tmp_path, value):
    payload = _audit(tmp_path)
    payload["run_attempt"] = value
    assert "audit identity or authorization digest mismatch" in _verify(tmp_path, payload)


@pytest.mark.parametrize("collection", ["reservations", "refusals"])
@pytest.mark.parametrize("field", ["workflow_run_id", "run_attempt"])
def test_current_audit_requires_both_origin_fields(tmp_path, collection, field):
    payload = _audit(tmp_path)
    del payload[collection][0][field]
    assert _verify(tmp_path, payload)


def test_audit_accepts_truthful_unknown_legacy_origins(tmp_path):
    payload = _audit(tmp_path)
    for collection in ("reservations", "refusals"):
        for row in payload[collection]:
            row["workflow_run_id"], row["run_attempt"] = "", 0
    assert _verify(tmp_path, payload) == []


def test_resumed_audit_preserves_two_runs_and_refusal_origins(tmp_path):
    first = ab.AttemptGovernor(_budget("run-a", 1), tmp_path / "ledger.sqlite")
    first.ledger.initialize()
    first.ledger.reserve("openalex", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted):
        first.ledger.reserve("openalex", "acquisition")
    second = ab.AttemptGovernor(_budget("run-b", 2), tmp_path / "ledger.sqlite")
    second.ledger.verify()
    second.ledger.reserve("crossref", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted):
        second.ledger.reserve("crossref", "acquisition")
    assert first.budget.sha256() == second.budget.sha256()
    payload = ab.build_audit(second, repo_root=tmp_path)
    assert payload["workflow_run_id"] == "run-b"
    for collection in ("reservations", "refusals"):
        assert [(row["workflow_run_id"], row["run_attempt"])
                for row in payload[collection]] == [("run-a", 1), ("run-b", 2)]
    assert payload["counters"]["reserved_total"] == 2
    assert _verify(tmp_path, payload) == []


def _legacy(payload: dict) -> dict:
    legacy = copy.deepcopy(payload)
    legacy["schema_version"] = "physical_attempt_audit/2"
    for collection in ("reservations", "refusals"):
        for row in legacy[collection]:
            del row["workflow_run_id"]
            del row["run_attempt"]
    return legacy


def test_historical_v2_verification_requires_explicit_opt_in(tmp_path):
    legacy = _legacy(_audit(tmp_path))
    assert "audit schema mismatch" in _verify(tmp_path, legacy)
    assert _verify(tmp_path, legacy, allow_legacy=True) == []
    assert all("workflow_run_id" not in row for row in legacy["reservations"])


def test_legacy_opt_in_does_not_permit_malformed_current_audits(tmp_path):
    payload = _audit(tmp_path)
    del payload["reservations"][0]["workflow_run_id"]
    assert _verify(tmp_path, payload, allow_legacy=True)


def test_legacy_opt_in_rejects_hybrid_old_and_new_row_schema(tmp_path):
    payload = _legacy(_audit(tmp_path))
    payload["reservations"][0]["workflow_run_id"] = "invented-run"
    assert _verify(tmp_path, payload, allow_legacy=True)


def test_verify_cli_is_read_only_and_legacy_permission_is_local(tmp_path, monkeypatch, capsys):
    payload = _legacy(_audit(tmp_path))
    path = tmp_path / "historical-audit.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = path.read_bytes()

    def forbidden(*args, **kwargs):
        raise AssertionError("read-only artifact verification opened a ledger")

    monkeypatch.setattr(ab.AttemptGovernor, "from_env", forbidden)
    monkeypatch.setattr(ab, "_connect", forbidden)
    monkeypatch.setattr(PostgresAttemptLedger, "_open", forbidden)
    assert manager.main(["verify", "--audit", str(path)]) == 1
    assert manager.main(["verify", "--audit", str(path), "--allow-legacy"]) == 0
    assert "does not establish current-run acceptance" in capsys.readouterr().out
    assert path.read_bytes() == before
    assert verify_audit_file(path)


def test_default_fixture_isolates_inherited_postgres_configuration(tmp_path_factory, monkeypatch):
    # Execute the actual session fixture with a hostile inherited selection.
    # A PostgreSQL constructor must never connect, even before the assertions.
    monkeypatch.setenv(ab.ENV_LEDGER_BACKEND, "postgres")
    monkeypatch.setenv(ab.ENV_LEDGER_DSN, "postgresql://fixture.invalid/unreachable")
    connection_attempts = []

    def forbidden(*args, **kwargs):
        connection_attempts.append(True)
        raise AssertionError("default fixture contacted PostgreSQL")

    monkeypatch.setattr(PostgresAttemptLedger, "_open", forbidden)
    path = Path(__file__).with_name("conftest.py")
    spec = importlib.util.spec_from_file_location("audit_fixture_isolation", path)
    assert spec and spec.loader
    fixture_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture_module)
    active = fixture_module.fixture_attempt_budget.__wrapped__(tmp_path_factory)
    next(active)
    try:
        assert os.environ[ab.ENV_LEDGER_BACKEND] == "sqlite"
        assert ab.ENV_LEDGER_DSN not in os.environ
        governor = ab.require_governor()
        assert isinstance(governor.ledger, ab.AttemptLedger)
        reservation = governor.ledger.reserve("openalex", "acquisition")
        assert reservation.attempt_id.endswith(":000001")
        assert connection_attempts == []
    finally:
        active.close()
