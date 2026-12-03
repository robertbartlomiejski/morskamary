"""Test-only MOR-26 shared PostgreSQL ledger on independent GitHub runners.

NO scientific-provider HTTP. The configured database is the only network I/O
except the explicit outage case, which targets an unreachable loopback port.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import io
import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from src.scientific_sources import attempt_budget as physical

from src.scientific_sources.attempt_budget import (
    AttemptBudgetExhausted,
    LedgerUnavailableError,
    parse_budget,
)
from src.scientific_sources.attempt_postgres_ledger import (
    PostgresAttemptLedger,
    _connection_error_reason,
)


TLS_CA_SHA256 = "700723581420dd1ac98fd7e9ac529f0ef210eadcaf87fc868a3ad7d114c2f3b7"
TLS_REQUIRED_FLAGS = (
    "verify_full", "non_tls_parameters_preserved", "client_tls_active",
    "expected_runtime_role", "transaction_read_only", "statement_timeout_ok",
    "lock_timeout_ok", "readonly_control_passed",
)
TLS_COUNT_FIELDS = ("authorizations", "attempts", "refusals", "rendezvous")
_CONTROL_REASONS = frozenset({
    "unknown_control", "runtime_tls_config_missing", "ca_unavailable", "ca_checksum_mismatch",
    "conninfo_parse_failed", "connection_identity_changed", "explicit_tls_missing",
    "readonly_cursor_failed", "readonly_begin_failed", "client_tls_read_failed", "session_read_failed",
    "client_tls_not_active", "backend_tls_type_invalid", "runtime_role_mismatch", "transaction_not_readonly",
    "statement_timeout_mismatch", "lock_timeout_mismatch", "counts_read_failed", "fixture_counts_invalid",
    "readonly_rollback_failed", "readonly_close_failed", "tls_evidence_invalid",
})


def _control_reason(value: object) -> str:
    return value if type(value) is str and value in _CONTROL_REASONS else "unknown_control"


class FixtureControlError(RuntimeError):
    """Only a closed diagnostic code may leave the fixture control boundary."""

    def __init__(self, reason: object) -> None:
        self._reason = _control_reason(reason)
        super().__init__(f"MOR-26 fixture control failed reason={self._reason}")

    @property
    def reason(self) -> str:
        return _control_reason(self._reason)


def configured_runtime_dsn(dsn: str, ca_path: str) -> tuple[str, dict[str, Any]]:
    """Change only explicit TLS parameters; never persist or report a DSN."""
    if not dsn.strip() or not ca_path.strip():
        raise FixtureControlError("runtime_tls_config_missing")
    try:
        certificate = Path(ca_path).resolve(strict=True)
        digest = hashlib.sha256(certificate.read_bytes()).hexdigest()
    except Exception:
        raise FixtureControlError("ca_unavailable") from None
    if digest != TLS_CA_SHA256:
        raise FixtureControlError("ca_checksum_mismatch")
    try:
        conninfo = importlib.import_module("psycopg.conninfo")
        original = conninfo.conninfo_to_dict(dsn)
        effective = conninfo.make_conninfo(
            dsn, sslmode="verify-full", sslrootcert=str(certificate),
        )
        configured = conninfo.conninfo_to_dict(effective)
        original_non_tls = {k: v for k, v in original.items() if k not in {"sslmode", "sslrootcert"}}
        configured_non_tls = {k: v for k, v in configured.items() if k not in {"sslmode", "sslrootcert"}}
    except Exception:
        raise FixtureControlError("conninfo_parse_failed") from None
    if original_non_tls != configured_non_tls:
        raise FixtureControlError("connection_identity_changed")
    if configured.get("sslmode") != "verify-full" or configured.get("sslrootcert") != str(certificate):
        raise FixtureControlError("explicit_tls_missing")
    return effective, {
        "ca_sha256": digest, "verify_full": True, "non_tls_parameters_preserved": True,
    }


def runtime_tls_control(dsn: str, approval: Any) -> dict[str, Any]:
    """Use production _open with real PostgreSQL, then only read our fixture."""
    ledger = PostgresAttemptLedger(dsn, approval)
    stage = "readonly_cursor_failed"
    try:
        conn = ledger._open()
        try:
            with conn.cursor() as cur:
                stage = "readonly_begin_failed"
                cur.execute("SET TRANSACTION READ ONLY")
                stage = "client_tls_read_failed"
                client_tls = conn.pgconn.ssl_in_use
                stage = "session_read_failed"
                cur.execute(
                    "SELECT COALESCE((SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()),false),"
                    " session_user = 'mor26_runtime_login' AND current_user = session_user,"
                    " current_setting('transaction_read_only') = 'on',"
                    " current_setting('statement_timeout')::interval = interval '10 seconds',"
                    " current_setting('lock_timeout')::interval = interval '5 seconds'"
                )
                backend_tls, runtime_role, read_only, statement_timeout, lock_timeout = cur.fetchone()
                if client_tls is not True:
                    raise FixtureControlError("client_tls_not_active")
                if type(backend_tls) is not bool:
                    raise FixtureControlError("backend_tls_type_invalid")
                for value, reason in (
                    (runtime_role, "runtime_role_mismatch"), (read_only, "transaction_not_readonly"),
                    (statement_timeout, "statement_timeout_mismatch"), (lock_timeout, "lock_timeout_mismatch"),
                ):
                    if value is not True:
                        raise FixtureControlError(reason)
                stage = "counts_read_failed"
                cur.execute(
                    "SELECT"
                    " (SELECT count(*) FROM mor26_private.authorizations WHERE acquisition_id=%s AND budget_id=%s),"
                    " (SELECT count(*) FROM mor26_private.attempts WHERE acquisition_id=%s AND budget_id=%s),"
                    " (SELECT count(*) FROM mor26_private.refusals WHERE acquisition_id=%s AND budget_id=%s),"
                    " (SELECT count(*) FROM mor26_private.rendezvous WHERE acquisition_id=%s AND budget_id=%s)",
                    ledger._key * 4,
                )
                counts = cur.fetchone()
                stage = "fixture_counts_invalid"
                if len(counts) != 4 or any(type(value) is not int or value < 0 for value in counts):
                    raise FixtureControlError("fixture_counts_invalid")
                stage = "readonly_cursor_failed"
        finally:
            try:
                conn.rollback()
            except Exception:
                raise FixtureControlError("readonly_rollback_failed") from None
            finally:
                try:
                    conn.close()
                except Exception:
                    raise FixtureControlError("readonly_close_failed") from None
    except LedgerUnavailableError:
        # Production _open already reports only an allowlisted error reason.
        raise
    except FixtureControlError:
        raise
    except Exception:
        raise FixtureControlError(stage) from None
    return {
        "client_tls_active": client_tls, "backend_tls_active": backend_tls,
        "expected_runtime_role": runtime_role, "transaction_read_only": read_only,
        "statement_timeout_ok": statement_timeout, "lock_timeout_ok": lock_timeout,
        "readonly_control_passed": True, "fixture_counts": dict(zip(TLS_COUNT_FIELDS, counts)),
    }


def validate_runtime_tls(doc: dict[str, Any]) -> None:
    """Bind every runner's observed read-only TLS control to its own fixture."""
    tls = doc.get("runtime_tls", {})
    expected_keys = set(TLS_REQUIRED_FLAGS) | {
        "schema", "acquisition_id", "budget_sha256", "ca_sha256", "backend_tls_active", "fixture_counts",
    }
    if not isinstance(tls, dict) or set(tls) != expected_keys:
        raise ValueError("MOR-26 TLS evidence is missing or malformed")
    if (
        tls["schema"] != "mor26_runtime_tls/1"
        or tls["acquisition_id"] != doc["acquisition_id"]
        or tls["budget_sha256"] != doc["budget_sha256"]
        or tls["ca_sha256"] != TLS_CA_SHA256
        or type(tls["backend_tls_active"]) is not bool
        or any(tls[field] is not True for field in TLS_REQUIRED_FLAGS)
    ):
        raise ValueError("MOR-26 verified TLS control is not correlated")
    counts = tls["fixture_counts"]
    if (
        not isinstance(counts, dict) or set(counts) != set(TLS_COUNT_FIELDS)
        or any(type(value) is not int or value < 0 for value in counts.values())
    ):
        raise ValueError("MOR-26 TLS fixture counts are malformed")
    if doc["phase"] == "seed-a" and any(counts.values()):
        raise ValueError("MOR-26 TLS pre-seed fixture was not empty")
    if doc["phase"] != "seed-a" and counts["authorizations"] != 1:
        raise ValueError("MOR-26 TLS control did not read its seeded fixture")


class ObservedRaceLedger(PostgresAttemptLedger):
    """Fixture-only pause inside the real reservation's authorization row lock.

    Both runners use the same runtime role, so PostgreSQL exposes their own
    sessions without pg_read_all_stats or any additional database privilege.
    The production reserve/check/insert/commit implementation is unchanged.
    """

    contender = ""
    lock_overlap: dict[str, Any]

    def _wait_for_session(self, cur: Any, name: str, *, blocked: bool) -> Any:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            cur.execute("SELECT pg_stat_clear_snapshot()")
            cur.execute(
                "SELECT pid, wait_event_type, pg_blocking_pids(pid), clock_timestamp()"
                " FROM pg_stat_activity WHERE application_name=%s"
                " AND usename=current_user AND datname=current_database()",
                (name,),
            )
            rows = cur.fetchall()
            if len(rows) > 1:
                raise RuntimeError("ambiguous MOR-26 reservation session")
            if rows:
                row = rows[0]
                if not blocked or (
                    row[1] == "Lock" and self.lock_overlap["holder_pid"] in row[2]
                ):
                    return row
            time.sleep(0.1)
        raise RuntimeError("MOR-26 reservation lock overlap was not observed")

    def _check_authorization(self, cur: Any, *, lock: bool = False) -> None:
        if not self.contender or not lock:
            return super()._check_authorization(cur, lock=lock)
        identity = hashlib.sha256("\0".join(self._key).encode()).hexdigest()[:32]
        holder_name = f"mor26-{identity}-held"
        waiter_name = f"mor26-{identity}-waiter"
        self.lock_overlap = {
            "schema": "mor26_lock_overlap/1",
            "acquisition_id": self.budget.acquisition_id,
            "contender": self.contender,
        }
        if self.contender == "one":
            super()._check_authorization(cur, lock=True)
            cur.execute("SELECT pg_backend_pid(), clock_timestamp()")
            pid, locked_at = cur.fetchone()
            self.lock_overlap.update(holder_pid=pid, holder_locked_at=locked_at.isoformat())
            cur.execute("SELECT set_config('application_name', %s, true)", (holder_name,))
            waiter, wait_type, blocking, observed_at = self._wait_for_session(
                cur, waiter_name, blocked=True
            )
            self.lock_overlap.update(
                waiter_pid=waiter, wait_event_type=wait_type,
                blocking_pids=blocking, observed_at=observed_at.isoformat(),
            )
        elif self.contender == "two":
            holder, _, _, _ = self._wait_for_session(cur, holder_name, blocked=False)
            cur.execute("SELECT set_config('application_name', %s, true)", (waiter_name,))
            cur.execute("SELECT pg_backend_pid(), clock_timestamp()")
            pid, started_at = cur.fetchone()
            self.lock_overlap.update(
                holder_pid=holder, waiter_pid=pid, request_started_at=started_at.isoformat(),
            )
            # This exact production FOR UPDATE must be in flight when runner one
            # observes pg_blocking_pids, before it releases the row lock.
            super()._check_authorization(cur, lock=True)
            cur.execute("SELECT clock_timestamp()")
            self.lock_overlap["request_finished_at"] = cur.fetchone()[0].isoformat()
        else:
            raise RuntimeError("unknown MOR-26 overlap contender")


def validate_race_overlap(docs: list[dict[str, Any]], acquisition_id: str) -> None:
    """Reject sequential/rendezvous-only evidence even with correct final counts."""
    if len(docs) != 2:
        raise ValueError("MOR-26 requires exactly two overlap documents")
    probes = [doc.get("lock_overlap", {}) for doc in docs]
    if {probe.get("contender") for probe in probes} != {"one", "two"}:
        raise ValueError("MOR-26 reservation lock overlap evidence is missing")
    holder = next(probe for probe in probes if probe["contender"] == "one")
    waiter = next(probe for probe in probes if probe["contender"] == "two")
    for doc in docs:
        contender = doc["lock_overlap"]["contender"]
        # The shared snapshot may already include the other runner's refusal.
        # Only the per-runner refusal binds an outcome to this lock probe.
        outcome = (doc.get("fake_dispatches"), doc.get("refused_now"))
        expected = (1, 0) if contender == "one" else (0, 1)
        if any(type(value) is not int for value in outcome) or outcome != expected:
            raise ValueError("MOR-26 race outcome does not match its lock holder or waiter")
    for probe in probes:
        if probe.get("schema") != "mor26_lock_overlap/1" or probe.get("acquisition_id") != acquisition_id:
            raise ValueError("MOR-26 lock overlap acquisition mismatch")
        for field in ("holder_pid", "waiter_pid"):
            if type(probe.get(field)) is not int or probe[field] <= 0 or probe[field] != holder.get(field):
                raise ValueError("MOR-26 lock overlap backend mismatch")
    if holder["holder_pid"] == holder["waiter_pid"]:
        raise ValueError("MOR-26 lock overlap needs distinct backends")
    if holder.get("wait_event_type") != "Lock" or holder["holder_pid"] not in holder.get("blocking_pids", []):
        raise ValueError("MOR-26 reservation lock contention was not observed")
    try:
        locked, observed, started, finished = (
            datetime.fromisoformat(value) for value in (
                holder["holder_locked_at"], holder["observed_at"],
                waiter["request_started_at"], waiter["request_finished_at"],
            )
        )
        if any(value.tzinfo is None for value in (locked, observed, started, finished)):
            raise ValueError()
        if not (locked <= started < observed < finished):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise ValueError("MOR-26 reservation intervals do not overlap") from None


def budget(acq: str, runner: str, profile: str = "global"):
    if profile == "race":
        n = 1
        ceilings = {"openalex": 1, "crossref": 1}
        acquisition_id = acq + "-race"
    elif profile == "provider":
        n = 7
        ceilings = {"openalex": 1, "crossref": 6}
        acquisition_id = acq + "-provider"
    else:
        n = 7
        ceilings = {"openalex": 7, "crossref": 7}
        acquisition_id = acq
    return parse_budget({
        "schema_version": "physical_attempt_budget/2",
        "acquisition_id": acquisition_id,
        "budget_id": "fixture-only",
        "plan_sha256": "a" * 64,
        "workflow_run_id": runner,
        "run_attempt": 2 if runner != "runner-a" else 1,
        "unit": "physical_http_attempt",
        "maximum_total_physical_attempts": n,
        "provider_ceilings": ceilings,
    })


def seed(approval, auth_dsn: str) -> None:
    if not auth_dsn:
        raise RuntimeError("MOR26 test-only authorizer is not configured")
    psycopg = importlib.import_module("psycopg")
    with psycopg.connect(auth_dsn, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO mor26_private.authorizations"
                " (acquisition_id,budget_id,schema_version,budget_sha256,"
                " maximum_total_physical_attempts,provider_ceilings_json)"
                " VALUES (%s,%s,%s,%s,%s,%s::jsonb)"
                " ON CONFLICT (acquisition_id,budget_id) DO NOTHING",
                (approval.acquisition_id, approval.budget_id,
                 "physical_attempt_ledger/2", approval.sha256(),
                 approval.maximum_total_physical_attempts,
                 json.dumps(dict(approval.provider_ceilings))),
            )


def runtime_privileges(dsn: str, acquisition_id: str) -> dict:
    """Exercise the runtime login on runner B's own fixture, with rollback."""
    driver = importlib.import_module("psycopg")
    key = (acquisition_id, "fixture-only")
    probes = {
        "create_budget": (
            "INSERT INTO mor26_private.authorizations"
            " (acquisition_id,budget_id,schema_version,budget_sha256,"
            " maximum_total_physical_attempts,provider_ceilings_json)"
            " VALUES (%s,%s || '-privilege-check','physical_attempt_ledger/2',"
            " repeat('0',64),0,'{}'::jsonb)"
        ),
        "increase_budget": (
            "UPDATE mor26_private.authorizations SET maximum_total_physical_attempts"
            " = maximum_total_physical_attempts + 1 WHERE acquisition_id=%s AND budget_id=%s"
        ),
        "delete_attempt": (
            "DELETE FROM mor26_private.attempts WHERE acquisition_id=%s AND budget_id=%s AND seq=1"
        ),
    }
    denials = {}
    try:
        with driver.connect(dsn, connect_timeout=5) as conn, conn.transaction(force_rollback=True):
            conn.execute("SET LOCAL statement_timeout = '10s'")
            version, matches_login, active_tables = conn.execute(
                "SELECT current_setting('server_version_num')::integer,"
                " session_user = 'mor26_runtime_login' AND current_user = session_user,"
                " (SELECT count(*) FROM unnest(ARRAY['mor26_private.authorizations',"
                " 'mor26_private.attempts','mor26_private.refusals','mor26_private.rendezvous']) t(rel)"
                " WHERE row_security_active(t.rel::regclass))"
            ).fetchone()
            if active_tables != 4:
                raise RuntimeError("expected effective runtime RLS on four ledger tables")
            for operation, sql in probes.items():
                try:
                    with conn.transaction(force_rollback=True):
                        conn.execute(sql, key)
                except driver.errors.InsufficientPrivilege:
                    denials[operation] = "42501"
                else:
                    raise RuntimeError(f"missing runtime privilege denial: {operation}")
    except driver.Error as exc:
        raise RuntimeError(f"runtime privilege check failed (SQLSTATE {exc.sqlstate})") from None
    return {
        "server_version_num": version,
        "matches_mor26_runtime_login": matches_login,
        "rls_active_tables": active_tables,
        "denied_sqlstates": denials,
    }


def _outage_result(acq: str, head: str) -> dict:
    approval = budget(acq, "outage-runner")
    dispatches = {"control": 0, "outage": 0}
    mode = "control"
    denied = False

    def fake_transport(*args: Any, **kwargs: Any) -> io.BytesIO:
        dispatches[mode] += 1
        return io.BytesIO(b"{}")

    with tempfile.TemporaryDirectory(prefix="mor26-outage-control-") as directory:
        governor = physical.AttemptGovernor(approval, Path(directory) / "control.sqlite")
        governor.ledger.initialize()
        # Substitute only governor selection and transport. The production
        # reserve -> dispatch -> response/completion order remains under test.
        with patch.object(physical, "require_governor", return_value=governor), patch.object(
            physical, "_dispatch_request", side_effect=fake_transport,
        ):
            with physical.governed_urlopen(
                "https://example.invalid/mor26-fixture", timeout=1,
                provider="openalex", purpose="acquisition",
            ) as response:
                response.read()
            control = governor.ledger.snapshot()
            control_completions = sum(row[3] == "completed" for row in control["attempts"])
            assert dispatches["control"] == control_completions == 1, "fake transport control failed"
            mode = "outage"
            governor.ledger = PostgresAttemptLedger(
                "postgresql://invalid:invalid@127.0.0.1:9/invalid?sslmode=disable", approval,
            )
            try:
                with physical.governed_urlopen(
                    "https://example.invalid/mor26-fixture", timeout=1,
                    provider="openalex", purpose="acquisition",
                ) as response:
                    response.read()
            except LedgerUnavailableError:
                denied = True
    assert denied, "unavailable shared store did not fail closed"
    assert dispatches["outage"] == 0, "transport executed after shared-store outage"
    return {
        "schema": "mor26_two_runner_acceptance/2",
        "phase": "outage",
        "commit_sha": head,
        "github_job": os.environ.get("GITHUB_JOB", "offline"),
        "github_run_id": os.environ.get("GITHUB_RUN_ID", "offline"),
        "budget_sha256": approval.sha256(),
        "acquisition_id": approval.acquisition_id,
        "before": 0,
        "reserved_now": 0,
        "fake_dispatches": 0,
        "reserved_total": 0,
        "refused_total": 0,
        "attempt_n_plus_1_denied": None,
        "provider_ceiling_denied": None,
        "unavailable_store_denied": True,
        "production_request_path": "governed_urlopen",
        "transport_control_dispatches": dispatches["control"],
        "transport_control_completions": control_completions,
    }


def run(phase: str, acq: str, head: str) -> dict:
    if phase == "outage":
        return _outage_result(acq, head)

    profile = "race" if phase == "race" else "provider" if phase == "provider" else "global"
    runner = "runner-b" if phase == "b" else "runner-a"
    approval = budget(acq, runner, profile)
    runtime_dsn, tls_configuration = configured_runtime_dsn(
        os.environ.get("MOR26_ACCEPTANCE_RUNTIME_DSN", ""),
        os.environ.get("MOR26_ACCEPTANCE_SSLROOTCERT", ""),
    )
    tls_evidence = {
        "schema": "mor26_runtime_tls/1", "acquisition_id": approval.acquisition_id,
        "budget_sha256": approval.sha256(), **tls_configuration,
        **runtime_tls_control(runtime_dsn, approval),
    }
    try:
        validate_runtime_tls({
            "phase": phase, "acquisition_id": approval.acquisition_id,
            "budget_sha256": approval.sha256(), "runtime_tls": tls_evidence,
        })
    except ValueError:
        raise FixtureControlError("tls_evidence_invalid") from None
    print("[MOR26] pinned-CA verify-full read-only control PASS")
    if phase == "seed-a":
        authorizer = os.environ.get("MOR26_ACCEPTANCE_AUTH_DSN", "")
        seed(approval, authorizer)
        seed(budget(acq, "runner-a", "race"), authorizer)
        seed(budget(acq, "runner-a", "provider"), authorizer)

    ledger = (
        ObservedRaceLedger(runtime_dsn, approval)
        if phase == "race" else PostgresAttemptLedger(runtime_dsn, approval)
    )
    ledger.initialize()
    before = len(ledger.snapshot()["attempts"])
    grants = 0
    refused = False
    provider_denied = False
    refusal_provider = None
    refusal_reason = None
    overlap = {}

    if phase == "seed-a":
        assert before == 0, "Runner A requires a fresh workflow run ID with an unused acquisition"
        for _ in range(3):
            ledger.reserve("openalex", "acquisition")
            grants += 1
    elif phase == "b":
        assert before == 3, "runner B must inherit N-K=4"
        for _ in range(4):
            reservation = ledger.reserve("openalex", "acquisition")
            grants += 1
            ledger.complete(reservation, "success", 200)  # Fake transport outcome.
        try:
            ledger.reserve("crossref", "acquisition")
        except AttemptBudgetExhausted as exc:
            refused = True
            refusal_provider, refusal_reason = "crossref", exc.reason
            assert exc.reason == "global_ceiling_exhausted", "provider ceiling masked the global limit"
        assert refused, "attempt N+1 was not refused"
    elif phase == "race":
        contender = os.environ.get("MOR26_RACE_CONTENDER", "").strip()
        if contender not in {"one", "two"}:
            raise RuntimeError("MOR26_RACE_CONTENDER must identify one or two")
        psycopg = importlib.import_module("psycopg")
        deadline = time.monotonic() + 20.0
        with psycopg.connect(runtime_dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO mor26_private.rendezvous"
                    " (acquisition_id,budget_id,contender)"
                    " VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                    (*ledger._key, contender),
                )
        rendezvous_count = 0
        while time.monotonic() < deadline:
            with psycopg.connect(runtime_dsn, connect_timeout=5) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT COUNT(*) FROM mor26_private.rendezvous"
                        " WHERE acquisition_id=%s AND budget_id=%s",
                        ledger._key,
                    )
                    rendezvous_count = int(cur.fetchone()[0])
            if rendezvous_count == 2:
                break
            time.sleep(0.2)
        assert rendezvous_count == 2, "race contenders did not rendezvous"
        assert before == 0, "reservation occurred before both contenders arrived"
        assert isinstance(ledger, ObservedRaceLedger)
        ledger.contender = contender
        try:
            ledger.reserve("openalex" if contender == "one" else "crossref", "acquisition")
            grants += 1
        except AttemptBudgetExhausted as exc:
            refused = True
            refusal_provider, refusal_reason = "crossref", exc.reason
            assert exc.reason == "global_ceiling_exhausted", "race did not enforce the global limit"
        finally:
            ledger.contender = ""
        overlap = ledger.lock_overlap
    elif phase == "provider":
        assert before == 0
        ledger.reserve("openalex", "acquisition")
        grants += 1
        try:
            ledger.reserve("openalex", "acquisition")
        except AttemptBudgetExhausted as exc:
            provider_denied = True
            refusal_provider, refusal_reason = "openalex", exc.reason
            assert exc.reason == "provider_ceiling_exhausted", "provider control used the global limit"
        assert provider_denied, "provider ceiling was not enforced"
    else:
        raise ValueError("invalid fixture phase")

    snap = ledger.snapshot()
    total = len(snap["attempts"])
    evidence = {}
    if phase == "b":
        assert total == 7 and grants == 4
        completed = sum(row[3] == "completed" for row in snap["attempts"])
        assert completed == grants
        evidence = {
            "fake_completions": completed,
            "runtime_privileges": runtime_privileges(runtime_dsn, acq),
        }
    if refused or provider_denied:
        assert len(snap["refusals"]) == 1, "expected one recorded refusal"
        row = snap["refusals"][0]
        assert row[0] == refusal_provider and row[2] == refusal_reason, "uncorrelated recorded refusal"
        evidence["refusal"] = {
            "provider": row[0], "reason": row[2], "global_count": row[4], "provider_count": row[5],
            "provider_ceiling": approval.provider_ceilings[row[0]],
        }
    if phase == "race":
        assert total == 1
    if phase == "provider":
        assert total == 1 and grants == 1

    return {
        "schema": "mor26_two_runner_acceptance/2",
        "phase": phase,
        "commit_sha": head,
        "github_job": os.environ.get("GITHUB_JOB", "offline"),
        "github_run_id": os.environ.get("GITHUB_RUN_ID", "offline"),
        "budget_sha256": approval.sha256(),
        "acquisition_id": approval.acquisition_id,
        "before": before,
        "reserved_now": grants,
        "fake_dispatches": grants,
        "reserved_total": total,
        "refused_total": len(snap["refusals"]),
        "refused_now": int(refused or provider_denied),
        "attempt_n_plus_1_denied": refused if phase == "b" else None,
        "provider_ceiling_denied": provider_denied if phase == "provider" else None,
        "unavailable_store_denied": None,
        "rendezvous_count": rendezvous_count if phase == "race" else None,
        "runtime_tls": tls_evidence,
        **({"lock_overlap": overlap} if phase == "race" else {}),
        **evidence,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--phase",
        choices=("seed-a", "b", "race", "provider", "outage"),
        required=True,
    )
    parser.add_argument("--acquisition-id", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        payload = run(args.phase, args.acquisition_id, args.head)
    except FixtureControlError as exc:
        raise RuntimeError(
            f"MOR-26 fixture failed: phase={args.phase} error=FixtureControlError"
            f" reason={_control_reason(exc.reason)}"
        ) from None
    except Exception as exc:
        raise RuntimeError(
            f"MOR-26 fixture failed: phase={args.phase} error={type(exc).__name__}"
            f" reason={_connection_error_reason(exc)}"
        ) from None
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print("[MOR26] fake-dispatch-only ledger evidence saved")


if __name__ == "__main__":
    main()
