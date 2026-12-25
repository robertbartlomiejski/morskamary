"""Fixture-only regressions for the six audit-review findings on PR #297."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from src.scientific_sources import attempt_budget as ab
from src.scientific_sources.attempt_audit_validator import verify_audit_file


def _governor(
    root: Path,
    *,
    maximum: int = 3,
    ceilings: dict[str, int] | None = None,
) -> ab.AttemptGovernor:
    budget = ab.parse_budget({
        "schema_version": "physical_attempt_budget/2",
        "acquisition_id": "review-fixture-acquisition",
        "budget_id": "review-fixture-budget",
        "plan_sha256": "a" * 64,
        "workflow_run_id": "review-fixture-run",
        "run_attempt": 1,
        "maximum_total_physical_attempts": maximum,
        "provider_ceilings": {"openalex": 3} if ceilings is None else ceilings,
    })
    governor = ab.AttemptGovernor(budget, root / "ledger.sqlite")
    governor.ledger.initialize()
    return governor


def _verify(root: Path, payload: dict) -> list[str]:
    path = root / "audit.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return verify_audit_file(path)


def _one_attempt(root: Path, *, completed: bool = False) -> dict:
    governor = _governor(root)
    reservation = governor.ledger.reserve("openalex", "acquisition")
    if completed:
        governor.ledger.complete(reservation, "success", 200)
    payload = ab.build_audit(governor, repo_root=root)
    assert _verify(root, payload) == []
    return payload


@pytest.mark.parametrize("boundary", [
    {"claims": "empirical support for hypotheses"},
    "This audit establishes empirical support.",
    None,
], ids=["empirical-object", "altered-statement", "null"])
def test_audit_rejects_changed_operational_evidence_boundary(tmp_path, boundary):
    payload = _one_attempt(tmp_path)
    payload["evidence_boundary"] = boundary
    assert _verify(tmp_path, payload)


@pytest.mark.parametrize(
    "provider", ["crossref", "custom_provider"], ids=["known", "unlisted-label"],
)
def test_audit_accepts_actual_global_only_provider_history(tmp_path, provider):
    governor = _governor(tmp_path, maximum=2, ceilings={"openalex": 1})
    for _ in range(2):
        governor.ledger.reserve(provider, "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted) as caught:
        governor.ledger.reserve(provider, "acquisition")
    assert caught.value.reason == ab.REFUSAL_GLOBAL
    payload = ab.build_audit(governor, repo_root=tmp_path)
    assert payload["counters"]["by_provider"][provider]["ceiling"] is None
    assert _verify(tmp_path, payload) == []


def test_audit_accepts_requested_global_only_provider_without_attempts(tmp_path):
    governor = _governor(tmp_path, ceilings={"openalex": 1})
    payload = ab.build_audit(
        governor, repo_root=tmp_path, requested_providers=("crossref",),
    )
    assert payload["counters"]["by_provider"]["crossref"] == {
        "ceiling": None, "reserved": 0, "refused": 0, "outcomes": {},
    }
    assert _verify(tmp_path, payload) == []


@pytest.mark.parametrize("ceiling", [0, 1], ids=["zero", "one"])
def test_global_only_provider_summary_cannot_invent_a_ceiling(tmp_path, ceiling):
    governor = _governor(tmp_path, ceilings={})
    governor.ledger.reserve("crossref", "acquisition")
    payload = ab.build_audit(governor, repo_root=tmp_path)
    payload["counters"]["by_provider"]["crossref"]["ceiling"] = ceiling
    assert _verify(tmp_path, payload)


def test_global_only_provider_cannot_claim_provider_ceiling_refusal(tmp_path):
    governor = _governor(tmp_path, maximum=1, ceilings={})
    governor.ledger.reserve("crossref", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted):
        governor.ledger.reserve("crossref", "acquisition")
    payload = ab.build_audit(governor, repo_root=tmp_path)
    payload["refusals"][0]["stop_reason"] = ab.REFUSAL_PROVIDER
    payload["stop_reasons"] = {ab.REFUSAL_PROVIDER: 1}
    assert _verify(tmp_path, payload)


@pytest.mark.parametrize(
    "provider", ["openalex", "crossref"], ids=["budgeted", "observed-global-only"],
)
def test_audit_requires_all_budgeted_and_observed_provider_summaries(
    tmp_path, provider,
):
    governor = _governor(tmp_path, ceilings={"openalex": 1})
    governor.ledger.reserve("crossref", "acquisition")
    payload = ab.build_audit(governor, repo_root=tmp_path)
    del payload["counters"]["by_provider"][provider]
    assert _verify(tmp_path, payload)


@pytest.mark.parametrize("provider", [
    "cross/ref", "Crossref", "crossref\n",
], ids=["slash", "uppercase", "trailing-newline"])
def test_audit_rejects_invalid_requested_provider_labels(tmp_path, provider):
    governor = _governor(tmp_path, ceilings={})
    payload = ab.build_audit(
        governor, repo_root=tmp_path, requested_providers=(provider,),
    )
    assert _verify(tmp_path, payload)


@pytest.mark.parametrize("case", [
    "completed-without-time", "reserved-with-time", "reserved-with-http-status",
])
def test_audit_requires_completion_metadata_to_match_status(tmp_path, case):
    payload = _one_attempt(
        tmp_path, completed=case == "completed-without-time",
    )
    row = payload["reservations"][0]
    if case == "completed-without-time":
        row["completed_at_utc"] = None
    elif case == "reserved-with-time":
        row["completed_at_utc"] = row["reserved_at_utc"]
    else:
        row["http_status"] = 200
    assert _verify(tmp_path, payload)


def test_completed_timeout_without_http_status_remains_valid(tmp_path):
    governor = _governor(tmp_path)
    reservation = governor.ledger.reserve("openalex", "acquisition")
    governor.ledger.complete(reservation, "timeout", None)
    payload = ab.build_audit(governor, repo_root=tmp_path)
    assert payload["reservations"][0]["completed_at_utc"]
    assert payload["reservations"][0]["http_status"] is None
    assert _verify(tmp_path, payload) == []


@pytest.mark.parametrize("completed", [False, True], ids=["reserved", "completed"])
@pytest.mark.parametrize(
    "outcome", [["opaque-fixture-value"], {"unexpected": "opaque-fixture-value"}],
    ids=["array", "object"],
)
def test_invalid_outcome_returns_sanitized_errors_without_raising(
    tmp_path, completed, outcome,
):
    payload = _one_attempt(tmp_path, completed=completed)
    payload["reservations"][0]["outcome"] = outcome
    errors = _verify(tmp_path, payload)
    assert errors
    assert "opaque-fixture-value" not in "\n".join(errors)


def _refusal_history(root: Path) -> dict:
    governor = _governor(
        root, maximum=3, ceilings={"openalex": 1, "crossref": 2},
    )
    governor.ledger.reserve("crossref", "acquisition")
    governor.ledger.reserve("openalex", "acquisition")
    for _ in range(2):
        with pytest.raises(ab.AttemptBudgetExhausted) as caught:
            governor.ledger.reserve("openalex", "acquisition")
        assert caught.value.reason == ab.REFUSAL_PROVIDER
    governor.ledger.reserve("crossref", "acquisition")
    for _ in range(2):
        with pytest.raises(ab.AttemptBudgetExhausted) as caught:
            governor.ledger.reserve("crossref", "acquisition")
        assert caught.value.reason == ab.REFUSAL_GLOBAL
    payload = ab.build_audit(governor, repo_root=root)
    assert [r["global_count"] for r in payload["refusals"]] == [2, 2, 3, 3]
    return payload


@pytest.mark.parametrize("reverse", [False, True], ids=["equal-and-increasing", "backward"])
def test_audit_refusal_counts_follow_ledger_insertion_order(tmp_path, reverse):
    payload = _refusal_history(tmp_path)
    if reverse:
        payload = copy.deepcopy(payload)
        payload["refusals"].reverse()
        assert _verify(tmp_path, payload)
    else:
        assert _verify(tmp_path, payload) == []


@pytest.mark.parametrize("ceiling", [0, 1], ids=["zero-budget", "spent-budget"])
def test_audit_requires_global_reason_when_both_ceilings_are_exhausted(
    tmp_path, ceiling,
):
    governor = _governor(
        tmp_path, maximum=ceiling, ceilings={"openalex": ceiling},
    )
    for _ in range(ceiling):
        governor.ledger.reserve("openalex", "acquisition")
    with pytest.raises(ab.AttemptBudgetExhausted) as caught:
        governor.ledger.reserve("openalex", "acquisition")
    assert caught.value.reason == ab.REFUSAL_GLOBAL
    payload = ab.build_audit(governor, repo_root=tmp_path)
    assert _verify(tmp_path, payload) == []
    payload["refusals"][0]["stop_reason"] = ab.REFUSAL_PROVIDER
    payload["stop_reasons"] = {ab.REFUSAL_PROVIDER: 1}
    assert _verify(tmp_path, payload)
