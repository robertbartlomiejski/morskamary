"""MOR-26 must prove in-flight PostgreSQL contention, not just rendezvous."""
import copy
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from scripts import mor26_runner_fixture as fixture


def _overlap_documents():
    common = {
        "schema": "mor26_lock_overlap/1",
        "acquisition_id": "mor26-123-race",
        "holder_pid": 101,
        "waiter_pid": 102,
    }
    return [
        {"fake_dispatches": 1, "refused_total": 0, "refused_now": 0, "lock_overlap": {
            **common, "contender": "one", "wait_event_type": "Lock",
            "blocking_pids": [101],
            "holder_locked_at": "2026-12-03T20:00:00+00:00",
            "observed_at": "2026-12-03T20:00:02+00:00",
        }},
        {"fake_dispatches": 0, "refused_total": 1, "refused_now": 1, "lock_overlap": {
            **common, "contender": "two",
            "request_started_at": "2026-12-03T20:00:01+00:00",
            "request_finished_at": "2026-12-03T20:00:03+00:00",
        }},
    ]


@pytest.mark.parametrize("shared_refusals_at_holder_snapshot", [0, 1])
def test_correlated_postgres_contention_evidence_is_accepted(shared_refusals_at_holder_snapshot):
    docs = _overlap_documents()
    docs[0]["refused_total"] = shared_refusals_at_holder_snapshot
    fixture.validate_race_overlap(docs, "mor26-123-race")


@pytest.mark.parametrize("side,field,value", [
    (0, "blocking_pids", []),
    (0, "blocking_pids", [999]),
    (0, "wait_event_type", "Client"),
    (1, "holder_pid", 999),
    (1, "waiter_pid", 999),
    (1, "holder_pid", True),
    (1, "acquisition_id", "another-acquisition"),
    (1, "request_started_at", "2026-12-03T20:00:04+00:00"),
    (1, "request_finished_at", "2026-12-03T20:00:01+00:00"),
    (0, "observed_at", "2026-12-03T20:00:02"),
])
def test_unproven_or_sequential_contention_is_rejected(side, field, value):
    docs = _overlap_documents()
    docs[side]["lock_overlap"][field] = value
    with pytest.raises(ValueError):
        fixture.validate_race_overlap(docs, "mor26-123-race")


def test_one_database_backend_cannot_prove_cross_runner_overlap():
    docs = _overlap_documents()
    for doc in docs:
        doc["lock_overlap"]["waiter_pid"] = 101
    with pytest.raises(ValueError, match="distinct backends"):
        fixture.validate_race_overlap(docs, "mor26-123-race")


@pytest.mark.parametrize("wait_type,blocking", [("Client", []), ("Lock", [999])])
def test_observer_times_out_without_its_own_reservation_blocker(monkeypatch, wait_type, blocking):
    ledger = fixture.ObservedRaceLedger("unused", fixture.budget("mor26-123", "one", "race"))
    ledger.lock_overlap = {"holder_pid": 101}
    cursor = MagicMock()
    cursor.fetchall.return_value = [(102, wait_type, blocking, datetime.now(timezone.utc))]
    ticks = iter([0.0, 0.1, 21.0])
    monkeypatch.setattr(fixture.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(fixture.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="overlap was not observed"):
        ledger._wait_for_session(cursor, "fixture-waiter", blocked=True)


def test_observer_returns_only_a_session_blocked_by_the_holder(monkeypatch):
    ledger = fixture.ObservedRaceLedger("unused", fixture.budget("mor26-123", "one", "race"))
    ledger.lock_overlap = {"holder_pid": 101}
    row = (102, "Lock", [101], datetime.now(timezone.utc))
    cursor = MagicMock()
    cursor.fetchall.return_value = [row]
    monkeypatch.setattr(fixture.time, "monotonic", lambda: 0.0)
    assert ledger._wait_for_session(cursor, "fixture-waiter", blocked=True) == row


def _write_workflow_evidence(tmp_path, *, overlap, tls_control=True, controller=None):
    evidence = tmp_path / "mor26-evidence"
    route = tmp_path / "mor26-route"
    evidence.mkdir()
    route.mkdir()
    head = "a" * 40
    controller = controller or head
    common = {
        "schema": "mor26_two_runner_acceptance/2", "commit_sha": head,
        "github_run_id": "123", "budget_sha256": "b" * 64,
        "acquisition_id": "mor26-123",
    }
    docs = {
        "runner-a.json": {
            "phase": "seed-a", "github_job": "runner-a", "before": 0,
            "reserved_total": 3, "fake_dispatches": 3, "refused_total": 0,
        },
        "runner-b.json": {
            "phase": "b", "github_job": "runner-b", "before": 3,
            "reserved_total": 7, "fake_dispatches": 4, "refused_total": 1,
            "attempt_n_plus_1_denied": True, "fake_completions": 4,
            "refusal": {
                "provider": "crossref", "reason": "global_ceiling_exhausted",
                "global_count": 7, "provider_count": 0, "provider_ceiling": 7,
            },
            "runtime_privileges": {
                "rls_active_tables": 4,
                "denied_sqlstates": dict.fromkeys(
                    ("create_budget", "increase_budget", "delete_attempt"), "42501"
                ),
            },
        },
        "provider.json": {
            "phase": "provider", "github_job": "provider-ceiling",
            "acquisition_id": "mor26-123-provider", "reserved_total": 1,
            "fake_dispatches": 1, "refused_total": 1, "provider_ceiling_denied": True,
            "refusal": {
                "provider": "openalex", "reason": "provider_ceiling_exhausted",
                "global_count": 1, "provider_count": 1, "provider_ceiling": 1,
            },
        },
        "outage.json": {
            "phase": "outage", "github_job": "outage-fail-closed",
            "commit_sha": controller,
            "reserved_total": 0, "fake_dispatches": 0, "unavailable_store_denied": True,
            "production_request_path": "governed_urlopen", "transport_control_dispatches": 1,
            "transport_control_completions": 1,
        },
    }
    for index, name in enumerate(("one", "two")):
        docs[f"race-{name}.json"] = {
            "phase": "race", "github_job": "race", "acquisition_id": "mor26-123-race",
            "rendezvous_count": 2, "before": 0, "reserved_total": 1,
            "fake_dispatches": 1 - index, "refused_total": index,
            **(copy.deepcopy(_overlap_documents()[index]) if overlap else {}),
        }
        if index == 1:
            docs[f"race-{name}.json"]["refusal"] = {
                "provider": "crossref", "reason": "global_ceiling_exhausted",
                "global_count": 1, "provider_count": 0, "provider_ceiling": 1,
            }
    for name, doc in docs.items():
        payload = {**common, **doc}
        if tls_control and payload["phase"] != "outage":
            payload["runtime_tls"] = {
                "schema": "mor26_runtime_tls/1", "ca_sha256": fixture.TLS_CA_SHA256,
                "acquisition_id": payload["acquisition_id"], "budget_sha256": payload["budget_sha256"],
                "verify_full": True, "non_tls_parameters_preserved": True,
                "client_tls_active": True, "backend_tls_active": True,
                "expected_runtime_role": True, "transaction_read_only": True,
                "statement_timeout_ok": True, "lock_timeout_ok": True, "readonly_control_passed": True,
                "fixture_counts": {
                    "authorizations": 0 if payload["phase"] == "seed-a" else 1,
                    "attempts": 3 if payload["phase"] == "b" else 0,
                    "refusals": 0, "rendezvous": 0,
                },
            }
        (evidence / name).write_text(json.dumps(payload), encoding="utf-8")
    (route / "mor26-route-audit.json").write_text(json.dumps({
        "schema": "mor26_route_audit/2", "commit_sha": controller, "github_run_id": "123", "errors": [],
    }), encoding="utf-8")
    return head


@pytest.mark.parametrize("overlap,tls_control", [(False, True), (True, False), (True, True)])
def test_actual_workflow_verifier_requires_contention_beyond_correct_counts(tmp_path, overlap, tls_control):
    repo_root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((
        repo_root / ".github/workflows/mor26-runner-acceptance.yml"
    ).read_text(encoding="utf-8"))
    verify = next(step["run"] for step in workflow["jobs"]["verify"]["steps"]
                  if step.get("name") == "Validate evidence from the exact PR HEAD and run")
    head = _write_workflow_evidence(tmp_path, overlap=overlap, tls_control=tls_control)
    script = tmp_path / "runner-temp-script.py"
    script.write_text(verify, encoding="utf-8")
    # GitHub's shell:python executes a temporary script outside the checkout.
    # No editable install/site-packages may hide a missing workflow PYTHONPATH.
    pythonpath = workflow["jobs"]["verify"]["env"].get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-S", str(script)], cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "MOR26_HEAD": head, "GITHUB_RUN_ID": "123",
             "MOR26_CONTROLLER_SHA": head,
             "PYTHONPATH": pythonpath.replace("${{ github.workspace }}", str(repo_root))},
    )
    if overlap and tls_control:
        assert result.returncode == 0, result.stderr
        assert "MOR-26 ACCEPTANCE: PASS" in result.stdout
    elif not tls_control:
        assert result.returncode != 0
        assert "TLS evidence is missing or malformed" in result.stderr
    else:
        # All old invariants pass for these documents. A sequential execution
        # must nevertheless fail the actual workflow's acceptance gate.
        assert result.returncode != 0
        assert "overlap evidence is missing" in result.stderr


@pytest.mark.parametrize("outage_sha", ["b" * 40, "a" * 40])
def test_actual_workflow_verifier_binds_controller_evidence_to_controller_sha(tmp_path, outage_sha):
    repo_root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((repo_root / ".github/workflows/mor26-runner-acceptance.yml").read_text())
    verify = next(step["run"] for step in workflow["jobs"]["verify"]["steps"]
                  if step.get("name") == "Validate evidence from the exact PR HEAD and run")
    head = _write_workflow_evidence(tmp_path, overlap=True, controller="b" * 40)
    outage = tmp_path / "mor26-evidence" / "outage.json"
    payload = json.loads(outage.read_text(encoding="utf-8"))
    payload["commit_sha"] = outage_sha
    outage.write_text(json.dumps(payload), encoding="utf-8")
    script = tmp_path / "verifier.py"
    script.write_text(verify, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-S", str(script)], cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "MOR26_HEAD": head, "MOR26_CONTROLLER_SHA": "b" * 40,
             "GITHUB_RUN_ID": "123", "PYTHONPATH": str(repo_root)},
    )
    assert (result.returncode == 0) is (outage_sha == "b" * 40)
