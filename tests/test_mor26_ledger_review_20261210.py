"""Ledger review regressions; fake HTTP and isolated PostgreSQL only."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.scientific_sources import attempt_budget as ab
from src.scientific_sources import attempt_postgres_ledger as pg
from tests.postgres_test_support import isolated_postgres_dsn as _isolated_postgres_dsn  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]

# Frozen pre-origin SQLite schema. This permits testing the supported upgrade
# without depending on git history or deriving the old shape from new code.
_LEGACY_SQLITE_DDL = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE attempts(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK(purpose IN ('health','acquisition','retry')),
    status TEXT NOT NULL CHECK(status IN ('reserved','completed')),
    outcome TEXT,
    http_status INTEGER,
    reserved_at TEXT NOT NULL,
    completed_at TEXT,
    global_count_after INTEGER NOT NULL,
    provider_count_after INTEGER NOT NULL
);
CREATE TABLE refusals(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    purpose TEXT NOT NULL,
    reason TEXT NOT NULL,
    refused_at TEXT NOT NULL,
    global_count INTEGER NOT NULL,
    provider_count INTEGER NOT NULL
);
CREATE TRIGGER attempts_no_delete BEFORE DELETE ON attempts
BEGIN SELECT RAISE(ABORT, 'attempts are append-only: no refunds'); END;
CREATE TRIGGER attempts_immutable_identity
BEFORE UPDATE OF seq, attempt_id, provider, purpose, reserved_at,
    global_count_after, provider_count_after ON attempts
BEGIN SELECT RAISE(ABORT, 'attempt reservation fields are immutable'); END;
CREATE TRIGGER attempts_no_reopen BEFORE UPDATE ON attempts
WHEN OLD.status = 'completed'
BEGIN SELECT RAISE(ABORT, 'completed attempts are immutable'); END;
"""


def _budget(maximum=3, ceilings=None, *, run="runner-a", attempt=1):
    return ab.parse_budget({
        "schema_version": ab.BUDGET_SCHEMA_VERSION,
        "acquisition_id": "review-acquisition",
        "budget_id": "review-budget",
        "plan_sha256": "a" * 64,
        "workflow_run_id": run,
        "run_attempt": attempt,
        "maximum_total_physical_attempts": maximum,
        "provider_ceilings": ceilings or {},
    })


@pytest.mark.parametrize("metadata", [
    {"outcome": "success"},
    {"http_status": 200},
    {"completed_at": "2026-12-10T00:00:00Z"},
    {"outcome": "success", "http_status": 200, "completed_at": "2026-12-10T00:00:00Z"},
])
def test_sqlite_pending_completion_metadata_blocks_cached_dispatch(tmp_path, monkeypatch, metadata):
    budget = _budget()
    path = tmp_path / "ledger.sqlite"
    ledger = ab.AttemptLedger(path, budget)
    ledger.initialize()
    ledger.reserve("scopus", "acquisition")
    with sqlite3.connect(path) as conn:
        fields = ",".join(f"{field}=?" for field in metadata)
        conn.execute(f"UPDATE attempts SET {fields}", tuple(metadata.values()))
    governor = SimpleNamespace(budget=budget, ledger=ledger)
    monkeypatch.setattr(ab, "require_governor", lambda: governor)
    dispatch = Mock()
    monkeypatch.setattr(ab, "_dispatch_request", dispatch)
    with pytest.raises(ab.LedgerCorruptError):
        ab.governed_urlopen("https://example.invalid", timeout=1, provider="scopus")
    dispatch.assert_not_called()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM attempts").fetchone() == (1,)


@pytest.mark.parametrize("metadata", [
    {"status": "completed", "outcome": "success"},
    {"status": "completed", "outcome": "success", "completed_at": "not-a-timestamp"},
    {"status": "completed", "outcome": "success", "completed_at": "2020-01-01T00:00:00Z"},
    {"status": "completed", "outcome": "success", "http_status": "bad", "completed_at": "2099-01-01T00:00:00Z"},
])
def test_sqlite_completed_metadata_must_be_consistent(tmp_path, metadata):
    ledger = ab.AttemptLedger(tmp_path / "ledger.sqlite", _budget())
    ledger.initialize()
    ledger.reserve("scopus", "acquisition")
    with sqlite3.connect(ledger.path) as conn:
        fields = ",".join(f"{field}=?" for field in metadata)
        conn.execute(f"UPDATE attempts SET {fields}", tuple(metadata.values()))
    with pytest.raises(ab.LedgerCorruptError):
        ledger.reserve("scopus", "acquisition")


def test_sqlite_resume_preserves_both_execution_origins_and_shared_ceiling(tmp_path):
    path = tmp_path / "ledger.sqlite"
    budget_a = _budget(2)
    first = ab.AttemptLedger(path, budget_a)
    first.initialize()
    first.complete(first.reserve("crossref", "acquisition"), "success", 200)
    budget_b = replace(budget_a, workflow_run_id="runner-b", run_attempt=2)
    assert budget_a.sha256() == budget_b.sha256()
    second = ab.AttemptLedger(path, budget_b)
    second.initialize()
    second.reserve("crossref", "retry")
    with pytest.raises(ab.AttemptBudgetExhausted):
        second.reserve("openalex", "acquisition")
    audit = ab.build_audit(SimpleNamespace(budget=budget_b, ledger=second), repo_root=tmp_path)
    assert [(r["workflow_run_id"], r["run_attempt"]) for r in audit["reservations"]] == [
        ("runner-a", 1), ("runner-b", 2),
    ]
    assert [(r["workflow_run_id"], r["run_attempt"]) for r in audit["refusals"]] == [("runner-b", 2)]
    assert audit["counters"]["reserved_total"] == 2
    assert audit["schema_version"] == "physical_attempt_audit/3"


@pytest.mark.parametrize("table,mutation", [
    ("attempts", "UPDATE attempts SET workflow_run_id='wrong'"),
    ("attempts", "UPDATE attempts SET run_attempt=99"),
    ("refusals", "UPDATE refusals SET workflow_run_id='wrong'"),
    ("refusals", "DELETE FROM refusals"),
])
def test_sqlite_execution_history_is_immutable(tmp_path, table, mutation):
    ledger = ab.AttemptLedger(tmp_path / "ledger.sqlite", _budget(1))
    ledger.initialize()
    ledger.reserve("openalex", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted):
        ledger.reserve("openalex", "acquisition")
    with sqlite3.connect(ledger.path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(mutation)
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,)


def _legacy_sqlite(path, budget):
    with sqlite3.connect(path) as conn:
        conn.executescript(_LEGACY_SQLITE_DDL)
        conn.executemany("INSERT INTO meta(key,value) VALUES (?,?)", [
            ("schema_version", ab.LEDGER_SCHEMA_VERSION),
            ("acquisition_id", budget.acquisition_id),
            ("budget_id", budget.budget_id),
            ("budget_sha256", budget.sha256()),
            ("created_at", "2026-01-01T00:00:00Z"),
        ])
        conn.execute(
            "INSERT INTO attempts(attempt_id,provider,purpose,status,outcome,http_status,"
            "reserved_at,completed_at,global_count_after,provider_count_after)"
            " VALUES (?,'openalex','acquisition','completed','success',200,"
            "'2026-01-01T00:00:00Z','2026-01-01T00:00:01Z',1,1)",
            (f"{budget.budget_id}:000001",),
        )
        conn.execute(
            "INSERT INTO refusals(provider,purpose,reason,refused_at,global_count,provider_count)"
            " VALUES ('openalex','acquisition',?,'2026-01-01T00:00:02Z',1,1)",
            (ab.REFUSAL_PROVIDER,),
        )


def test_legacy_sqlite_requires_explicit_upgrade_and_preserves_history(tmp_path):
    budget = _budget(2, {"openalex": 1}, run="runner-b", attempt=2)
    path = tmp_path / "legacy.sqlite"
    _legacy_sqlite(path, budget)
    ledger = ab.AttemptLedger(path, budget)
    with pytest.raises(ab.LedgerCorruptError, match="migration"):
        ledger.reserve("crossref", "acquisition")
    with sqlite3.connect(path) as conn:
        original_meta = conn.execute("SELECT key,value FROM meta ORDER BY key").fetchall()
        original_attempts = conn.execute("SELECT * FROM attempts").fetchall()
        original_refusals = conn.execute("SELECT * FROM refusals").fetchall()
    ledger.initialize()
    ledger.initialize()  # The explicit upgrade is idempotent.
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT key,value FROM meta ORDER BY key").fetchall() == original_meta
        assert [r[:-2] for r in conn.execute("SELECT * FROM attempts")] == original_attempts
        assert [r[:-2] for r in conn.execute("SELECT * FROM refusals")] == original_refusals
    ledger.reserve("crossref", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted):
        ledger.reserve("scopus", "acquisition")
    audit = ab.build_audit(SimpleNamespace(budget=budget, ledger=ledger), repo_root=tmp_path)
    assert [(r["workflow_run_id"], r["run_attempt"]) for r in audit["reservations"]] == [
        ("", 0), ("runner-b", 2),
    ]
    assert [(r["workflow_run_id"], r["run_attempt"]) for r in audit["refusals"]] == [
        ("", 0), ("runner-b", 2),
    ]
    assert audit["budget_sha256"] == budget.sha256()


@pytest.mark.parametrize("corruption", [
    "DROP TRIGGER attempts_no_delete",
    "UPDATE meta SET value='wrong' WHERE key='budget_sha256'",
    "ALTER TABLE attempts ADD COLUMN workflow_run_id TEXT NOT NULL DEFAULT ''",
])
def test_legacy_sqlite_upgrade_rejects_unverified_or_partial_schema(tmp_path, corruption):
    budget = _budget(2, {"openalex": 1})
    path = tmp_path / "legacy.sqlite"
    _legacy_sqlite(path, budget)
    with sqlite3.connect(path) as conn:
        conn.execute(corruption)
    with pytest.raises(ab.LedgerCorruptError):
        ab.AttemptLedger(path, budget).initialize()
    with sqlite3.connect(path) as conn:
        assert "run_attempt" not in {r[1] for r in conn.execute("PRAGMA table_info(attempts)")}
        assert conn.execute("SELECT count(*) FROM attempts").fetchone() == (1,)


@pytest.mark.parametrize("origin", [("private/path", 1), ("runner", -1), ("runner", 0.5), ("runner", "bad")])
def test_sqlite_rejects_malformed_persisted_origin_before_reservation(tmp_path, origin):
    ledger = ab.AttemptLedger(tmp_path / "ledger.sqlite", _budget())
    ledger.initialize()
    # Corrupt storage independent of ordinary origin immutability constraints.
    with sqlite3.connect(ledger.path) as conn:
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute(
            "INSERT INTO attempts(attempt_id,provider,purpose,status,reserved_at,"
            "global_count_after,provider_count_after,workflow_run_id,run_attempt)"
            " VALUES (?,'openalex','acquisition','reserved','2026-01-01T00:00:00Z',1,1,?,?)",
            (f"{ledger.budget.budget_id}:000001", *origin),
        )
    with pytest.raises(ab.LedgerCorruptError):
        ledger.reserve("openalex", "acquisition")


@pytest.mark.parametrize("origin", [("private/path", 1), ("runner", True), ("runner", -1), (None, 1)])
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_direct_budget_origin_is_checked_before_any_reservation(tmp_path, monkeypatch, origin, backend):
    approved = _budget()
    invalid = replace(approved, workflow_run_id=origin[0], run_attempt=origin[1])
    assert invalid.sha256() == approved.sha256()
    if backend == "sqlite":
        path = tmp_path / "ledger.sqlite"
        ab.AttemptLedger(path, approved).initialize()
        ledger = ab.AttemptLedger(path, invalid)
    else:
        ledger = pg.PostgresAttemptLedger("fixture-only", invalid)
        open_connection = Mock()
        monkeypatch.setattr(ledger, "_open", open_connection)
    with pytest.raises(ab.BudgetConfigurationError, match="execution provenance"):
        ledger.reserve("openalex", "acquisition")
    if backend == "sqlite":
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT count(*) FROM attempts").fetchone() == (0,)
            assert conn.execute("SELECT count(*) FROM refusals").fetchone() == (0,)
    else:
        open_connection.assert_not_called()


class _Cursor:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.executed = []

    def execute(self, query, params=()):
        self.executed.append((query, params))

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _HistoryCursor(_Cursor):
    def __init__(self, attempts, refusals=()):
        super().__init__(attempts)
        self.refusals = list(refusals)

    def fetchall(self):
        return self.refusals if "FROM mor26_private.refusals" in self.executed[-1][0] else self.rows


def _pg_row(provider="custom_provider", **updates):
    row = {
        "seq": 1, "provider": provider, "purpose": "acquisition", "status": "reserved", "outcome": None,
        "global_count_after": 1, "provider_count_after": 1, "http_status": None,
        "reserved_at": "2026-01-01T00:00:00Z", "completed_at": None,
        "attempt_id": "review-budget:000001", "workflow_run_id": "runner-a", "run_attempt": 1,
    }
    row.update(updates)
    return tuple(row.values())


@pytest.mark.parametrize("ceilings,provider", [({}, "openalex"), ({}, "custom_provider"), ({"openalex": 0}, "crossref")])
def test_postgres_validates_global_only_history(ceilings, provider):
    ledger = pg.PostgresAttemptLedger("fixture-only", _budget(2, ceilings))
    assert ledger._validated_counts(_HistoryCursor([_pg_row(provider)])) == (1, {provider: 1})


@pytest.mark.parametrize("changes", [
    {"provider": "private/path"}, {"provider": None},
    {"outcome": "success"}, {"http_status": 200}, {"completed_at": "2026-01-01T00:00:01Z"},
    {"workflow_run_id": "private/path"}, {"run_attempt": True}, {"run_attempt": -1},
    {"attempt_id": "wrong-budget:000001"},
])
def test_postgres_rejects_malformed_history_before_grant(changes):
    ledger = pg.PostgresAttemptLedger("fixture-only", _budget())
    with pytest.raises(ab.LedgerCorruptError):
        ledger._validated_counts(_HistoryCursor([_pg_row(**changes)]))


def test_postgres_rejects_provider_overrun_and_malformed_refusal_origin():
    ledger = pg.PostgresAttemptLedger("fixture-only", _budget(3, {"openalex": 0}))
    with pytest.raises(ab.LedgerCorruptError, match="provider ceiling"):
        ledger._validated_counts(_HistoryCursor([_pg_row("openalex")]))
    ledger = pg.PostgresAttemptLedger("fixture-only", _budget())
    with pytest.raises(ab.LedgerCorruptError, match="refusal execution provenance"):
        ledger._validated_counts(_HistoryCursor([_pg_row()], [("private/path", 1)]))


def test_postgres_global_only_reservation_uses_shared_global_cap(monkeypatch):
    ledger = pg.PostgresAttemptLedger("fixture-only", _budget(1))
    ledger._verified = True
    cursor = _Cursor()
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    connection.cursor.return_value = cursor
    monkeypatch.setattr(ledger, "_open", lambda: connection)
    monkeypatch.setattr(ledger, "_check_authorization", lambda *a, **k: None)
    counts = iter([(0, {}), (1, {"custom_provider": 1})])
    monkeypatch.setattr(ledger, "_validated_counts", lambda cur: next(counts))
    reservation = ledger.reserve("custom_provider", "acquisition")
    assert reservation.global_count == 1
    with pytest.raises(ab.AttemptBudgetExhausted, match=ab.REFUSAL_GLOBAL):
        ledger.reserve("openalex", "acquisition")
    assert sum("INSERT INTO mor26_private.attempts" in q for q, _ in cursor.executed) == 1
    assert sum("INSERT INTO mor26_private.refusals" in q for q, _ in cursor.executed) == 1
    assert all("workflow_run_id" in q and "run_attempt" in q for q, _ in cursor.executed)
    assert all(params[-2:] == ("runner-a", 1) for _, params in cursor.executed)


def _provision(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        conn.execute((ROOT / "sql/mor26_private_attempt_ledger.sql").read_text())


def _authorize(dsn, budget):
    import psycopg
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO mor26_private.authorizations"
            " (acquisition_id,budget_id,schema_version,budget_sha256,"
            " maximum_total_physical_attempts,provider_ceilings_json)"
            " VALUES (%s,%s,%s,%s,%s,%s::jsonb)",
            (budget.acquisition_id, budget.budget_id, ab.LEDGER_SCHEMA_VERSION,
             budget.sha256(), budget.maximum_total_physical_attempts, json.dumps(dict(budget.provider_ceilings))),
        )


def test_postgres_resume_global_only_retains_origins(isolated_postgres_dsn):
    dsn = isolated_postgres_dsn
    _provision(dsn)
    budget_a = _budget(2)
    _authorize(dsn, budget_a)
    first = pg.PostgresAttemptLedger(dsn, budget_a)
    first.complete(first.reserve("custom_provider", "acquisition"), "success", 200)
    budget_b = replace(budget_a, workflow_run_id="runner-b", run_attempt=2)
    second = pg.PostgresAttemptLedger(dsn, budget_b)
    second.reserve("openalex", "retry")
    with pytest.raises(ab.AttemptBudgetExhausted):
        second.reserve("scopus", "acquisition")
    audit = ab.build_audit(SimpleNamespace(budget=budget_b, ledger=second), repo_root=ROOT)
    assert [(r["workflow_run_id"], r["run_attempt"]) for r in audit["reservations"]] == [
        ("runner-a", 1), ("runner-b", 2),
    ]
    assert [(r["workflow_run_id"], r["run_attempt"]) for r in audit["refusals"]] == [("runner-b", 2)]
    assert audit["budget_sha256"] == budget_a.sha256()


def test_postgres_optional_provider_cap_and_global_precedence(isolated_postgres_dsn):
    dsn = isolated_postgres_dsn
    _provision(dsn)
    budget = _budget(2, {"openalex": 1})
    _authorize(dsn, budget)
    ledger = pg.PostgresAttemptLedger(dsn, budget)
    ledger.reserve("openalex", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted, match=ab.REFUSAL_PROVIDER):
        ledger.reserve("openalex", "acquisition")
    ledger.reserve("custom_provider", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted, match=ab.REFUSAL_GLOBAL):
        ledger.reserve("openalex", "acquisition")


def test_postgres_additive_upgrade_preserves_unknown_origins_and_authorization(isolated_postgres_dsn):
    import psycopg

    dsn = isolated_postgres_dsn
    _provision(dsn)
    budget = _budget(2, {"openalex": 1})
    _authorize(dsn, budget)
    ledger = pg.PostgresAttemptLedger(dsn, budget)
    ledger.complete(ledger.reserve("openalex", "acquisition"), "success", 200)
    with pytest.raises(ab.AttemptBudgetExhausted):
        ledger.reserve("openalex", "acquisition")
    with psycopg.connect(dsn) as conn:
        original_auth = conn.execute("SELECT * FROM mor26_private.authorizations").fetchall()
        # A retained pre-origin shape, including actual reservation/refusal rows.
        for table in ("attempts", "refusals"):
            conn.execute(f"ALTER TABLE mor26_private.{table} DROP COLUMN workflow_run_id, DROP COLUMN run_attempt")
    with pytest.raises(ab.LedgerUnavailableError):
        ledger.reserve("crossref", "acquisition")
    _provision(dsn)
    _provision(dsn)
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT * FROM mor26_private.authorizations").fetchall() == original_auth
    resumed_budget = replace(budget, workflow_run_id="runner-b", run_attempt=2)
    resumed = pg.PostgresAttemptLedger(dsn, resumed_budget)
    resumed.reserve("crossref", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted):
        resumed.reserve("scopus", "acquisition")
    audit = ab.build_audit(SimpleNamespace(budget=resumed_budget, ledger=resumed), repo_root=ROOT)
    assert [(r["workflow_run_id"], r["run_attempt"]) for r in audit["reservations"]] == [
        ("", 0), ("runner-b", 2),
    ]
    assert [(r["workflow_run_id"], r["run_attempt"]) for r in audit["refusals"]] == [
        ("", 0), ("runner-b", 2),
    ]
    assert audit["budget_sha256"] == budget.sha256()


def test_postgres_origin_is_immutable_even_during_completion(isolated_postgres_dsn):
    import psycopg

    dsn = isolated_postgres_dsn
    _provision(dsn)
    budget = _budget(1)
    _authorize(dsn, budget)
    ledger = pg.PostgresAttemptLedger(dsn, budget)
    reservation = ledger.reserve("openalex", "acquisition")
    with pytest.raises(psycopg.errors.RaiseException, match="cannot be rewritten"):
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "UPDATE mor26_private.attempts SET status='completed',outcome='success',"
                "completed_at='2099-01-01T00:00:00Z',workflow_run_id='wrong',run_attempt=99"
            )
    ledger.complete(reservation, "success", 200)
    with pytest.raises(ab.AttemptBudgetExhausted):
        ledger.reserve("openalex", "acquisition")
    with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
        with psycopg.connect(dsn) as conn:
            conn.execute("UPDATE mor26_private.refusals SET workflow_run_id='wrong'")
    snapshot = ledger.snapshot()
    assert snapshot["attempts"][0][-2:] == ("runner-a", 1)
    assert snapshot["refusals"][0][-2:] == ("runner-a", 1)
