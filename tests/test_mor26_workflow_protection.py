"""Discover credential jobs and exercise the real workflow failure aggregators.

This contract covers administrative cache scope, the named environment and known
acceptance credential names.
It does not prove that no secret has been copied under an unknown alias.
"""
import copy
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
CONTROLLER = ".github/workflows/mor26-runner-acceptance.yml"
CANARY = ".github/workflows/mor26-gate-canary.yml"
AUDIT = ".github/workflows/mor26-environment-audit.yml"
ENVIRONMENT = "mor26-acceptance"
CREDENTIALS = ("MOR26_ACCEPTANCE_AUTH_DSN", "MOR26_ACCEPTANCE_RUNTIME_DSN")
REQUIRED_GUARDS = {
    "github.event_name == 'workflow_dispatch'",
    "github.repository == 'robertbartlomiejski/morskamary'",
    "github.ref == 'refs/heads/main'",
    "github.actor == 'robertbartlomiejski'",
    "github.triggering_actor == 'robertbartlomiejski'",
    "github.run_attempt == '1'",
}


def load_workflows():
    return {
        path.relative_to(ROOT).as_posix(): yaml.safe_load(path.read_text(encoding="utf-8"))
        for suffix in ("*.yml", "*.yaml")
        for path in (ROOT / ".github/workflows").glob(suffix)
    }


def _mentions_credentials(value):
    return any(name in json.dumps(value) for name in CREDENTIALS)


def _environment(job):
    value = job.get("environment")
    return value.get("name") if isinstance(value, dict) else value


def protected_jobs(workflows):
    """Include new names, mapped environments, aliases and global DSN inheritance."""
    for path, workflow in workflows.items():
        for name, job in workflow.get("jobs", {}).items():
            if (_environment(job) == ENVIRONMENT or _mentions_credentials(job)
                    or _mentions_credentials(workflow.get("env", {}))):
                yield path, name, job


def _clauses(expression):
    if not isinstance(expression, str) or "||" in expression:
        return set()
    text = " ".join(expression.split()).removeprefix("${{").removesuffix("}}")
    return {part.strip() for part in text.split("&&")}


def protection_errors(workflows):
    errors = []
    # Cache tokens have capabilities independent of GITHUB_TOKEN permissions.
    # Apply this to all jobs, including those without an environment or DSN.
    for path in (CONTROLLER, CANARY, AUDIT):
        workflow = workflows.get(path, {})
        if workflow.get("cache-mode") != "none":
            errors.append(f"{path}: workflow cache access must be explicitly disabled")
        for name, job in workflow.get("jobs", {}).items():
            if job.get("cache-mode", "none") != "none":
                errors.append(f"{path}:{name}: job cannot widen cache access")
    for path, name, job in protected_jobs(workflows):
        workflow = workflows[path]
        prefix = f"{path}:{name}"

        def require(value, message):
            if not value:
                errors.append(f"{prefix}: {message}")

        require(path in (CONTROLLER, CANARY), "unexpected protected workflow")
        trigger = workflow.get("on", workflow.get(True, {}))
        require(isinstance(trigger, dict) and set(trigger) == {"workflow_dispatch"}, "dispatch only")
        require(_environment(job) == ENVIRONMENT, "fixed native environment required")
        expected_permissions = {"contents": "read", "actions": "read"}
        if path == CONTROLLER:
            expected_permissions["pull-requests"] = "read"
        require(workflow.get("permissions") == expected_permissions, "minimal workflow permissions")
        permissions = job.get("permissions", expected_permissions)
        require(isinstance(permissions, dict) and all(
            key in expected_permissions and value == "read" for key, value in permissions.items()
        ), "minimal job permissions")
        require(job.get("runs-on") == "ubuntu-latest", "independent hosted runner required")
        require(not _mentions_credentials(workflow.get("env", {})), "no workflow DSN")
        require(not _mentions_credentials(job.get("env", {})), "no job DSN")
        require(not _mentions_credentials(job.get("outputs", {})), "no secret outputs")
        require("secrets" not in job and "uses" not in job, "no inherited credentials")
        require("candidate" not in job.get("env", {}).get("PYTHONPATH", ""), "no candidate import before guard")
        require("preflight" in job.get("needs", []), "direct preflight dependency")
        clauses = _clauses(job.get("if"))
        require(REQUIRED_GUARDS | {"needs.preflight.result == 'success'"} <= clauses,
                "fresh trusted dispatch guards")
        if path == CONTROLLER:
            require("vars.MOR26_ACCEPTANCE_ENABLED == 'true'" in clauses, "operational acceptance switch")

        steps = job.get("steps", [])
        require(bool(steps), "protected job steps required")
        gates = [(index, step) for index, step in enumerate(steps) if step.get("id") == "approval"]
        require(len(gates) == 1, "one post-approval guard required")
        if len(gates) != 1 or not steps:
            continue
        gate_index, gate = gates[0]
        require(gate_index == 2, "only controller checkout and manifest download before guard")
        first = steps[0]
        require(first.get("uses", "").startswith("actions/checkout@"), "trusted checkout first")
        require(first.get("with") == {
            "ref": "${{ github.workflow_sha }}", "persist-credentials": False, "path": "controller",
        }, "immutable separate controller checkout")
        if len(steps) > 1:
            require(steps[1].get("uses", "").startswith("actions/download-artifact@"), "dispatch manifest download")
            require(steps[1].get("with") == {
                "name": "mor26-dispatch-manifest-${{ github.run_id }}-${{ github.run_attempt }}",
                "path": "${{ runner.temp }}/mor26-control",
            }, "manifest bound to this run and attempt")
        require("if" not in gate and not gate.get("continue-on-error"), "guard cannot be skipped or ignored")
        require(gate.get("env", {}).get("MANIFEST_SHA256") == "${{ needs.preflight.outputs.manifest_sha256 }}",
                "manifest hash from trusted preflight")
        mode = "acceptance" if path == CONTROLLER else "canary"
        command = gate.get("run", "")
        require(command.startswith("python3 controller/scripts/mor26_acceptance_guard.py "), "trusted guard entrypoint")
        for token in ("--phase approved", f"--mode {mode}", "--manifest-sha256", "--policy controller/config/"):
            require(token in command, f"guard must include {token}")
        if job.get("defaults", {}).get("run", {}).get("working-directory") == "candidate":
            require(gate.get("working-directory") == "${{ github.workspace }}", "guard working directory is trusted")
        seals = [(index, step) for index, step in enumerate(steps) if step.get("id") == "approval-evidence"]
        require(len(seals) == 1, "one immutable approval receipt artifact required")
        if len(seals) == 1:
            seal_index, seal = seals[0]
            require(seal_index == gate_index + 1, "seal receipt before candidate can modify it")
            require(seal.get("uses", "").startswith("actions/upload-artifact@"), "upload immutable receipt")
            require(seal.get("if") == "${{ always() }}", "retain failed guard evidence")
            require(not seal.get("continue-on-error"), "receipt upload cannot be ignored")
            require(seal.get("with", {}).get("overwrite", False) is False, "receipt artifact cannot be overwritten")
        candidates = [index for index, step in enumerate(steps)
                      if step.get("uses", "").startswith("actions/checkout@")
                      and step.get("with", {}).get("path") != "controller"]
        if path == CONTROLLER:
            require(candidates == [gate_index + 2], "one candidate checkout after sealed guard")
            for index in candidates:
                require(steps[index].get("with") == {
                    "ref": "${{ inputs.candidate_sha }}", "persist-credentials": False, "path": "candidate",
                }, "immutable separate candidate checkout")
        else:
            require(not candidates and not _mentions_credentials(job), "marker has no candidate or DSN")
        for index, step in enumerate(steps):
            uses = step.get("uses", "")
            require(not uses.startswith("actions/cache@"), "no shared credential-job cache")
            if uses:
                require(re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", uses), "actions pinned to immutable commits")
            if index > gate_index and not uses.startswith("actions/upload-artifact@"):
                require("if" not in step and not step.get("continue-on-error"), "candidate cannot bypass a failed guard")
            require("secrets." not in json.dumps({k: v for k, v in step.items() if k != "env"}),
                    "secret expressions must be step scoped")
            if _mentions_credentials(step.get("env", {})):
                require(path == CONTROLLER and index > gate_index, "DSN only after guard in controller")

    for path in (CONTROLLER, CANARY):
        if path not in workflows:
            errors.append(f"{path}: missing controller")
            continue
        preflight = workflows[path].get("jobs", {}).get("preflight", {})
        if not REQUIRED_GUARDS <= _clauses(preflight.get("if")):
            errors.append(f"{path}: preflight must check fresh trusted dispatch")
        if "environment" in preflight or _mentions_credentials(preflight):
            errors.append(f"{path}: preflight cannot receive acceptance credentials")

    verify = workflows.get(CONTROLLER, {}).get("jobs", {}).get("verify", {})
    fresh_receipt = PurePosixPath("mor26-trusted/verify.json")
    guard = next((step for step in verify.get("steps", []) if step.get("id") == "approval"), {})
    if '--output "mor26-trusted/verify.json"' not in guard.get("run", ""):
        errors.append(f"{CONTROLLER}: isolate fresh verifier receipt from downloaded artifacts")
    for step in verify.get("steps", []):
        if not step.get("uses", "").startswith("actions/download-artifact@"):
            continue
        destination = PurePosixPath(step.get("with", {}).get("path", "."))
        if (destination.is_absolute() or ".." in destination.parts
                or fresh_receipt.is_relative_to(destination)):
            errors.append(f"{CONTROLLER}: artifact download can overwrite trusted verifier receipt")
    return errors


def test_repository_discovers_and_protects_every_acceptance_job():
    workflows = load_workflows()
    assert list(protected_jobs(workflows)), "No protected jobs were discovered"
    assert protection_errors(workflows) == []


@pytest.mark.parametrize("path", [CONTROLLER, CANARY, AUDIT])
@pytest.mark.parametrize("mode", [None, "read", "write", "write-only"])
def test_cache_contract_rejects_missing_or_widened_workflow_scope(path, mode):
    workflows = copy.deepcopy(load_workflows())
    if mode is None:
        del workflows[path]["cache-mode"]
    else:
        workflows[path]["cache-mode"] = mode
    assert f"{path}: workflow cache access must be explicitly disabled" in protection_errors(workflows)


@pytest.mark.parametrize("path", [CONTROLLER, CANARY, AUDIT])
@pytest.mark.parametrize("mode", [None, "read", "write", "write-only", "${{ inputs.cache_mode }}"])
def test_cache_contract_discovers_new_credential_free_job_overrides(path, mode):
    workflows = copy.deepcopy(load_workflows())
    workflows[path]["jobs"]["new-credential-free-job"] = {
        "runs-on": "ubuntu-latest", "cache-mode": mode, "steps": [{"run": "echo marker"}],
    }
    assert f"{path}:new-credential-free-job: job cannot widen cache access" in protection_errors(workflows)


def test_cache_contract_checks_existing_preapproval_controller_jobs():
    for name in ("route-audit", "outage-fail-closed"):
        workflows = copy.deepcopy(load_workflows())
        job = workflows[CONTROLLER]["jobs"][name]
        assert "environment" not in job and not _mentions_credentials(job)
        job["cache-mode"] = "write"
        assert f"{CONTROLLER}:{name}: job cannot widen cache access" in protection_errors(workflows)


def test_outage_fixture_imports_controller_on_fresh_runner(tmp_path):
    job = load_workflows()[CONTROLLER]["jobs"]["outage-fail-closed"]
    assert job["env"]["PYTHONPATH"] == "${{ github.workspace }}/controller"
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    command = [
        sys.executable, "-S", "scripts/mor26_runner_fixture.py", "--phase", "outage",
        "--acquisition-id", "mor26-test", "--head", "0" * 40, "--output", str(tmp_path / "outage.json"),
    ]
    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    evidence = json.loads((tmp_path / "outage.json").read_text(encoding="utf-8"))
    assert evidence["unavailable_store_denied"] is True
    assert evidence["fake_dispatches"] == 0


def test_preapproval_dispatch_checks_execute_only_trusted_controller():
    workflows = load_workflows()
    for name in ("route-audit", "outage-fail-closed"):
        job = workflows[CONTROLLER]["jobs"][name]
        assert job["env"]["MOR26_HEAD"] == "${{ github.workflow_sha }}"
        assert job["defaults"]["run"]["working-directory"] == "controller"
        checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
        assert checkout["with"] == {
            "ref": "${{ github.workflow_sha }}",
            "persist-credentials": False,
            "path": "controller",
        }
    candidate = workflows[".github/workflows/mor26-route-audit.yml"]
    for name in ("route-audit", "outage-fail-closed"):
        job = candidate["jobs"][name]
        assert job["env"]["MOR26_HEAD"] == "${{ github.event.pull_request.head.sha }}"


@pytest.mark.parametrize("mutation", [
    "extra_job", "mapped_extra_job", "extra_workflow", "global_alias", "job_alias", "no_environment",
    "no_preflight", "rerun_allowed", "guard_ignored", "candidate_install_before_guard", "mutable_candidate",
    "candidate_replaces_controller", "inherited_credentials", "writable_token", "failure_bypass",
    "delayed_receipt", "overwrite_receipt", "verifier_receipt_in_downloads", "download_to_trusted", "download_to_parent",
])
def test_workflow_contract_rejects_discriminating_mutations(mutation):
    workflows = copy.deepcopy(load_workflows())
    workflow = workflows[CONTROLLER]
    job = workflow["jobs"]["runner-a"]
    if mutation in ("extra_job", "mapped_extra_job"):
        workflow["jobs"]["unlisted-fifth-job"] = {
            "environment": {"name": ENVIRONMENT} if mutation == "mapped_extra_job" else ENVIRONMENT,
            "runs-on": "ubuntu-latest", "steps": [{"run": "echo unsafe"}],
        }
    elif mutation == "extra_workflow":
        workflows[".github/workflows/new-unreviewed.yml"] = copy.deepcopy(workflow)
    elif mutation == "global_alias":
        workflow["env"] = {"ALIAS": "${{ secrets.MOR26_ACCEPTANCE_RUNTIME_DSN }}"}
    elif mutation == "job_alias":
        job["env"]["ALIAS"] = "${{ secrets.MOR26_ACCEPTANCE_RUNTIME_DSN }}"
    elif mutation == "no_environment":
        del job["environment"]
    elif mutation == "no_preflight":
        job["needs"].remove("preflight")
    elif mutation == "rerun_allowed":
        job["if"] = job["if"].replace("github.run_attempt == '1'", "true")
    elif mutation == "guard_ignored":
        job["steps"][2]["continue-on-error"] = True
    elif mutation == "candidate_install_before_guard":
        job["steps"].insert(2, {"run": "python -m pip install ./candidate"})
    elif mutation == "mutable_candidate":
        job["steps"][4]["with"]["ref"] = "main"
    elif mutation == "candidate_replaces_controller":
        job["steps"][4]["with"]["path"] = "controller"
    elif mutation == "inherited_credentials":
        job["secrets"] = "inherit"
    elif mutation == "writable_token":
        job["permissions"] = {"contents": "write"}
    elif mutation == "delayed_receipt":
        job["steps"].append(job["steps"].pop(3))
    elif mutation == "overwrite_receipt":
        job["steps"][3]["with"]["overwrite"] = True
    elif mutation == "verifier_receipt_in_downloads":
        step = next(s for s in workflow["jobs"]["verify"]["steps"] if s.get("id") == "approval")
        step["run"] = step["run"].replace("mor26-trusted/verify.json", "mor26-gates/verify.json")
    elif mutation in ("download_to_trusted", "download_to_parent"):
        step = next(s for s in workflow["jobs"]["verify"]["steps"]
                    if s.get("uses", "").startswith("actions/download-artifact@"))
        step["with"]["path"] = "mor26-trusted" if mutation == "download_to_trusted" else "."
    else:
        job["steps"][4]["if"] = "${{ always() }}"
    assert protection_errors(workflows), mutation


def _run_status(path, job_name, changes=None):
    job = load_workflows()[path]["jobs"][job_name]
    step = job["steps"][0]
    env = {name: "success" for name in step.get("env", {})}
    env.update(GITHUB_RUN_ATTEMPT="1", ACCEPTANCE_ENABLED="true", TRUSTED_DISPATCH="true")
    env.update(changes or {})
    return subprocess.run(["bash", "-e", "-c", step["run"]], env={**os.environ, **env},
                          capture_output=True, text=True, timeout=5)


@pytest.mark.parametrize("field", [
    "PREFLIGHT_RESULT", "ROUTE_RESULT", "OUTAGE_RESULT", "RUNNER_A_RESULT", "RUNNER_B_RESULT",
    "RACE_RESULT", "PROVIDER_RESULT", "VERIFY_RESULT",
])
def test_actual_acceptance_aggregator_rejects_every_skipped_prerequisite(field):
    assert _run_status(CONTROLLER, "acceptance-status", {field: "skipped"}).returncode != 0


@pytest.mark.parametrize("result", ["failure", "cancelled", "neutral", "unknown"])
def test_actual_acceptance_aggregator_requires_explicit_success(result):
    assert _run_status(CONTROLLER, "acceptance-status", {"RUNNER_B_RESULT": result}).returncode != 0


@pytest.mark.parametrize("path,job", [(CONTROLLER, "acceptance-status"), (CANARY, "canary-status")])
def test_actual_aggregators_reject_partial_rerun_and_accept_complete_first_attempt(path, job):
    assert _run_status(path, job).returncode == 0
    assert _run_status(path, job, {"GITHUB_RUN_ATTEMPT": "2"}).returncode != 0


def test_marker_canary_and_daily_audit_do_not_execute_candidate_or_database_code():
    workflows = load_workflows()
    canary = workflows[CANARY]
    assert not _mentions_credentials(canary)
    for job in canary["jobs"].values():
        for step in job.get("steps", []):
            assert "pip install" not in step.get("run", "")
            assert "mor26_runner_fixture" not in step.get("run", "")
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["ref"] == "${{ github.workflow_sha }}"
    marker = next(step for step in canary["jobs"]["native-gate"]["steps"] if step.get("shell") == "python")
    assert "MOR26_NATIVE_GATE_OBSERVED" in marker["run"]
    assert '"shared_postgres_acceptance": "NOT_EXECUTED"' in marker["run"]
    assert _run_status(CANARY, "canary-status", {"MARKER_RESULT": "skipped"}).returncode != 0
    audit = workflows[AUDIT]
    assert audit.get("on", audit.get(True))["schedule"] == [{"cron": "17 5 * * *"}]
    assert audit["permissions"] == {"contents": "read", "actions": "read"}
    assert not _mentions_credentials(audit)
    for job in audit["jobs"].values():
        assert "environment" not in job
        assert job["steps"][-1]["if"] == "${{ always() }}"


def test_post_approval_failure_evidence_is_retained():
    workflow = load_workflows()[CONTROLLER]
    for _, _, job in protected_jobs({CONTROLLER: workflow}):
        seal = next(step for step in job["steps"] if step.get("id") == "approval-evidence")
        assert seal["if"] == "${{ always() }}"
        assert "mor26-guard-" in seal["with"]["path"]
    verify = workflow["jobs"]["verify"]
    assert verify["steps"][-1]["if"] == "${{ always() }}"
    assert "mor26-gates/" in verify["steps"][-1]["with"]["path"]
    assert "mor26-trusted/" in verify["steps"][-1]["with"]["path"]


def test_new_policy_guard_and_workflow_changes_trigger_credential_free_prerequisites():
    import fnmatch

    workflows = load_workflows()
    for path in (".github/workflows/mor26-route-audit.yml", ".github/workflows/mor25-pilot-rehearsal.yml"):
        workflow = workflows[path]
        patterns = workflow.get("on", workflow.get(True))["pull_request"]["paths"]
        for changed in ("config/mor26_environment_policy.json", "scripts/mor26_acceptance_guard.py",
                        "scripts/verify_mor26_environment_policy.py", "tests/test_mor26_workflow_protection.py",
                        CONTROLLER, CANARY, AUDIT):
            assert any(fnmatch.fnmatchcase(changed, pattern.replace("**/", ""))
                       or fnmatch.fnmatchcase(changed, pattern) for pattern in patterns), (path, changed)
