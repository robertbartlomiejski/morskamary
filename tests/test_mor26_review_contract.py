"""Discriminating controls for the MOR-26 review findings on 6e39e31."""
import copy
import fnmatch
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts import mor26_runner_fixture as fixture
from src.scientific_sources import attempt_budget as physical
from tests.test_mor26_runner_overlap import _overlap_documents
from tests.test_mor26_tls_control import _configuration, _observation


ROOT = Path(__file__).resolve().parents[1]


def test_route_audit_triggers_for_the_complete_inventory_scope():
    candidate = ROOT / ".github/workflows/mor26-route-audit.yml"
    if not candidate.exists():
        candidate = ROOT / ".github/workflows/mor26-runner-acceptance.yml"
    workflow = yaml.safe_load(candidate.read_text())
    patterns = workflow.get("on", workflow.get(True))["pull_request"]["paths"]
    for path in (
        "scripts/changelog_guard.py", "scripts/nested/new_route.py",
        "src/new_route.py", "src/deep/new_route.py", "new_root_route.py",
        "config/mor26_route_dispositions.json",
    ):
        assert any(fnmatch.fnmatchcase(path, pattern.replace("**/", "*/"))
                   or fnmatch.fnmatchcase(path, pattern.replace("**/", ""))
                   for pattern in patterns), path
    job = workflow["jobs"]["route-audit"]
    assert "environment" not in job
    assert "secrets." not in str(job)
    assert job["env"]["MOR26_HEAD"] == "${{ github.event.pull_request.head.sha }}"


def test_every_secret_job_checks_dispatch_actor_and_rerun_actor():
    from tests.test_mor26_workflow_protection import load_workflows, protected_jobs

    # Discover every workflow/job, including future names and mapped environments.
    found = list(protected_jobs(load_workflows()))
    assert found
    for path, name, job in found:
        guard = " ".join(job.get("if", "").split())
        assert "github.actor == 'robertbartlomiejski'" in guard, (path, name)
        assert "github.triggering_actor == 'robertbartlomiejski'" in guard, (path, name)
        assert "github.ref == 'refs/heads/main'" in guard, (path, name)
        assert "github.event_name == 'workflow_dispatch'" in guard, (path, name)
        assert "github.run_attempt == '1'" in guard, (path, name)


@pytest.mark.parametrize("mutation", ["swapped", "missing", "bool"])
def test_race_outcomes_are_bound_to_the_observed_lock_holder(mutation):
    docs = copy.deepcopy(_overlap_documents())
    docs[0].update(fake_dispatches=1, refused_total=0, refused_now=0)
    docs[1].update(fake_dispatches=0, refused_total=1, refused_now=1)
    if mutation == "swapped":
        docs[0].update(fake_dispatches=0, refused_total=1)
        docs[1].update(fake_dispatches=1, refused_total=0)
    elif mutation == "missing":
        del docs[0]["fake_dispatches"]
    else:
        docs[0]["fake_dispatches"] = True
    with pytest.raises(ValueError, match="outcome|holder|waiter"):
        fixture.validate_race_overlap(docs, "mor26-123-race")


@pytest.mark.parametrize("profile", ["global", "race"])
def test_global_fixture_has_unused_quota_for_a_second_provider(profile):
    approval = fixture.budget("review", "runner-a", profile)
    assert approval.provider_ceilings.get("crossref", 0) > 0


def _unavailable_ledger(*args, **kwargs):
    def refuse(*args, **kwargs):
        raise physical.LedgerUnavailableError("fixture unavailable")
    return SimpleNamespace(reserve=refuse)


def test_outage_exercises_production_opener_and_positive_transport_control(monkeypatch):
    monkeypatch.setattr(fixture, "PostgresAttemptLedger", _unavailable_ledger)
    original = physical.governed_urlopen
    calls = []

    def observed(*args, **kwargs):
        calls.append(kwargs["provider"])
        return original(*args, **kwargs)

    monkeypatch.setattr(physical, "governed_urlopen", observed)
    result = fixture._outage_result("review-outage", "a" * 40)
    assert len(calls) == 2
    assert result["transport_control_dispatches"] == 1
    assert result["transport_control_completions"] == 1
    assert result["fake_dispatches"] == 0
    assert result["production_request_path"] == "governed_urlopen"


def test_outage_detects_dispatch_before_the_failed_reservation(monkeypatch):
    monkeypatch.setattr(fixture, "PostgresAttemptLedger", _unavailable_ledger)

    def broken(request, *, timeout, provider, purpose):
        response = physical._dispatch_request(request, timeout=timeout)
        governor = physical.require_governor()
        reservation = governor.ledger.reserve(provider, purpose)
        governor.ledger.complete(reservation, "success", 200)
        return response

    monkeypatch.setattr(physical, "governed_urlopen", broken)
    with pytest.raises(AssertionError, match="transport executed"):
        fixture._outage_result("review-outage", "a" * 40)


@pytest.mark.parametrize("broken_global_ceiling", [False, True])
def test_runner_b_distinguishes_global_from_provider_ceiling(monkeypatch, tmp_path, broken_global_ceiling):
    approval = fixture.budget("review-global", "runner-a").to_dict()
    approval["provider_ceilings"] = {"openalex": 7, "crossref": 7}
    if broken_global_ceiling:
        # Simulate a store which erroneously permits an eighth global attempt,
        # while its OpenAlex limit still correctly denies an eighth OpenAlex.
        approval["maximum_total_physical_attempts"] = 8
    ledger = physical.AttemptLedger(tmp_path / "global.sqlite", physical.parse_budget(approval))
    ledger.initialize()
    for _ in range(3):
        ledger.reserve("openalex", "acquisition")
    monkeypatch.setattr(fixture, "PostgresAttemptLedger", lambda *args: ledger)
    monkeypatch.setattr(fixture, "configured_runtime_dsn", lambda *args: ("fixture", _configuration()))
    monkeypatch.setattr(fixture, "runtime_tls_control", lambda *args: _observation((1, 3, 0, 0)))
    monkeypatch.setattr(fixture, "runtime_privileges", lambda *args: {})
    if broken_global_ceiling:
        with pytest.raises(AssertionError, match="N\\+1 was not refused"):
            fixture.run("b", "review-global", "a" * 40)
    else:
        result = fixture.run("b", "review-global", "a" * 40)
        assert result["refusal"] == {
            "provider": "crossref", "reason": "global_ceiling_exhausted",
            "global_count": 7, "provider_count": 0, "provider_ceiling": 7,
        }
