"""Parsed-YAML regression tests for GitHub Actions workflow security.

Asserts across every .github/workflows/*.yml:

1. Every ``actions/checkout`` step sets ``persist-credentials: false``.
2. Every job that references proprietary provider secrets declares
   ``environment: live-research`` (reviewer-gated before secrets are exposed).
3. Only explicitly allowlisted jobs receive ``contents: write`` or
   ``pull-requests: write`` permissions.

The tests parse actual YAML so structural changes in any workflow surface
immediately without relying on substring searches that can miss nested keys.
"""

from __future__ import annotations

import os
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import subprocess
from typing import Any, Dict, List

import pytest
import yaml

WORKFLOWS_DIR = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# Provider secret names that require a reviewer-gated environment.
PROVIDER_SECRETS: frozenset[str] = frozenset(
    {
        "CROSSREF_MAILTO",
        "ELSEVIER_API_KEY",
        "SCOPUS_API_KEY",
        "OPENALEX_API_KEY",
        "WOS_API_KEY",
        "SCIVAL_API_KEY",
        "MICROSOFT_TENANT_ID",
        "MICROSOFT_CLIENT_ID",
        "MICROSOFT_CLIENT_SECRET",
    }
)

# Jobs that are explicitly permitted to hold elevated write permissions.
# Key: workflow file stem, Value: set of allowed job IDs.
ALLOWED_WRITE_JOBS: Dict[str, set[str]] = {
    "full-live-analysis": {"commit-outputs"},
    "dependency-submission": {"dependency-submission"},
}


def _load_workflows() -> Dict[str, Any]:
    """Return {filename_stem: parsed_yaml} for every tracked workflow."""
    workflows: Dict[str, Any] = {}
    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        if wf_path.name == "codeql.yml":
            # CodeQL workflow is managed separately (PR #196); skip.
            continue
        with wf_path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        workflows[wf_path.stem] = data
    return workflows


def _checkout_steps_for_job(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect all checkout steps from a job definition."""
    results = []
    for step in job.get("steps") or []:
        uses = step.get("uses", "")
        if uses.startswith("actions/checkout@"):
            results.append(step)
    return results


def _job_references_provider_secrets(job: Dict[str, Any]) -> bool:
    """Return True if the job env block references any provider secret."""
    env = job.get("env") or {}
    for value in env.values():
        if not isinstance(value, str):
            continue
        for secret in PROVIDER_SECRETS:
            if secret in value:
                return True
    return False


def _job_write_permissions(job: Dict[str, Any]) -> Dict[str, str]:
    """Return the job-level permissions dict (may be empty if inherited)."""
    return dict(job.get("permissions") or {})


def _effective_write_permissions(
    wf: Dict[str, Any], job: Dict[str, Any],
) -> Dict[str, str]:
    """Return effective permissions by combining workflow and job scopes.

    Job-level permissions override workflow-level when present.  Workflow-level
    ``permissions: write-all`` or string forms are expanded.
    """
    wf_perms: Any = wf.get("permissions") or {}
    job_perms: Any = job.get("permissions") or {}

    # Handle string shorthand forms.
    if isinstance(wf_perms, str):
        if wf_perms == "write-all":
            wf_perms = {"contents": "write", "pull-requests": "write"}
        else:
            wf_perms = {}
    if isinstance(job_perms, str):
        if job_perms == "write-all":
            job_perms = {"contents": "write", "pull-requests": "write"}
        else:
            job_perms = {}

    # Job-level overrides workflow-level when present; otherwise inherit.
    if job_perms:
        return dict(job_perms)
    return dict(wf_perms)


def test_ledger_diagnostic_requires_reviewed_budget_inputs_and_environment() -> None:
    workflow = _load_workflows()["mor25-ledger-diagnostic"]
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {
        "budget_path", "budget_artifact_run_id", "budget_artifact_name",
        "budget_file_sha256", "expected_budget_sha256",
        "expected_plan_sha256", "expected_session_role",
    }
    assert all(value["required"] is True for value in inputs.values())
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    job = workflow["jobs"]["diagnose"]
    assert job["environment"] == "live-research"
    assert job["if"] == "github.ref == 'refs/heads/main'"
    step = next(step for step in job["steps"] if step.get("name") == "Read approved authorization")
    assert step["run"] == "python -m scripts.mor25_ledger_diagnostic"
    assert step["env"]["ATTEMPT_LEDGER_DSN"] == "${{ secrets.LIVE_ATTEMPT_LEDGER_RUNTIME_DSN }}"
    download = next(step for step in job["steps"] if step.get("name") == "Download reviewed budget artifact")
    empty = next(step for step in job["steps"] if step.get("name") == "Require an empty budget destination")
    assert job["steps"].index(empty) < job["steps"].index(download) < job["steps"].index(step)
    assert download["uses"] == "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093"
    assert download["with"] == {
        "name": "${{ inputs.budget_artifact_name }}",
        "run-id": "${{ inputs.budget_artifact_run_id }}",
        "github-token": "${{ github.token }}",
        "path": ".mor25-reviewed-budget",
    }
    assert "secrets." not in yaml.safe_dump(download)
    assert step["env"]["MOR25_BUDGET_PATH"] == ".mor25-reviewed-budget/${{ inputs.budget_path }}"
    for key, name in (
        ("MOR25_BUDGET_FILE_SHA256", "budget_file_sha256"),
        ("MOR25_EXPECTED_BUDGET_SHA256", "expected_budget_sha256"),
        ("MOR25_EXPECTED_PLAN_SHA256", "expected_plan_sha256"),
        ("MOR25_EXPECTED_SESSION_ROLE", "expected_session_role"),
    ):
        assert step["env"][key] == f"${{{{ inputs.{name} }}}}"


def test_full_live_preflight_and_dispatch_use_separate_protected_jobs() -> None:
    workflow = _load_workflows()["full-live-analysis"]
    jobs = workflow["jobs"]
    preflight = jobs["live-preflight"]
    dispatch = jobs["live-analysis"]

    assert preflight["environment"] == "live-research"
    assert dispatch["environment"] == "live-research"
    assert dispatch["needs"] == "live-preflight"
    assert "github.ref == 'refs/heads/main'" in preflight["if"]
    assert "github.ref == 'refs/heads/main'" in dispatch["if"]
    assert "secrets." not in yaml.safe_dump(preflight)
    assert "CROSSREF_MAILTO" not in yaml.safe_dump(preflight)
    assert "OPENALEX_API_KEY" not in yaml.safe_dump(preflight)
    assert not any(
        name.endswith("_API_KEY") or name.endswith("_CLIENT_SECRET")
        for name in preflight.get("env", {})
    )

    preflight_steps = {step.get("name"): step for step in preflight["steps"]}
    dispatch_steps = {step.get("name"): step for step in dispatch["steps"]}
    intent = preflight_steps["Require explicit live intent"]
    plan = preflight_steps["Validate and materialize proposed acquisition plan"]
    assert preflight["env"]["LIVE_RUN_AUTHORIZATION"] == "${{ inputs.live_run_authorization }}"
    assert 'test "$LIVE_RUN_AUTHORIZATION" = AUTHORIZE_LIVE_PROVIDER_CALLS' in intent["run"]
    assert preflight["steps"].index(intent) < preflight["steps"].index(plan)
    assert dispatch["steps"][0]["name"] == "Enforce live-run and publication freeze gates"
    assert "AUTHORIZE_LIVE_PROVIDER_CALLS" in dispatch["steps"][0]["run"]
    assert preflight_steps["Upload the plan for this workflow run only"]["uses"] == (
        "actions/upload-artifact@v4"
    )
    assert dispatch_steps["Download this run's preflight plan"]["uses"] == (
        "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093"
    )
    assert preflight_steps["Upload the plan for this workflow run only"]["with"]["name"] == (
        "full-live-preflight-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert dispatch_steps["Download this run's preflight plan"]["with"]["name"] == (
        "full-live-preflight-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert "needs.live-preflight.outputs.manifest_sha256" in yaml.safe_dump(dispatch)
    verify = list(dispatch["steps"]).index(
        dispatch_steps["Verify the plan against the preflight manifest"]
    )
    verification = dispatch["steps"][verify]["run"]
    assert "--plan preflight-bundle/api_budget_plan.json" in verification
    assert "--execution-plan outputs/governance/api_budget_plan.json" in verification
    initialize = list(dispatch["steps"]).index(
        dispatch_steps["Initialize physical HTTP-attempt budget and ledger"]
    )
    acquire = list(dispatch["steps"]).index(
        dispatch_steps["Export live research records"]
    )
    assert verify < initialize < acquire

    freeze = dispatch_steps["Enforce MOR-25 G2 shared-ledger freeze"]
    assert freeze["run"] == (
        "echo '::error::MOR-25 G2 BLOCKED: no verified durable atomic cross-runner "
        "attempt ledger; no live provider dispatch authorized.'\nexit 1\n"
    )


@pytest.mark.parametrize(
    ("ref", "allowed"),
    [
        ("refs/heads/main", True),
        ("refs/heads/Main", False),
        ("refs/heads/MAIN", False),
        ("refs/heads/main-extra", False),
        ("refs/tags/main", False),
        ("", False),
        (None, False),
    ],
)
def test_full_live_preflight_requires_exact_main_ref(ref: str | None, allowed: bool) -> None:
    jobs = _load_workflows()["full-live-analysis"]["jobs"]
    steps = jobs["live-preflight"]["steps"]
    gate = steps[0]
    assert gate["name"] == "Require exact main ref"
    assert not gate.get("if")
    assert not gate.get("continue-on-error")
    assert not jobs["live-preflight"].get("continue-on-error")
    assert jobs["live-analysis"]["needs"] == "live-preflight"
    env = os.environ.copy()
    if ref is None:
        env.pop("GITHUB_REF", None)
    else:
        env["GITHUB_REF"] = ref
    result = subprocess.run(["bash", "-c", gate["run"]], env=env, capture_output=True, text=True)
    assert (result.returncode == 0) is allowed


# ---------------------------------------------------------------------------
# Test 1 — every checkout disables persisted credentials
# ---------------------------------------------------------------------------


def test_all_checkouts_set_persist_credentials_false() -> None:
    """Every actions/checkout step in every workflow must set
    persist-credentials: false to prevent credential leakage on runners
    that may also handle proprietary provider secrets.
    """
    violations: List[str] = []
    workflows = _load_workflows()

    for wf_stem, wf in workflows.items():
        for job_id, job in (wf.get("jobs") or {}).items():
            for step in _checkout_steps_for_job(job):
                step_with = step.get("with") or {}
                if step_with.get("persist-credentials") is not False:
                    step_name = step.get("name", step.get("uses", "checkout"))
                    violations.append(
                        f"{wf_stem}.yml / job:{job_id} / step:'{step_name}' "
                        "— persist-credentials is not false"
                    )

    assert not violations, (
        "Workflows with checkout steps missing persist-credentials: false:\n"
        + "\n".join(f"  {v}" for v in violations)
    )


def test_ibm_workflow_limits_token_permissions() -> None:
    workflow = _load_workflows()["ibm"]
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        assert job.get("permissions", workflow["permissions"]) == {"contents": "read"}
    job = workflow["jobs"]["setup-build-publish-deploy"]
    assert job["environment"] == "production"
    text = (WORKFLOWS_DIR / "ibm.yml").read_text(encoding="utf-8")
    assert "Store IBM_CLOUD_API_KEY only in the reviewer-protected production environment" in text
    assert "remove any repository-level copy" in text


def test_ibm_workflow_fails_closed_without_verified_cli_toolchain() -> None:
    workflow = _load_workflows()["ibm"]
    job = workflow["jobs"]["setup-build-publish-deploy"]
    assert job["if"] is False
    assert workflow["jobs"]["verify-main"]["if"].strip().startswith("false &&")
    text = (WORKFLOWS_DIR / "ibm.yml").read_text(encoding="utf-8")
    assert "curl -fsSL https://clis.cloud.ibm.com/install/linux | sh" not in text
    assert "ibmcloud plugin install" not in text


def test_ibm_workflow_requires_source_ip_and_local_routing_evidence() -> None:
    workflow = _load_workflows()["ibm"]
    assert workflow["jobs"]["setup-build-publish-deploy"]["if"] is False
    text = (WORKFLOWS_DIR / "ibm.yml").read_text(encoding="utf-8")
    assert '.spec.externalTrafficPolicy = "Local"' in text
    assert "preserves client source IPs end-to-end without SNAT" in text
    assert "healthCheckNodePort" in text
    assert '.provider == "classic"' in text


def test_ibm_workflow_is_sha_bound_and_serialized() -> None:
    workflow = _load_workflows()["ibm"]
    trigger = workflow.get("on", workflow.get(True, {}))
    assert trigger["workflow_run"]["workflows"] == ["CI"]
    assert "concurrency" not in workflow
    job = workflow["jobs"]["setup-build-publish-deploy"]
    assert job["needs"] == "verify-main"
    assert job["concurrency"]["group"] == "ibm-deploy-${{ vars.IKS_CLUSTER }}"
    assert job["concurrency"]["cancel-in-progress"] is False
    assert job["concurrency"]["queue"] == "max"
    assert "${{ github.event.workflow_run.head_sha }}" in str(job)
    assert "IBM_CLOUD_API_KEY" not in (workflow.get("env") or {})


@pytest.mark.parametrize(
    "workflow_name,step_name,container",
    [
        ("ibm", "Smoke test image before publication", "ibm-image-smoke"),
        ("ci", "Smoke test production Docker image", "morskamary-container-smoke"),
    ],
)
@pytest.mark.parametrize("run_status,health_status", [(0, 0), (0, 1), (1, 0)])
def test_image_smoke_is_bounded_and_preserves_logs(
    tmp_path: Path, workflow_name: str, step_name: str, container: str,
    run_status: int, health_status: int,
) -> None:
    workflows = _load_workflows()
    job = workflows["ibm"]["jobs"]["setup-build-publish-deploy"]
    steps = job["steps"]
    names = [step["name"] for step in steps]
    assert names.index("Build with Docker") < names.index(
        "Smoke test image before publication"
    ) < names.index("Push the image to ICR")
    job_name = "setup-build-publish-deploy" if workflow_name == "ibm" else "test-suite"
    smoke = next(
        step["run"] for step in workflows[workflow_name]["jobs"][job_name]["steps"]
        if step["name"] == step_name
    )
    assert smoke.index("trap ") < smoke.index("docker run")
    assert "--rm" not in smoke
    assert '"$REGISTRY_HOSTNAME"/"$ICR_NAMESPACE"/"$IMAGE_NAME":"$IMAGE_TAG"' in (
        next(step["run"] for step in steps if step["name"] == "Build with Docker")
    )
    assert '"$REGISTRY_HOSTNAME"/"$ICR_NAMESPACE"/"$IMAGE_NAME":"$IMAGE_TAG"' in (
        next(step["run"] for step in steps if step["name"] == "Push the image to ICR")
    )
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n'
        'if [ "$1" = "run" ]; then exit "$RUN_STATUS"; fi\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    curl = tmp_path / "curl"
    curl.write_text(
        '#!/bin/sh\nprintf "curl %s\\n" "$*" >> "$CALL_LOG"\n'
        'exit "$HEALTH_STATUS"\n', encoding="utf-8",
    )
    curl.chmod(0o755)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep.chmod(0o755)
    calls = tmp_path / "calls"
    result = subprocess.run(
        ["bash", "-c", smoke],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "REGISTRY_HOSTNAME": "registry.example",
            "ICR_NAMESPACE": "fixture",
            "IMAGE_NAME": "service",
            "IMAGE_TAG": "tested",
            "GITHUB_SHA": "fixture",
            "RUN_STATUS": str(run_status),
            "HEALTH_STATUS": str(health_status),
            "CALL_LOG": str(calls),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == (run_status == health_status == 0)
    recorded = calls.read_text(encoding="utf-8")
    assert "run --detach --name " + container in recorded
    if workflow_name == "ibm":
        assert "registry.example/fixture/service:tested" in recorded
    else:
        assert "morskamary-container-smoke:fixture" in recorded
    assert f"rm -f {container}" in recorded
    if run_status == 0:
        assert "curl --fail --silent --show-error --max-time 2 " in recorded
        if health_status:
            assert recorded.index(f"logs {container}") < recorded.index(f"rm -f {container}")


def test_ci_runs_compose_integration_explicitly() -> None:
    workflow = _load_workflows()["ci"]
    steps = workflow["jobs"]["test-suite"]["steps"]
    step = next(step for step in steps if step.get("name") == "Test Compose manifest integration")
    assert step["if"] == "matrix.python-version == '3.11'"
    assert step["env"]["RUN_COMPOSE_INTEGRATION"] == "true"
    assert "docker pull python:3.12" in step["run"]
    assert "tests/test_container_server.py::test_compose_manifest_excludes_untracked_files" in step["run"]


# ---------------------------------------------------------------------------
# Test 2 — jobs with provider secrets declare live-research environment
# ---------------------------------------------------------------------------


def test_provider_secret_jobs_declare_live_research_environment() -> None:
    """Every job that exposes Elsevier/Scopus/WoS/SciVal/Microsoft provider
    secrets in its ``env`` block must declare ``environment: live-research``
    so that a reviewer must approve secret exposure.
    """
    violations: List[str] = []
    workflows = _load_workflows()

    for wf_stem, wf in workflows.items():
        for job_id, job in (wf.get("jobs") or {}).items():
            if not _job_references_provider_secrets(job):
                continue
            env_decl = job.get("environment")
            # environment may be a string or a dict with a ``name`` key.
            if isinstance(env_decl, dict):
                env_name = env_decl.get("name", "")
            else:
                env_name = env_decl or ""
            if env_name != "live-research":
                violations.append(
                    f"{wf_stem}.yml / job:{job_id} "
                    f"— references provider secrets but environment is {env_name!r}"
                )

    assert not violations, (
        "Jobs that reference provider secrets without 'environment: live-research':\n"
        + "\n".join(f"  {v}" for v in violations)
    )


# ---------------------------------------------------------------------------
# Test 3 — only allowlisted jobs receive write permissions
# ---------------------------------------------------------------------------


def test_only_allowlisted_jobs_have_write_permissions() -> None:
    """Only explicitly allowlisted jobs may declare ``contents: write`` or
    ``pull-requests: write`` at the job level.  All other jobs must operate
    with read-only or no elevated permissions.
    """
    violations: List[str] = []
    workflows = _load_workflows()

    for wf_stem, wf in workflows.items():
        allowed_jobs = ALLOWED_WRITE_JOBS.get(wf_stem, set())
        for job_id, job in (wf.get("jobs") or {}).items():
            perms = _effective_write_permissions(wf, job)
            for perm_key in ("contents", "pull-requests"):
                if perms.get(perm_key) == "write" and job_id not in allowed_jobs:
                    violations.append(
                        f"{wf_stem}.yml / job:{job_id} "
                        f"— {perm_key}: write not in allowlist"
                    )

    assert not violations, (
        "Jobs with unexpected write permissions (update ALLOWED_WRITE_JOBS if intentional):\n"
        + "\n".join(f"  {v}" for v in violations)
    )


# ---------------------------------------------------------------------------
# Research API smoke: offline mode must never contact provider endpoints
# ---------------------------------------------------------------------------


def test_research_api_smoke_defaults_to_no_provider_requests() -> None:
    """A false/omitted live flag must never reach provider health probes.

    This is a negative regression for the historical unconditional
    "Provider health preflight" step, which called HTTP with live_api_tests=false.
    """
    workflow = _load_workflows()["research-api-smoke"]
    job = workflow["jobs"]["research-api-smoke"]
    steps = job["steps"]
    network_steps = [
        step for step in steps
        if "check_research_api_health.py" in str(step.get("run", ""))
        or "smoke_scientific_bridge.py --live-if-secrets-present" in str(
            step.get("run", "")
        )
    ]
    assert network_steps, "Live mode must keep explicit health checks"
    assert all(
        step.get("if") == "github.event.inputs.live_api_tests == 'true'"
        for step in network_steps
    ), "Every provider-contacting step must require opt-in live_api_tests=true"

    offline = next(
        step for step in steps if step.get("name") == "Offline smoke test"
    )
    assert "smoke_scientific_bridge.py --offline" in offline["run"]
    assert not offline.get("if"), "Offline fixture regression must always run"

    offline_validator = next(
        step for step in steps
        if step.get("name") == "Validate research source outputs (offline)"
    )
    assert offline_validator.get("if") == (
        "github.event.inputs.live_api_tests != 'true'"
    )
    assert "--require-health" not in offline_validator["run"]
    assert "check_research_api_health.py" not in offline_validator["run"]

    live_validator = next(
        step for step in steps
        if step.get("name") == "Validate research source outputs (live)"
    )
    assert live_validator.get("if") == (
        "github.event.inputs.live_api_tests == 'true'"
    )
    assert "--require-health" in live_validator["run"]


def test_research_api_smoke_only_releases_secrets_to_opted_in_mode() -> None:
    """Protect all configured secret values from the default offline job."""
    job = _load_workflows()["research-api-smoke"]["jobs"]["research-api-smoke"]
    assert job["environment"] == "live-research"
    for key in (
        "CROSSREF_MAILTO", "ELSEVIER_API_KEY", "SCOPUS_API_KEY",
        "OPENALEX_API_KEY", "WOS_API_KEY", "SCIVAL_API_KEY",
        "MICROSOFT_TENANT_ID", "MICROSOFT_CLIENT_ID",
        "MICROSOFT_CLIENT_SECRET",
    ):
        value = job["env"].get(key, "")
        assert "github.event.inputs.live_api_tests == 'true'" in value
        assert "secrets." + key in value
        assert "|| ''" in value


def test_research_api_smoke_drops_stale_health_before_any_validation() -> None:
    """Offline artifact uploads must not inherit historic provider HTTP 200 results."""
    job = _load_workflows()["research-api-smoke"]["jobs"]["research-api-smoke"]
    steps = job["steps"]
    names = [step.get("name") for step in steps]
    clean = "Clear committed provider-health snapshot"
    assert names.count(clean) == 1
    clear_step = steps[names.index(clean)]
    assert "rm -f outputs/research_api_health.json" in clear_step["run"]
    assert not clear_step.get("if"), "Both offline and live modes need clean health state"
    for later in (
        "Provider configuration audit",
        "Offline smoke test",
        "Live smoke test",
        "Validate research source outputs (offline)",
        "Validate research source outputs (live)",
        "Upload sanitized research API reports",
    ):
        assert names.index(clean) < names.index(later), later


# ---------------------------------------------------------------------------
# Research Pipeline: dispatch must not trigger provider smoke by default
# ---------------------------------------------------------------------------


def test_research_pipeline_live_search_requires_explicit_authorization() -> None:
    """A manual quality run must never silently perform provider HTTP probes."""
    wf = _load_workflows()["research-pipeline"]
    triggers = wf.get("on", wf.get(True))  # PyYAML 1.1 can parse 'on' as True.
    inputs = triggers["workflow_dispatch"]["inputs"]
    live_input = inputs["live_api_tests"]
    assert str(live_input["default"]).lower() == "false"
    assert set(live_input["options"]) == {"false", "true"}
    assert inputs["live_run_authorization"]["default"] == ""

    authorization_job = wf["jobs"]["authorize-live-provider-smoke"]
    assert authorization_job["if"] == "github.event_name == 'workflow_dispatch'"
    assert authorization_job["env"] == {
        "LIVE_API_TESTS": "${{ inputs.live_api_tests }}",
        "LIVE_RUN_AUTHORIZATION": "${{ inputs.live_run_authorization }}",
        "DISPATCH_REF": "${{ github.ref }}",
    }
    assert "secrets." not in str(authorization_job)
    assert "environment" not in authorization_job

    job = wf["jobs"]["live-search-smoke"]
    assert job["needs"] == [
        "quality-and-tests",
        "authorize-live-provider-smoke",
    ]
    assert (
        job["if"]
        == "${{ needs.authorize-live-provider-smoke.outputs.authorized == 'true' }}"
    )
    assert job["environment"] == "live-research"
    steps = job["steps"]
    assert any(
        "check_research_api_health.py" in str(step.get("run", ""))
        for step in steps
    )
    assert job["env"]["LIVE_RESEARCH_API_TESTS"] == "true"


@pytest.mark.parametrize(
    ("live_api_tests", "authorization", "dispatch_ref", "expected"),
    [
        ("true", "AUTHORIZE_LIVE_PROVIDER_CALLS", "refs/heads/main", "true"),
        ("false", "AUTHORIZE_LIVE_PROVIDER_CALLS", "refs/heads/main", "false"),
        ("TRUE", "AUTHORIZE_LIVE_PROVIDER_CALLS", "refs/heads/main", "false"),
        ("true", "", "refs/heads/main", "false"),
        ("true", "authorize_live_provider_calls", "refs/heads/main", "false"),
        ("true", "AUTHORIZE_LIVE_PROVIDER_CALLS", "refs/heads/MAIN", "false"),
        ("true", "AUTHORIZE_LIVE_PROVIDER_CALLS", "refs/heads/other", "false"),
    ],
)
def test_research_pipeline_authorization_is_case_sensitive(
    tmp_path: Path,
    live_api_tests: str,
    authorization: str,
    dispatch_ref: str,
    expected: str,
) -> None:
    wf = _load_workflows()["research-pipeline"]
    authorization_job = wf["jobs"]["authorize-live-provider-smoke"]
    step = authorization_job["steps"][0]
    output_file = tmp_path / "github-output"
    env = os.environ.copy()
    env.update(
        {
            "LIVE_API_TESTS": live_api_tests,
            "LIVE_RUN_AUTHORIZATION": authorization,
            "DISPATCH_REF": dispatch_ref,
            "GITHUB_OUTPUT": str(output_file),
        }
    )

    subprocess.run(["bash", "-c", step["run"]], check=True, env=env)

    assert (
        output_file.read_text(encoding="utf-8").strip() == f"authorized={expected}"
    )


def test_research_api_smoke_freeze_only_blocks_live_mode() -> None:
    job = _load_workflows()["research-api-smoke"]["jobs"]["research-api-smoke"]
    steps = job["steps"]
    names = [step.get("name") for step in steps]
    clear_name = "Clear committed provider-health snapshot"
    freeze_name = "Enforce MOR-25 G2 shared-ledger freeze"
    clear = steps[names.index(clear_name)]
    freeze = steps[names.index(freeze_name)]
    assert names.index(clear_name) < names.index(freeze_name)
    assert not clear.get("if")
    assert "rm -f outputs/research_api_health.json" in clear["run"]
    assert freeze.get("if") == "github.event.inputs.live_api_tests == 'true'"


def test_live_readiness_runbook_preserves_current_full_live_freeze(
    tmp_path: Path,
) -> None:
    workflow_data = _load_workflows()["full-live-analysis"]
    triggers = workflow_data.get("on", workflow_data.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    dispatch_inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(dispatch_inputs) == {
        "execution_mode",
        "live_run_authorization",
        "providers",
        "acquisition_id",
        "budget_id",
        "logical_pages",
        "rows_per_page",
        "require_valid_credentials",
        "upload_debug_artifact",
    }
    assert dispatch_inputs["execution_mode"]["default"] == "hardening_dry_run"

    steps = workflow_data["jobs"]["live-analysis"]["steps"]
    freeze_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Enforce MOR-25 G2 shared-ledger freeze"
    )
    health_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Provider health preflight"
    )
    freeze_step = steps[freeze_index]
    assert freeze_index < health_index
    assert "if" not in steps[health_index]
    assert "if" not in freeze_step
    assert not freeze_step.get("continue-on-error", False)
    for execution_mode in (
        "exploratory_live",
        "controlled_replication",
        "publication_candidate",
    ):
        freeze_result = subprocess.run(
            ["bash", "-c", freeze_step["run"]],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "EXECUTION_MODE": execution_mode,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert freeze_result.returncode != 0

    novelty_index = next(
        index for index, step in enumerate(steps)
        if step.get("name") == "Evaluate live novelty gates"
    )
    archive_index = next(
        index for index, step in enumerate(steps)
        if step.get("name") == "Archive immutable current-run outputs"
    )
    novelty_step = steps[novelty_index]
    assert novelty_index < archive_index
    assert "--strict" in novelty_step["run"]
    assert "if" not in novelty_step
    assert not novelty_step.get("continue-on-error", False)
    assert "if" not in steps[archive_index]

    stub = 'python() { printf "%s\\n" "$@" > "$ARG_LOG"; return "$STUB_EXIT"; }\n'
    arg_log = tmp_path / "novelty-args.txt"
    for execution_mode in (
        "exploratory_live",
        "controlled_replication",
        "publication_candidate",
    ):
        for stub_exit in (0, 23):
            arg_log.unlink(missing_ok=True)
            result = subprocess.run(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c",
                 stub + novelty_step["run"]],
                cwd=tmp_path,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "EXECUTION_MODE": execution_mode,
                    "ARG_LOG": str(arg_log),
                    "STUB_EXIT": str(stub_exit),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            assert arg_log.is_file()
            args = arg_log.read_text(encoding="utf-8").splitlines()
            assert args[0] == "scripts/compute_live_novelty_metrics.py"
            assert "--strict" in args
            assert ("--allow-minimum-provider-contribution" in args) == (
                execution_mode == "exploratory_live"
            )
            assert result.returncode == stub_exit

    doc_path = WORKFLOWS_DIR.parents[1] / "docs" / "COPILOT_CLOUD_AGENT_SETUP.md"
    doc = doc_path.read_text(encoding="utf-8")
    normalized_doc = " ".join(doc.split())
    credentials = normalized_doc.split("## Secrets and variables", 1)[1].split(
        "## Actions and branch protection", 1
    )[0]
    assert "`OPENALEX_API_KEY`" in credentials
    assert "`LIVE_ATTEMPT_LEDGER_RUNTIME_DSN` (database credential)" in credentials

    gate = normalized_doc.split("### 7. Controlled live validation gate", 1)[1].split(
        "### 8. Publication-path gate", 1
    )[0]
    assert "Do not dispatch a general live run" in gate
    assert "unconditionally before" in gate
    assert "administrator" in gate
    assert "fresh passing hosted MOR-26 acceptance evidence" in gate
    assert "exact `github.sha` that the full-live workflow will dispatch" in gate
    assert "open PR head (`candidate_sha`)" in gate
    assert "`live-analysis` runs from `main`" in gate
    assert "keep the G2 freeze in place and do not authorize live dispatch" in gate
    assert "evidence for an older or different SHA is not evidence" in gate
    assert (
        "independently reviews" in gate
        and "artifact and request before approving the" in gate
    )
    assert "no input for a prior archive or a fixed analysis timestamp" in gate
    assert "both new DOI and semantic new signal counts are zero" in gate
    assert "before immutable archival" in gate
    assert "separately reviewed handoff and comparison path" in gate
    assert "Dispatch Run 1" not in gate
    publication = normalized_doc.split("### 8. Publication-path gate", 1)[1].split(
        "### 9.", 1
    )[0]
    publication_gate = next(
        step for step in steps
        if step.get("name") == "Enforce live-run and publication freeze gates"
    )
    assert "if" not in publication_gate
    assert not publication_gate.get("continue-on-error", False)
    assert publication_gate["env"]["ALLOW_PUBLICATION_RELEASES"] == (
        "${{ vars.ALLOW_PUBLICATION_RELEASES }}"
    )
    for setting, allowed in (("", False), ("false", False), ("true", True)):
        result = subprocess.run(
            ["bash", "-c", publication_gate["run"]],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "EXECUTION_MODE": "publication_candidate",
                "LIVE_RUN_AUTHORIZATION": "AUTHORIZE_LIVE_PROVIDER_CALLS",
                "ALLOW_PUBLICATION_RELEASES": setting,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode == 0) is allowed
    assert "`ALLOW_PUBLICATION_RELEASES` unset or `false`" in publication
    assert "does not lift the unconditional MOR-25 G2 freeze" in publication
    assert "not scheduled" in publication
    assert "does not provide the old" in publication


def test_loopback_redirect_cannot_escape_test_network_guard() -> None:
    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "https://example.com/escaped")
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/redirect",
                timeout=2,
            )
        assert exc.value.code == 302
    finally:
        server.shutdown()
        thread.join(timeout=2)
