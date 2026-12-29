"""Bind a trusted MOR-26 dispatch and native approval to one reviewed candidate.

This program reads GitHub metadata only. It never imports candidate code, obtains
database credentials, approves a deployment, or contacts a scientific provider.
Run it from the controller checkout pinned to GITHUB_WORKFLOW_SHA.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.verify_mor26_environment_policy import (  # noqa: E402
    GitHubClient,
    GitHubReadError,
    PolicyError,
    audit,
    read_policy,
)


SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
POSITIVE_INTEGER = re.compile(r"[1-9][0-9]*\Z")
MANIFEST_SCHEMA = "mor26_dispatch_manifest/1"
REPORT_SCHEMA = "mor26_dispatch_guard/1"
MAX_MANIFEST_BYTES = 1_000_000


class GuardBlocked(Exception):
    """Only constant reason codes, never an upstream response or exception."""

    def __init__(self, code: str, status: str = "FAIL") -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def _require(condition: bool, code: str, status: str = "FAIL") -> None:
    if not condition:
        raise GuardBlocked(code, status)


def _object(value: Any) -> dict[str, Any]:
    _require(isinstance(value, dict), "metadata_shape_invalid", "UNKNOWN")
    return dict(value)


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _text(data: dict[str, Any], field: str, scope: str) -> str:
    value = data.get(field)
    _require(isinstance(value, str) and bool(value), f"{scope}_{field}_unavailable", "UNKNOWN")
    return str(value)


def _integer(data: dict[str, Any], field: str, scope: str) -> int:
    value = data.get(field)
    _require(_positive_int(value), f"{scope}_{field}_unavailable", "UNKNOWN")
    assert isinstance(value, int)
    return value


def _sha(data: dict[str, Any], field: str, scope: str) -> str:
    value = _text(data, field, scope)
    _require(SHA.fullmatch(value) is not None, f"{scope}_{field}_unavailable", "UNKNOWN")
    return value


def _number(value: str | None, code: str) -> int:
    _require(isinstance(value, str) and POSITIVE_INTEGER.fullmatch(value) is not None, code)
    return int(str(value))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical_digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def dispatch_identity(
    policy: dict[str, Any],
    context: Mapping[str, str],
    mode: str,
    pr_number: str | None,
    candidate_sha: str | None,
) -> dict[str, Any]:
    """Validate environment context before constructing any API path."""
    controller = policy["controller"]
    repository = policy["repository"]
    _require(mode in ("acceptance", "canary"), "mode_invalid")
    path_key = "workflow_path" if mode == "acceptance" else "canary_workflow_path"
    workflow_path = controller[path_key]
    ref = controller["ref"]
    _require(context.get("GITHUB_REPOSITORY") == repository, "repository_mismatch")
    _require(context.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "event_not_dispatch")
    _require(context.get("GITHUB_REF") == ref, "controller_ref_mismatch")
    _require(
        context.get("GITHUB_WORKFLOW_REF") == f"{repository}/{workflow_path}@{ref}",
        "controller_workflow_mismatch",
    )
    _require(context.get("GITHUB_SERVER_URL") == "https://github.com", "github_origin_mismatch")
    _require(context.get("GITHUB_API_URL") == "https://api.github.com", "github_origin_mismatch")
    controller_sha = context.get("GITHUB_WORKFLOW_SHA", "")
    _require(SHA.fullmatch(controller_sha) is not None, "controller_sha_invalid")
    _require(context.get("GITHUB_SHA") == controller_sha, "controller_sha_mismatch")
    actor = context.get("GITHUB_ACTOR")
    triggering_actor = context.get("GITHUB_TRIGGERING_ACTOR")
    _require(actor in controller["allowed_actors"], "actor_not_allowed")
    _require(triggering_actor in controller["allowed_actors"], "triggering_actor_not_allowed")
    run_id = _number(context.get("GITHUB_RUN_ID"), "run_id_invalid")
    attempt = _number(context.get("GITHUB_RUN_ATTEMPT"), "run_attempt_invalid")
    _require(attempt == controller["run_attempt"] == 1, "rerun_forbidden")
    pr = None
    if mode == "acceptance":
        pr = _number(pr_number, "pr_number_invalid")
        _require(isinstance(candidate_sha, str) and SHA.fullmatch(candidate_sha) is not None, "candidate_sha_invalid")
    else:
        _require(pr_number is None and candidate_sha is None, "canary_must_not_select_candidate")
    return {
        "repository": repository,
        "mode": mode,
        "pr_number": pr,
        "candidate_sha": candidate_sha,
        "controller_sha": controller_sha,
        "controller_ref": ref,
        "controller_workflow": workflow_path,
        "run_id": run_id,
        "run_attempt": attempt,
        "actor": actor,
        "triggering_actor": triggering_actor,
    }


def verify_run(client: GitHubClient, identity: dict[str, Any]) -> None:
    prefix = f"/repos/{identity['repository']}"
    run = _object(client.get(f"{prefix}/actions/runs/{identity['run_id']}"))
    _require(_integer(run, "id", "run") == identity["run_id"], "run_id_mismatch")
    _require(_integer(run, "run_attempt", "run") == identity["run_attempt"] == 1, "rerun_forbidden")
    workflow_id = _integer(run, "workflow_id", "run")
    _require(_text(run, "event", "run") == "workflow_dispatch", "run_event_mismatch")
    _require(_sha(run, "head_sha", "run") == identity["controller_sha"], "run_controller_sha_mismatch")
    _require(_text(run, "head_branch", "run") == identity["controller_ref"].removeprefix("refs/heads/"), "run_ref_mismatch")
    _require(_text(run, "status", "run") == "in_progress", "run_not_in_progress")
    for field in ("repository", "head_repository"):
        _require(_text(_object(run.get(field)), "full_name", "run_repository") == identity["repository"],
                 "run_repository_mismatch")
    for field in ("actor", "triggering_actor"):
        _require(_text(_object(run.get(field)), "login", "run_actor") == identity[field], "run_actor_mismatch")
    workflow = _object(client.get(f"{prefix}/actions/workflows/{workflow_id}"))
    _require(_integer(workflow, "id", "workflow") == workflow_id, "workflow_id_mismatch")
    _require(_text(workflow, "path", "workflow") == identity["controller_workflow"], "workflow_path_mismatch")
    _require(_text(workflow, "state", "workflow") == "active", "workflow_not_active")
    branch = _object(client.get(f"{prefix}/branches/main"))
    _require(_sha(_object(branch.get("commit")), "sha", "main_commit") == identity["controller_sha"], "controller_main_changed")


def verify_pr(
    policy: dict[str, Any], client: GitHubClient, identity: dict[str, Any]
) -> dict[str, Any]:
    pr = _object(client.get(f"/repos/{identity['repository']}/pulls/{identity['pr_number']}"))
    _require(_integer(pr, "number", "pr") == identity["pr_number"], "pr_number_mismatch")
    _require(_text(pr, "state", "pr") == "open", "pr_not_open")
    _require(_text(_object(pr.get("user")), "login", "pr_author") in policy["controller"]["allowed_pr_authors"],
             "pr_author_not_allowed")
    head, base = _object(pr.get("head")), _object(pr.get("base"))
    _require(_sha(head, "sha", "pr_head") == identity["candidate_sha"], "candidate_head_changed")
    for side in (head, base):
        _require(_text(_object(side.get("repo")), "full_name", "pr_repository") == identity["repository"],
                 "pr_repository_mismatch")
    _require(_text(base, "ref", "pr_base") == policy["main_branch"]["name"], "pr_base_mismatch")
    return pr


def _run_targets_pr(run: dict[str, Any], identity: dict[str, Any]) -> bool:
    pulls = run.get("pull_requests")
    _require(isinstance(pulls, list) and bool(pulls), "prerequisite_pr_binding_missing", "UNKNOWN")
    assert isinstance(pulls, list)
    matches = False
    numbers: set[int] = set()
    for item in pulls:
        pull = _object(item)
        number = _integer(pull, "number", "prerequisite_pr")
        _require(number not in numbers, "prerequisite_pr_binding_duplicated", "UNKNOWN")
        numbers.add(number)
        if number == identity["pr_number"]:
            _require(_sha(_object(pull.get("head")), "sha", "prerequisite_pr_head") == identity["candidate_sha"],
                     "prerequisite_pr_sha_mismatch")
            matches = True
    return matches


def verify_prerequisites(
    policy: dict[str, Any], client: GitHubClient, identity: dict[str, Any]
) -> list[dict[str, Any]]:
    """Use the newest matching run, including failed/pending replacements.

    A successful workflow conclusion alone is insufficient: every job in the
    first attempt must have executed successfully, with complete pagination.
    Reruns are rejected because their job inventory may be incomplete.
    """
    prefix = f"/repos/{identity['repository']}/actions"
    receipts = []
    for path in policy["controller"]["required_workflows"]:
        workflow = _object(client.get(f"{prefix}/workflows/{quote(Path(path).name, safe='')}"))
        workflow_id = _integer(workflow, "id", "prerequisite_workflow")
        _require(_text(workflow, "path", "prerequisite_workflow") == path
                 and _text(workflow, "state", "prerequisite_workflow") == "active", "prerequisite_workflow_mismatch")
        runs = client.paginate(
            f"{prefix}/workflows/{workflow_id}/runs?event=pull_request&head_sha={identity['candidate_sha']}&per_page=100",
            "workflow_runs",
        )
        matching = []
        for value in runs:
            run = _object(value)
            _integer(run, "id", "prerequisite_run")
            _integer(run, "run_number", "prerequisite_run")
            _require(_text(run, "event", "prerequisite_run") == "pull_request"
                     and _sha(run, "head_sha", "prerequisite_run") == identity["candidate_sha"],
                     "prerequisite_query_mismatch")
            _require(_integer(run, "workflow_id", "prerequisite_run") == workflow_id, "prerequisite_workflow_mismatch")
            if _run_targets_pr(run, identity):
                matching.append(run)
        _require(bool(matching), "prerequisite_missing", "UNKNOWN")
        newest = max(matching, key=lambda row: (row["run_number"], row["id"]))
        current = _object(client.get(f"{prefix}/runs/{newest['id']}"))
        for field in ("id", "workflow_id", "run_number", "head_sha", "event"):
            actual = _integer(current, field, "prerequisite_run") if type(newest[field]) is int else _text(
                current, field, "prerequisite_run"
            )
            _require(actual == newest[field], "prerequisite_run_changed")
        _require(_run_targets_pr(current, identity), "prerequisite_pr_mismatch")
        for field in ("repository", "head_repository"):
            _require(_text(_object(current.get(field)), "full_name", "prerequisite_repository") == identity["repository"],
                     "prerequisite_repository_mismatch")
        _require(_text(current, "status", "prerequisite_run") == "completed"
                 and _text(current, "conclusion", "prerequisite_run") == "success", "prerequisite_not_success")
        attempt = _integer(current, "run_attempt", "prerequisite_run")
        _require(attempt == 1, "prerequisite_rerun_forbidden")
        jobs = client.paginate(f"{prefix}/runs/{current['id']}/attempts/{attempt}/jobs?per_page=100", "jobs")
        _require(bool(jobs), "prerequisite_jobs_missing", "UNKNOWN")
        job_names = []
        for value in jobs:
            job = _object(value)
            job_names.append(_text(job, "name", "prerequisite_job"))
            _require(_integer(job, "run_id", "prerequisite_job") == current["id"], "prerequisite_job_run_mismatch")
            _require(_integer(job, "run_attempt", "prerequisite_job") == attempt, "prerequisite_job_attempt_mismatch")
            _require(_sha(job, "head_sha", "prerequisite_job") == identity["candidate_sha"], "prerequisite_job_sha_mismatch")
            _require(_text(job, "status", "prerequisite_job") == "completed"
                     and _text(job, "conclusion", "prerequisite_job") == "success", "prerequisite_job_not_success")
        if path == ".github/workflows/mor26-route-audit.yml":
            _require(
                job_names.count("route-audit") == 1 and job_names.count("outage-fail-closed") == 1,
                "candidate_route_or_outage_job_missing",
            )
        receipts.append({
            "workflow_path": path,
            "workflow_id": workflow_id,
            "run_id": current["id"],
            "run_attempt": attempt,
            "candidate_sha": identity["candidate_sha"],
            "job_count": len(jobs),
        })
    _require(bool(receipts), "prerequisites_not_configured", "UNKNOWN")
    return receipts


def verify_approval(
    policy: dict[str, Any], client: GitHubClient, identity: dict[str, Any], environment_id: int
) -> list[dict[str, Any]]:
    """The endpoint binds the receipt to run_id; the manifest binds the SHA.

    GitHub's documented review-history response has no approval timestamp or
    run_attempt. Fresh dispatch only is mandatory. Environment creation times
    and updated_at values are not review times.
    """
    history = client.get(f"/repos/{identity['repository']}/actions/runs/{identity['run_id']}/approvals")
    _require(isinstance(history, list), "approval_history_incomplete", "UNKNOWN")
    allowed = {
        (reviewer["id"], reviewer["login"])
        for reviewer in policy["environment"]["reviewers"]
        if reviewer["type"] == "User"
    }
    receipts = []
    for value in history:
        review = _object(value)
        environments = review.get("environments")
        _require(isinstance(environments, list), "approval_environments_incomplete", "UNKNOWN")
        assert isinstance(environments, list)
        relevant = False
        for item in environments:
            environment = _object(item)
            observed_id = _integer(environment, "id", "approval_environment")
            observed_name = _text(environment, "name", "approval_environment")
            if observed_id == environment_id:
                _require(observed_name == policy["environment"]["name"], "approval_environment_mismatch")
                relevant = True
        if not relevant:
            continue
        _require(_text(review, "state", "approval") == "approved", "approval_not_approved")
        user = _object(review.get("user"))
        user_id, login = _integer(user, "id", "approval_reviewer"), _text(user, "login", "approval_reviewer")
        _require((user_id, login) in allowed, "approval_reviewer_not_allowed")
        if policy["environment"]["prevent_self_review"]:
            _require(user["login"] != identity["actor"], "approval_self_review_forbidden")
        receipts.append({
            "environment_id": environment_id,
            "reviewer_id": user["id"],
            "reviewer_login": user["login"],
            "state": "approved",
            "review_time": None,
            "review_time_source": "not_exposed_by_review_history_api",
        })
    _require(bool(receipts), "approval_missing")
    return receipts


def assess(
    policy: dict[str, Any],
    client: GitHubClient,
    context: Mapping[str, str],
    *,
    phase: str,
    mode: str,
    pr_number: str | None = None,
    candidate_sha: str | None = None,
    manifest: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Return sanitized evidence and, on a passing preflight, a manifest."""
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA,
        "phase": phase,
        "mode": mode,
        "observed_at": _now(),
        "status": "UNKNOWN",
        "automated_policy_check": "UNKNOWN",
        "administrative_protection": "UNKNOWN",
        "administrative_protection_reason": "separate_full_administrative_receipt_required",
        "native_gate": "NOT_OBSERVED",
        "shared_postgres_acceptance": "NOT_EXECUTED",
    }
    try:
        _require(phase in ("preflight", "approved"), "phase_invalid")
        identity = dispatch_identity(policy, context, mode, pr_number, candidate_sha)
        report["identity"] = identity
        verify_run(client, identity)
        environment_audit = audit(policy, client)
        report["environment_audit"] = environment_audit
        policy_status = environment_audit.get("status")
        _require(policy_status in ("PASS", "FAIL", "UNKNOWN"), "policy_result_invalid", "UNKNOWN")
        report["automated_policy_check"] = policy_status
        if mode == "acceptance":
            _require(policy_status == "PASS", "environment_policy_not_pass", str(policy_status))
        observed = _object(environment_audit.get("observed_environment"))
        environment_id = observed.get("id")
        _require(_positive_int(environment_id), "environment_identity_unavailable", "UNKNOWN")
        assert isinstance(environment_id, int)
        _require(_text(observed, "name", "environment") == policy["environment"]["name"], "environment_name_mismatch")
        for field in ("policy_sha256", "configuration_digest"):
            _require(isinstance(environment_audit.get(field), str) and DIGEST.fullmatch(environment_audit[field]) is not None,
                     "policy_digest_unavailable", "UNKNOWN")
        _require(environment_audit["policy_sha256"] == _canonical_digest(policy), "policy_digest_mismatch")
        prerequisites = []
        if mode == "acceptance":
            verify_pr(policy, client, identity)
            prerequisites = verify_prerequisites(policy, client, identity)
        binding = {
            "schema_version": MANIFEST_SCHEMA,
            **identity,
            "environment_id": environment_id,
            "environment_name": policy["environment"]["name"],
            "environment_identity_pinned": policy["environment"]["id"] == environment_id,
            "policy_sha256": environment_audit["policy_sha256"],
            "configuration_digest": environment_audit["configuration_digest"],
            "automated_policy_check": policy_status,
            "prerequisites": prerequisites,
        }
        if phase == "preflight":
            _require(manifest is None, "preflight_manifest_supplied")
            binding["created_at"] = report["observed_at"]
            report.update(status="PASS", reason="preflight_verified")
            return report, binding
        _require(isinstance(manifest, dict), "manifest_missing", "UNKNOWN")
        assert manifest is not None
        _require(set(manifest) == set(binding) | {"created_at"}, "manifest_schema_mismatch")
        for field, expected in binding.items():
            _require(type(manifest[field]) is type(expected) and manifest[field] == expected, "manifest_binding_changed")
        created_at = manifest.get("created_at")
        _require(isinstance(created_at, str), "manifest_time_invalid", "UNKNOWN")
        created = datetime.fromisoformat(str(created_at))
        _require(created.tzinfo is not None and created.utcoffset() is not None, "manifest_time_invalid", "UNKNOWN")
        _require(created <= datetime.now(timezone.utc), "manifest_time_invalid", "UNKNOWN")
        report["approvals"] = verify_approval(policy, client, identity, environment_id)
        report.update(status="PASS", reason="native_approval_verified", native_gate="PASS")
    except GuardBlocked as error:
        report.update(status=error.status, reason=error.code)
    except GitHubReadError:
        report.update(status="UNKNOWN", reason="github_metadata_unavailable")
    except (KeyError, TypeError, ValueError, OverflowError):
        report.update(status="UNKNOWN", reason="metadata_invalid")
    return report, None


def read_manifest(path: Path, expected_digest: str | None) -> dict[str, Any]:
    _require(isinstance(expected_digest, str) and DIGEST.fullmatch(expected_digest) is not None, "manifest_digest_missing")
    with path.open("rb") as handle:
        raw = handle.read(MAX_MANIFEST_BYTES + 1)
    _require(len(raw) <= MAX_MANIFEST_BYTES, "manifest_too_large")
    _require(hashlib.sha256(raw).hexdigest() == expected_digest, "manifest_digest_mismatch")
    return _object(json.loads(raw))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True, choices=("preflight", "approved"))
    parser.add_argument("--mode", required=True, choices=("acceptance", "canary"))
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--pr")
    parser.add_argument("--candidate-sha")
    args = parser.parse_args(argv)
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA,
        "phase": args.phase,
        "mode": args.mode,
        "observed_at": _now(),
        "status": "UNKNOWN",
        "reason": "guard_not_completed",
        "automated_policy_check": "UNKNOWN",
        "administrative_protection": "UNKNOWN",
        "administrative_protection_reason": "separate_full_administrative_receipt_required",
        "native_gate": "NOT_OBSERVED",
        "shared_postgres_acceptance": "NOT_EXECUTED",
    }
    try:
        policy = read_policy(args.policy)
        manifest = read_manifest(args.manifest, args.manifest_sha256) if args.phase == "approved" else None
        report, new_manifest = assess(
            policy, GitHubClient(os.environ.get("GITHUB_TOKEN", "")), os.environ,
            phase=args.phase, mode=args.mode, pr_number=args.pr,
            candidate_sha=args.candidate_sha, manifest=manifest,
        )
        if new_manifest is not None:
            _write_json(args.manifest, new_manifest)
    except GuardBlocked as error:
        report.update(status=error.status, reason=error.code)
    except PolicyError:
        report.update(status="UNKNOWN", reason="policy_invalid")
    except Exception:
        # Exception messages may contain paths, input values or API credentials.
        report.update(status="UNKNOWN", reason="guard_input_or_storage_unavailable")
    try:
        _write_json(args.output, report)
    except Exception:
        print("[ERROR] MOR-26 guard: UNKNOWN reason=evidence_write_failed")
        return 2
    print(f"[INFO] MOR-26 guard: {report['status']} reason={report['reason']}")
    return {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
