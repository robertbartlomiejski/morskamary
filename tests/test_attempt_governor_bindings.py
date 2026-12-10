"""Regressions for SQLite filename identity and cached governor bindings."""
from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest

from src.scientific_sources import attempt_budget as ab
from src.scientific_sources.attempt_postgres_ledger import PostgresAttemptLedger


@pytest.fixture
def budget():
    return ab.parse_budget({
        "schema_version": "physical_attempt_budget/2",
        "acquisition_id": "binding-fixture",
        "budget_id": "binding-quota",
        "plan_sha256": "a" * 64,
        "workflow_run_id": "binding-run-a",
        "run_attempt": 1,
        "maximum_total_physical_attempts": 3,
        "provider_ceilings": {"crossref": 3},
    })


@pytest.mark.parametrize("filename", [
    "ledger%20run.sqlite", "ledger?mode=memory.sqlite", "ledger#fragment.sqlite",
    "ledger space.sqlite", "ledger-żółć.sqlite",
], ids=["percent", "query", "fragment", "space", "unicode"])
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_sqlite_ledger_uses_literal_filename(tmp_path, monkeypatch, budget, filename, relative):
    monkeypatch.chdir(tmp_path)
    path = Path(filename) if relative else tmp_path / filename
    ledger = ab.AttemptLedger(path, budget)
    ledger.initialize()
    reservation = ledger.reserve("crossref", "acquisition")
    ledger.complete(reservation, "success", 200)
    assert list(tmp_path.iterdir()) == [tmp_path / filename]
    assert ledger.snapshot()["attempts"][0][3:6] == ("completed", "success", 200)
    # Independent non-URI access confirms where the durable row was written.
    with sqlite3.connect(str(path)) as conn:
        assert conn.execute("SELECT count(*) FROM attempts").fetchone() == (1,)


@pytest.mark.parametrize("with_decoy", [False, True], ids=["missing", "decoded-decoy"])
def test_rw_mode_never_creates_or_opens_a_decoded_filename(tmp_path, with_decoy):
    literal = tmp_path / "ledger%20run.sqlite"
    decoy = tmp_path / "ledger run.sqlite"
    if with_decoy:
        with sqlite3.connect(str(decoy)) as conn:
            conn.execute("CREATE TABLE marker(value INTEGER)")
    before = set(tmp_path.iterdir())
    with pytest.raises(ab.LedgerUnavailableError):
        conn = ab._connect(literal, create=False)
        conn.close()
    assert not literal.exists()
    assert set(tmp_path.iterdir()) == before


@pytest.fixture
def configured_budget(tmp_path, monkeypatch, budget):
    budget_path = tmp_path / "budget.json"
    budget_path.write_text(json.dumps(budget.to_dict()), encoding="utf-8")
    monkeypatch.setenv(ab.ENV_BUDGET_FILE, str(budget_path))
    monkeypatch.setenv(ab.ENV_LEDGER_PATH, str(tmp_path / "ledger.sqlite"))
    monkeypatch.setenv(ab.ENV_LEDGER_BACKEND, "sqlite")
    monkeypatch.setenv(ab.ENV_RUN_ID, budget.workflow_run_id)
    monkeypatch.delenv(ab.ENV_LEDGER_DSN, raising=False)
    ab.reset_governor_cache()
    yield budget
    ab.reset_governor_cache()


@pytest.mark.parametrize("backend", ["postgres", " Postgres ", "POSTGRES"], ids=["canonical", "padded", "uppercase"])
@pytest.mark.parametrize("dsn_change", ["replace", "clear"])
def test_postgres_cache_tracks_dsn_for_every_accepted_backend_spelling(
    configured_budget, monkeypatch, backend, dsn_change,
):
    verified = []

    def verify(ledger):
        # Simulated verification isolates cache identity; no PostgreSQL or HTTP.
        if not ledger._dsn:
            raise ab.LedgerUnavailableError("fixture credentials missing")
        verified.append(ledger)

    monkeypatch.setattr(PostgresAttemptLedger, "verify", verify)
    monkeypatch.setenv(ab.ENV_LEDGER_BACKEND, backend)
    monkeypatch.setenv(ab.ENV_LEDGER_DSN, "fixture-connection-one")
    first = ab.require_governor()
    assert ab.require_governor() is first
    assert verified == [first.ledger]
    if dsn_change == "clear":
        monkeypatch.delenv(ab.ENV_LEDGER_DSN)
        with pytest.raises(ab.LedgerUnavailableError):
            ab.require_governor()
        assert verified == [first.ledger]
    else:
        monkeypatch.setenv(ab.ENV_LEDGER_DSN, "fixture-connection-two")
        second = ab.require_governor()
        assert second is not first
        assert second.ledger._dsn == "fixture-connection-two"
        assert verified == [first.ledger, second.ledger]
        assert ab.require_governor() is second


def test_equivalent_backend_spellings_reuse_same_verified_governor(configured_budget, monkeypatch):
    verified = []
    monkeypatch.setattr(PostgresAttemptLedger, "verify", lambda ledger: verified.append(ledger))
    monkeypatch.setenv(ab.ENV_LEDGER_DSN, "fixture-connection-one")
    monkeypatch.setenv(ab.ENV_LEDGER_BACKEND, " Postgres ")
    first = ab.require_governor()
    monkeypatch.setenv(ab.ENV_LEDGER_BACKEND, "postgres")
    assert ab.require_governor() is first
    assert verified == [first.ledger]


@pytest.mark.parametrize("initially_bound", [False, True], ids=["initially-unset", "initially-bound"])
def test_cached_governor_rejects_changed_run_before_reservation_or_dispatch(
    configured_budget, tmp_path, monkeypatch, initially_bound,
):
    ledger = ab.AttemptLedger(tmp_path / "ledger.sqlite", configured_budget)
    ledger.initialize()
    if not initially_bound:
        monkeypatch.delenv(ab.ENV_RUN_ID)
    dispatches = []

    def dispatch(request, *, timeout):
        dispatches.append(request)
        return io.BytesIO(b"fixture")

    monkeypatch.setattr(ab, "_dispatch_request", dispatch)
    with ab.governed_urlopen("https://example.invalid", timeout=1, provider="crossref") as response:
        assert response.read() == b"fixture"
    first = ab.require_governor()
    before = ledger.snapshot()
    assert before["attempts"][0][3:5] == ("completed", "success")
    monkeypatch.setenv(ab.ENV_RUN_ID, "binding-run-b")
    with pytest.raises(ab.BudgetConfigurationError, match="workflow_run_id"):
        ab.governed_urlopen("https://example.invalid", timeout=1, provider="crossref")
    assert ledger.snapshot() == before
    assert len(dispatches) == 1
    monkeypatch.setenv(ab.ENV_RUN_ID, " binding-run-a ")
    assert ab.require_governor() is first
