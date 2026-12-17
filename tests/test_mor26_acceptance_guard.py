"""Credential-free negative controls for the trusted dispatch/approval boundary."""

import copy
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import mor26_acceptance_guard as guard
from scripts.verify_mor26_environment_policy import GitHubReadError
from tests.test_mor26_environment_policy import configured_policy, compliant_snapshot


PREFIX = "/repos/robertbartlomiejski/morskamary"
CONTROLLER_SHA = "a" * 40
CANDIDATE_SHA = "b" * 40


class MetadataFixture:
    def __init__(self):
        self.responses = {}
        self.lists = {}
        self.calls = []

    def get(self, path):
        self.calls.append(path)
        value = self.responses[path]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)

    def paginate(self, path, key):
        self.calls.append(path)
        value = self.lists[path, key]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)


def scenario(mode="acceptance"):
    policy = configured_policy()
    path_key = "workflow_path" if mode == "acceptance" else "canary_workflow_path"
    workflow_path = policy["controller"][path_key]
    context = {
        "GITHUB_REPOSITORY": policy["repository"],
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": f"{policy['repository']}/{workflow_path}@refs/heads/main",
        "GITHUB_WORKFLOW_SHA": CONTROLLER_SHA,
        "GITHUB_SHA": CONTROLLER_SHA,
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_API_URL": "https://api.github.com",
        "GITHUB_ACTOR": "robertbartlomiejski",
        "GITHUB_TRIGGERING_ACTOR": "robertbartlomiejski",
        "GITHUB_RUN_ID": "91",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    repo = {"full_name": policy["repository"]}
    owner = {"login": "robertbartlomiejski", "id": 222437107}
    client = MetadataFixture()
    snapshot = compliant_snapshot(policy)
    snapshot["main_branch"]["commit"] = {"sha": CONTROLLER_SHA}
    client.responses[PREFIX + "/branches/main"] = snapshot["main_branch"]
    client.responses[PREFIX + "/environments/mor26-acceptance"] = snapshot["environment"]
    policies_path = PREFIX + "/environments/mor26-acceptance/deployment-branch-policies"
    client.lists[policies_path, "branch_policies"] = snapshot["branch_policies"]
    client.responses[PREFIX + "/actions/runs/91"] = {
        "id": 91, "workflow_id": 10, "run_attempt": 1,
        "event": "workflow_dispatch", "head_sha": CONTROLLER_SHA,
        "head_branch": "main", "status": "in_progress",
        "repository": repo, "head_repository": repo,
        "actor": owner, "triggering_actor": owner,
    }
    client.responses[PREFIX + "/actions/workflows/10"] = {"id": 10, "path": workflow_path, "state": "active"}
    client.responses[PREFIX + "/actions/runs/91/approvals"] = [{
        "state": "approved", "user": owner,
        "comment": "An untrusted comment must never enter the evidence.",
        "environments": [{"id": 123, "name": "mor26-acceptance", "created_at": "2020-01-01T00:00:00Z"}],
    }]
    client.responses[PREFIX + "/pulls/3"] = {
        "number": 3, "state": "open", "user": owner,
        "head": {"sha": CANDIDATE_SHA, "repo": repo, "ref": "candidate"},
        "base": {"sha": CONTROLLER_SHA, "repo": repo, "ref": "main"},
    }
    for index, path in enumerate(policy["controller"]["required_workflows"], 20):
        workflow = {"id": index, "path": path, "state": "active"}
        client.responses[PREFIX + "/actions/workflows/" + Path(path).name] = workflow
        run = {
            "id": 1000 + index, "workflow_id": index, "run_number": 1, "run_attempt": 1,
            "event": "pull_request", "head_sha": CANDIDATE_SHA,
            "status": "completed", "conclusion": "success",
            "repository": repo, "head_repository": repo,
            "pull_requests": [{"number": 3, "head": {"sha": CANDIDATE_SHA}}],
        }
        client.responses[f"{PREFIX}/actions/runs/{run['id']}"] = run
        client.lists[f"{PREFIX}/actions/workflows/{index}/runs?event=pull_request&head_sha={CANDIDATE_SHA}&per_page=100",
                     "workflow_runs"] = [run]
        job = {
            "id": 2000 + index, "run_id": run["id"], "run_attempt": 1, "head_sha": CANDIDATE_SHA,
            "status": "completed", "conclusion": "success", "name": "checks",
        }
        names = ["route-audit", "outage-fail-closed"] if path.endswith("mor26-route-audit.yml") else ["checks"]
        client.lists[f"{PREFIX}/actions/runs/{run['id']}/attempts/1/jobs?per_page=100", "jobs"] = [
            {**job, "id": job["id"] + i, "name": name} for i, name in enumerate(names)
        ]
    return policy, client, context


def run_guard(policy, client, context, *, phase="preflight", mode="acceptance", manifest=None):
    return guard.assess(
        policy, client, context, phase=phase, mode=mode,
        pr_number="3" if mode == "acceptance" else None,
        candidate_sha=CANDIDATE_SHA if mode == "acceptance" else None,
        manifest=manifest,
    )


@pytest.mark.parametrize("mode", ["acceptance", "canary"])
def test_current_dispatch_and_native_approval_bind_the_manifest(mode):
    policy, client, context = scenario(mode)
    preflight, manifest = run_guard(policy, client, context, mode=mode)
    assert preflight["status"] == "PASS"
    assert preflight["native_gate"] == "NOT_OBSERVED"
    assert preflight["automated_policy_check"] == "PASS"
    assert preflight["administrative_protection"] == "UNKNOWN"
    assert manifest["controller_sha"] == CONTROLLER_SHA
    assert manifest["candidate_sha"] == (CANDIDATE_SHA if mode == "acceptance" else None)
    result, new_manifest = run_guard(policy, client, context, mode=mode, phase="approved", manifest=manifest)
    assert result["status"] == result["native_gate"] == result["automated_policy_check"] == "PASS"
    assert result["administrative_protection"] == "UNKNOWN"
    assert result["administrative_protection_reason"] == "separate_full_administrative_receipt_required"
    assert result["shared_postgres_acceptance"] == "NOT_EXECUTED"
    assert new_manifest is None
    assert result["approvals"][0]["review_time"] is None
    assert "An untrusted comment" not in json.dumps(result)
    assert "2020-01-01" not in json.dumps(result)


@pytest.mark.parametrize("mutation,reason", [
    ("head", "candidate_head_changed"),
    ("rerun_context", "rerun_forbidden"),
    ("rerun_server", "rerun_forbidden"),
    ("main", "controller_main_changed"),
    ("closed_pr", "pr_not_open"),
    ("policy", "manifest_binding_changed"),
    ("manifest_candidate", "manifest_binding_changed"),
    ("other_workflow", "workflow_path_mismatch"),
])
def test_changes_during_approval_wait_block_before_candidate_execution(mutation, reason):
    policy, client, context = scenario()
    before, manifest = run_guard(policy, client, context)
    assert before["status"] == "PASS"
    if mutation == "head":
        client.responses[PREFIX + "/pulls/3"]["head"]["sha"] = "c" * 40
    elif mutation == "rerun_context":
        context["GITHUB_RUN_ATTEMPT"] = "2"
    elif mutation == "rerun_server":
        client.responses[PREFIX + "/actions/runs/91"]["run_attempt"] = 2
    elif mutation == "main":
        client.responses[PREFIX + "/branches/main"]["commit"]["sha"] = "c" * 40
    elif mutation == "closed_pr":
        client.responses[PREFIX + "/pulls/3"]["state"] = "closed"
    elif mutation == "policy":
        policy["controller"]["allowed_actors"].append("additional-maintainer")
    elif mutation == "manifest_candidate":
        manifest["candidate_sha"] = "c" * 40
    else:
        client.responses[PREFIX + "/actions/workflows/10"]["path"] = ".github/workflows/foreign.yml"
    result, _ = run_guard(policy, client, context, phase="approved", manifest=manifest)
    assert result["status"] == "FAIL"
    assert result["reason"] == reason
    candidate_execution = Mock()
    if result["status"] == "PASS":
        candidate_execution()
    candidate_execution.assert_not_called()


@pytest.mark.parametrize("mutation,reason", [
    ("absent", "approval_missing"),
    ("rejected", "approval_not_approved"),
    ("conflicting", "approval_not_approved"),
    ("wrong_environment", "approval_missing"),
    ("wrong_reviewer", "approval_reviewer_not_allowed"),
    ("other_run", "run_id_mismatch"),
])
def test_approval_is_specific_to_the_run_environment_and_reviewer(mutation, reason):
    policy, client, context = scenario()
    _, manifest = run_guard(policy, client, context)
    history = client.responses[PREFIX + "/actions/runs/91/approvals"]
    if mutation == "absent":
        history.clear()
    elif mutation == "rejected":
        history[0]["state"] = "rejected"
    elif mutation == "conflicting":
        history.append({**copy.deepcopy(history[0]), "state": "rejected"})
    elif mutation == "wrong_environment":
        history[0]["environments"][0]["id"] = 456
    elif mutation == "wrong_reviewer":
        history[0]["user"] = {"id": 1, "login": "someone-else"}
    else:
        client.responses[PREFIX + "/actions/runs/91"]["id"] = 92
    result, _ = run_guard(policy, client, context, phase="approved", manifest=manifest)
    assert result["status"] == "FAIL"
    assert result["reason"] == reason


@pytest.mark.parametrize("conclusion", ["skipped", "neutral", "cancelled", "failure"])
def test_successful_workflow_cannot_hide_a_non_successful_required_job(conclusion):
    policy, client, context = scenario()
    client.lists[PREFIX + "/actions/runs/1020/attempts/1/jobs?per_page=100", "jobs"][0]["conclusion"] = conclusion
    report, manifest = run_guard(policy, client, context)
    assert report["status"] == "FAIL"
    assert report["reason"] == "prerequisite_job_not_success"
    assert manifest is None


@pytest.mark.parametrize("removed", ["route-audit", "outage-fail-closed"])
def test_candidate_prerequisite_requires_both_named_jobs(removed):
    policy, client, context = scenario()
    route_index = next(i for i, path in enumerate(policy["controller"]["required_workflows"], 20)
                       if path.endswith("mor26-route-audit.yml"))
    key = (f"{PREFIX}/actions/runs/{1000 + route_index}/attempts/1/jobs?per_page=100", "jobs")
    client.lists[key] = [job for job in client.lists[key] if job["name"] != removed]
    report, manifest = run_guard(policy, client, context)
    assert report["status"] == "FAIL"
    assert report["reason"] == "candidate_route_or_outage_job_missing"
    assert manifest is None


@pytest.mark.parametrize("phase", ["preflight", "approved"])
def test_partial_prerequisite_rerun_cannot_hide_a_skipped_job(phase):
    policy, client, context = scenario()
    _, manifest = run_guard(policy, client, context)
    original_jobs = client.lists[PREFIX + "/actions/runs/1020/attempts/1/jobs?per_page=100", "jobs"]
    original_jobs.append({**copy.deepcopy(original_jobs[0]), "id": 3000, "conclusion": "skipped"})
    client.responses[PREFIX + "/actions/runs/1020"]["run_attempt"] = 2
    client.lists[PREFIX + "/actions/runs/1020/attempts/2/jobs?per_page=100", "jobs"] = [
        {**copy.deepcopy(original_jobs[0]), "run_attempt": 2},
    ]
    report, new_manifest = run_guard(policy, client, context, phase=phase, manifest=manifest)
    assert report["status"] == "FAIL"
    assert report["reason"] == "prerequisite_rerun_forbidden"
    assert new_manifest is None
    assert PREFIX + "/actions/runs/1020/attempts/2/jobs?per_page=100" not in client.calls


def test_latest_pending_prerequisite_does_not_fall_back_to_older_green_run():
    policy, client, context = scenario()
    runs = client.lists[f"{PREFIX}/actions/workflows/20/runs?event=pull_request&head_sha={CANDIDATE_SHA}&per_page=100",
                        "workflow_runs"]
    replacement = {**copy.deepcopy(runs[0]), "id": 9999, "run_number": 2, "status": "in_progress", "conclusion": None}
    runs.insert(0, replacement)
    client.responses[PREFIX + "/actions/runs/9999"] = replacement
    report, manifest = run_guard(policy, client, context)
    assert report["reason"] == "prerequisite_not_success"
    assert report["status"] == "FAIL" and manifest is None


def test_missing_binding_in_newer_run_cannot_select_an_older_green_run():
    policy, client, context = scenario()
    runs = client.lists[f"{PREFIX}/actions/workflows/20/runs?event=pull_request&head_sha={CANDIDATE_SHA}&per_page=100",
                        "workflow_runs"]
    runs.append({**copy.deepcopy(runs[0]), "id": 9999, "run_number": 2, "pull_requests": []})
    report, manifest = run_guard(policy, client, context)
    assert report["reason"] == "prerequisite_pr_binding_missing"
    assert report["status"] == "UNKNOWN" and manifest is None


@pytest.mark.parametrize("part,field", [
    ("run", "event"), ("run", "head_sha"), ("pr", "state"),
    ("workflow", "path"), ("approval", "state"), ("reviewer", "login"),
    ("job", "conclusion"),
])
def test_missing_required_remote_fields_are_unknown_not_policy_drift(part, field):
    policy, client, context = scenario()
    _, manifest = run_guard(policy, client, context)
    objects = {
        "run": client.responses[PREFIX + "/actions/runs/91"],
        "pr": client.responses[PREFIX + "/pulls/3"],
        "workflow": client.responses[PREFIX + "/actions/workflows/10"],
        "approval": client.responses[PREFIX + "/actions/runs/91/approvals"][0],
        "reviewer": client.responses[PREFIX + "/actions/runs/91/approvals"][0]["user"],
        "job": client.lists[PREFIX + "/actions/runs/1020/attempts/1/jobs?per_page=100", "jobs"][0],
    }
    del objects[part][field]
    report, _ = run_guard(policy, client, context, phase="approved", manifest=manifest)
    assert report["status"] == "UNKNOWN"
    assert report["native_gate"] == "NOT_OBSERVED"


def test_incomplete_prerequisite_pagination_is_unknown():
    policy, client, context = scenario()
    client.lists[PREFIX + "/actions/runs/1020/attempts/1/jobs?per_page=100", "jobs"] = GitHubReadError("incomplete_pagination")
    report, manifest = run_guard(policy, client, context)
    assert report["status"] == "UNKNOWN"
    assert report["reason"] == "github_metadata_unavailable"
    assert manifest is None


@pytest.mark.parametrize("state", ["missing_bypass", "bypass_enabled", "unpinned_environment"])
def test_marker_canary_records_native_receipt_without_claiming_administrative_pass(state):
    policy, client, context = scenario("canary")
    environment = client.responses[PREFIX + "/environments/mor26-acceptance"]
    if state == "missing_bypass":
        del environment["can_admins_bypass"]
    elif state == "bypass_enabled":
        environment["can_admins_bypass"] = True
    else:
        policy["environment"]["id"] = None
    before, manifest = run_guard(policy, client, context, mode="canary")
    assert before["status"] == "PASS"
    result, _ = run_guard(policy, client, context, mode="canary", phase="approved", manifest=manifest)
    assert result["status"] == result["native_gate"] == "PASS"
    assert result["automated_policy_check"] == ("FAIL" if state == "bypass_enabled" else "UNKNOWN")
    assert result["administrative_protection"] == "UNKNOWN"
    assert result["shared_postgres_acceptance"] == "NOT_EXECUTED"
    assert manifest["candidate_sha"] is None and manifest["pr_number"] is None
    assert manifest["environment_identity_pinned"] is (state != "unpinned_environment")
    assert not any("/pulls/" in path for path in client.calls)


@pytest.mark.parametrize("state", ["missing", "enabled"])
def test_acceptance_never_uses_canary_policy_exceptions(state):
    policy, client, context = scenario()
    environment = client.responses[PREFIX + "/environments/mor26-acceptance"]
    if state == "missing":
        del environment["can_admins_bypass"]
    else:
        environment["can_admins_bypass"] = True
    result, manifest = run_guard(policy, client, context)
    assert result["status"] == ("UNKNOWN" if state == "missing" else "FAIL")
    assert result["reason"] == "environment_policy_not_pass"
    assert manifest is None
    assert not any("/pulls/" in path for path in client.calls)


def test_manifest_file_is_bound_to_the_preflight_output_hash(tmp_path):
    path = tmp_path / "manifest.json"
    raw = b'{"candidate_sha": "fixture"}\n'
    path.write_bytes(raw)
    assert guard.read_manifest(path, hashlib.sha256(raw).hexdigest()) == {"candidate_sha": "fixture"}
    with pytest.raises(guard.GuardBlocked, match="manifest_digest_mismatch"):
        guard.read_manifest(path, "a" * 64)
    with pytest.raises(guard.GuardBlocked, match="manifest_digest_missing"):
        guard.read_manifest(path, None)


def test_cli_preserves_existing_evidence_and_writes_sanitized_input_failures(tmp_path, capsys):
    policy = tmp_path / "policy.json"
    policy.write_text("invalid sensitive input must not appear in output")
    report = tmp_path / "report.json"
    manifest = tmp_path / "manifest.json"
    args = ["--phase", "preflight", "--mode", "acceptance", "--policy", str(policy),
            "--manifest", str(manifest), "--output", str(report), "--pr", "3", "--candidate-sha", CANDIDATE_SHA]
    assert guard.main(args) == 2
    original = report.read_bytes()
    assert json.loads(original)["reason"] == "policy_invalid"
    assert not manifest.exists()
    assert guard.main(args) == 2
    assert report.read_bytes() == original
    rendered = capsys.readouterr().out + original.decode()
    assert "invalid sensitive" not in rendered
    assert str(tmp_path) not in rendered


def test_invalid_dispatch_never_performs_a_github_read():
    policy, client, context = scenario()
    context["GITHUB_REF"] = "refs/heads/feature"
    report, manifest = run_guard(policy, client, context)
    assert report["status"] == "FAIL" and report["reason"] == "controller_ref_mismatch"
    assert manifest is None and client.calls == []
