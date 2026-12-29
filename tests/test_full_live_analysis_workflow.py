"""Contract tests for the protected full-live workflow."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
from pathlib import Path

import yaml

from scripts.live_preflight_manifest import create_manifest

WORKFLOW = Path(".github/workflows/full-live-analysis.yml")


def _text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _run_block_text() -> str:
    blocks: list[str] = []
    in_run = False
    run_indent = 0
    for line in _text().splitlines():
        if re.match(r"\s+run:\s*[|>][+-]?\s*$", line):
            in_run = True
            run_indent = len(line) - len(line.lstrip())
            continue
        if in_run:
            indent = len(line) - len(line.lstrip())
            if line.strip() and indent <= run_indent:
                in_run = False
            else:
                blocks.append(line)
    return "\n".join(blocks)


def test_curated_release_upload_includes_publication_readiness() -> None:
    text = _text()
    upload_block = text[text.index("Upload curated release") :]
    assert "reports/publication_readiness.json" in upload_block


def test_full_live_is_manual_and_defaults_to_no_provider_calls() -> None:
    text = _text()
    workflow = yaml.safe_load(text)
    assert "workflow_dispatch" in workflow[True]
    assert "schedule:" not in text
    assert "default: hardening_dry_run" in text
    assert "if: inputs.execution_mode == 'hardening_dry_run'" in text
    assert "github.ref == 'refs/heads/main'" in workflow["jobs"]["live-preflight"]["if"]
    assert "github.ref == 'refs/heads/main'" in workflow["jobs"]["live-analysis"]["if"]
    assert workflow["jobs"]["live-analysis"]["needs"] == "live-preflight"


def test_live_calls_require_exact_authorization_and_protected_environment() -> None:
    text = _text()
    assert "environment: live-research" in text
    assert "AUTHORIZE_LIVE_PROVIDER_CALLS" in text
    assert "Live provider calls are frozen" in text
    assert "ALLOW_PUBLICATION_RELEASES" in text
    assert "publication_candidate" in text


def test_reviewer_protected_decision_ledger_reaches_cumulative_builder() -> None:
    """Protected decisions must be usable without exposing their JSON content."""
    text = _text()
    build_block = text[
        text.index("Build cumulative database and provisional Layers 4-5") : text.index(
            "Build and conditionally consume validated H2 supply map"
        )
    ]
    assert (
        "VALIDATION_DECISION_LEDGER_JSON: "
        "${{ secrets.VALIDATION_DECISION_LEDGER_JSON }}"
    ) in text
    assert "LEDGER_PATH=\"$RUNNER_TEMP/validation-decision-ledger.json\"" in build_block
    assert "umask 077" in build_block
    assert "printf '%s' \"$VALIDATION_DECISION_LEDGER_JSON\"" in build_block
    assert "--validation-decision-ledger \"$LEDGER_PATH\"" in build_block
    assert "echo \"$VALIDATION_DECISION_LEDGER_JSON\"" not in build_block


def test_workflow_uses_explicit_page_contract_and_budget() -> None:
    text = _text()
    assert "logical_pages:" in text
    assert "rows_per_page:" in text
    assert "MAX_RESULTS_PER_QUERY" in text
    assert "api_budget_plan.json" in text
    plan = Path("scripts/prepare_live_acquisition_plan.py").read_text(encoding="utf-8")
    assert '"abort_on_budget_exceeded": True' in plan


def test_acquisition_plan_is_validated_before_provider_calls() -> None:
    steps = yaml.safe_load(_text())["jobs"]["live-analysis"]["steps"]
    names = [step.get("name") for step in steps]
    ordered = (
        "Enforce MOR-25 G2 shared-ledger freeze",
        "Project and validate authoritative live query protocol",
        "Validate and materialize acquisition plan",
        "Verify the plan against the preflight manifest",
        "Initialize physical HTTP-attempt budget and ledger",
        "Provider health preflight",
        "Export live research records",
    )
    assert all(names.count(name) == 1 for name in ordered)
    positions = [names.index(name) for name in ordered]
    assert positions == sorted(positions)
    assert "scripts/prepare_live_acquisition_plan.py" in steps[positions[2]]["run"]


def test_staged_preflight_verifies_downloaded_and_regenerated_plan_bytes(tmp_path: Path) -> None:
    bundle = tmp_path / "preflight-bundle"
    output = tmp_path / "outputs/governance"
    bundle.mkdir()
    output.mkdir(parents=True)
    reviewed = bundle / "api_budget_plan.json"
    generated = output / "api_budget_plan.json"
    original = b'{"providers": ["openalex"], "queries": 1}\n'
    reviewed.write_bytes(original)
    generated.write_bytes(original)
    args = argparse.Namespace(
        commit_sha="a" * 40, run_id="123", run_attempt="1",
        execution_mode="controlled_replication", acquisition_id="acquisition",
        budget_id="budget", providers="openalex", logical_pages="1",
        rows_per_page="5", require_valid_credentials="true",
    )
    digest = create_manifest(
        Path("preflight-bundle/api_budget_plan.json"),
        Path("preflight-bundle/live_preflight_manifest.json"), args, tmp_path,
    )
    workflow = yaml.safe_load(_text())
    step = next(
        step for step in workflow["jobs"]["live-analysis"]["steps"]
        if step.get("name") == "Verify the plan against the preflight manifest"
    )
    env = {
        **os.environ, "PYTHONPATH": str(Path.cwd()),
        "PREFLIGHT_COMMIT_SHA": args.commit_sha, "PREFLIGHT_RUN_ID": args.run_id,
        "PREFLIGHT_RUN_ATTEMPT": args.run_attempt, "PREFLIGHT_MANIFEST_SHA256": digest,
        "EXECUTION_MODE": args.execution_mode, "MOR25_ACQUISITION_ID": args.acquisition_id,
        "MOR25_BUDGET_ID": args.budget_id, "REQUESTED_PROVIDERS": args.providers,
        "LOGICAL_PAGES": args.logical_pages, "ROWS_PER_PAGE": args.rows_per_page,
        "REQUIRE_VALID_CREDENTIALS": args.require_valid_credentials,
    }

    def run_step() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", step["run"]], cwd=tmp_path, env=env,
            text=True, capture_output=True, check=False,
        )

    assert run_step().returncode == 0
    reviewed.write_bytes(original + b" ")
    result = run_step()
    assert result.returncode != 0
    assert result.stdout == "[ERROR] preflight manifest invalid stage=bundle\n"
    generated.write_bytes(original + b" ")
    assert run_step().returncode != 0
    reviewed.write_bytes(original)
    result = run_step()
    assert result.returncode != 0
    assert result.stdout == "[ERROR] preflight manifest invalid stage=execution_plan\n"
    generated.write_bytes(original)
    reviewed.unlink()
    reviewed.symlink_to(generated)
    assert run_step().returncode != 0
    reviewed.unlink()
    reviewed.write_bytes(original)
    generated.unlink()
    generated.symlink_to(reviewed)
    assert run_step().returncode != 0


def test_failed_pre_acquisition_run_cannot_upload_stale_evidence() -> None:
    text = _text()
    clear = text.index("Clear stale committed run directories for current run ID")
    plan = text.index("Validate and materialize acquisition plan")
    assert clear < plan
    assert "rm -f outputs/research_sources/query_execution_log.csv" in text
    assert "rm -f outputs/cumulative_database/novelty_gate_report.json" in text
    for upload in ("Upload curated release", "Upload short-retention debug files"):
        block = text[text.index(f"- name: {upload}") :]
        assert "if: success()" in block.split("uses:", 1)[0]


def test_current_run_audit_upload_requires_successful_archival() -> None:
    text = _text()
    archive_pos = text.index("- name: Archive immutable current-run outputs")
    upload_pos = text.index("- name: Upload current-run audit")
    assert archive_pos < upload_pos
    archive_header = text[archive_pos:upload_pos].split("run:", 1)[0]
    assert "id: archive_current_run" in archive_header
    audit_block = text[text.index("- name: Upload current-run audit") :]
    assert (
        "if: success() && steps.archive_current_run.outcome == 'success'"
        in audit_block.split("uses:", 1)[0]
    )


def test_h2_map_is_built_then_consumed_only_when_validated() -> None:
    text = _text()
    map_pos = text.index("Build and conditionally consume validated H2 supply map")
    map_arg_pos = text.index("--validated-supply-map", map_pos)
    sensitivity_pos = text.index("Build fail-closed provider sensitivity diagnostics")
    assert map_pos < map_arg_pos < sensitivity_pos
    assert 'if [ "$HAS_SUPPLY" = "true" ]' in text


def test_current_run_is_archived_before_cross_run_stability() -> None:
    text = _text()
    archive_pos = text.index("Archive immutable current-run outputs")
    validate_pos = text.index("validate_run_archive_integrity.py", archive_pos)
    stability_pos = text.index("Build cross-run stability outside immutable archives")
    report_path_pos = text.index(
        "outputs/cross_run_reports/run_stability_report.json",
        stability_pos,
    )
    assert archive_pos < validate_pos < stability_pos < report_path_pos


def test_cross_run_report_is_not_archived_as_current_run_payload() -> None:
    text = _text()
    archive_block = text[
        text.index("Archive immutable current-run outputs") : text.index(
            "Build cross-run stability outside immutable archives"
        )
    ]
    assert "run_stability_report.json" not in archive_block


def test_artifacts_are_tiered_and_do_not_repeat_outputs_root() -> None:
    text = _text()
    assert "name: morskamary-release-" in text
    assert "name: morskamary-run-audit-" in text
    assert "name: morskamary-debug-" in text
    assert "\n            outputs/\n" not in text
    assert "outputs/run_archive/\n" not in text
    assert "retention-days: 7" in text


def test_github_context_is_passed_through_env_before_shell_use() -> None:
    text = _text()
    run_text = _run_block_text()
    assert "GH_CONTEXT_RUN_ID: ${{ github.run_id }}" in text
    assert "GH_CONTEXT_RUN_ATTEMPT: ${{ github.run_attempt }}" in text
    assert "GH_CONTEXT_SHA: ${{ github.sha }}" in text
    assert "${{ github." not in run_text


def test_uploaded_artifacts_exclude_raw_api_payloads() -> None:
    text = _text()
    assert "!outputs/release_packages/**/raw_api_payloads/**" in text
    assert "!outputs/run_archive/**/raw_api_payloads/**" in text
    assert "!outputs/live_runs/**/raw_api_payloads/**" in text
    assert "!outputs/research_sources/raw_api_payloads/**" in text
    assert "!outputs/cumulative_database/**/raw_api_payloads/**" in text


def test_automatic_output_publication_is_removed() -> None:
    text = _text()
    assert "commit-outputs:" not in text
    assert "gh pr create" not in text
    assert "LIVE_OUTPUTS_AUTOCOMMIT" not in text
    assert '"automatic_publication_performed": False' in text


def test_exploratory_provider_relaxation_does_not_apply_to_replication() -> None:
    text = _text()
    gate_block = text[
        text.index("Evaluate live novelty gates") : text.index(
            "Archive immutable current-run outputs"
        )
    ]
    assert 'if [ "$EXECUTION_MODE" = "exploratory_live" ]' in gate_block
    assert "--allow-minimum-provider-contribution" in gate_block


def test_stability_thresholds_are_explicit_in_workflow() -> None:
    """Workflow must pass saturation thresholds explicitly so default drift cannot
    silently change the published method."""
    text = _text()
    stability_block = text[
        text.index("Build cross-run stability outside immutable archives") : text.index(
            "Build reports and curated release package"
        )
    ]
    assert "--jaccard-threshold 0.90" in stability_block
    assert "--new-doi-threshold 0.05" in stability_block
    assert "--axis-stability-threshold 0.95" in stability_block


def test_budget_ceiling_enforcement_step_exists_after_acquisition() -> None:
    """The workflow must enforce the logical-request ceiling immediately after
    acquisition and before source validation or downstream analysis."""
    text = _text()

    export_pos = text.index("Export live research records")
    budget_pos = text.index("Enforce post-acquisition logical-request budget ceiling")
    validate_pos = text.index("Validate live research source outputs")

    assert export_pos < budget_pos < validate_pos, (
        "budget ceiling enforcement must occur after acquisition and before validation"
    )


def test_budget_step_invokes_check_budget_ceiling_script() -> None:
    """The budget enforcement step must invoke scripts/check_budget_ceiling.py
    (the deterministic offline-testable validator) rather than inline Python."""
    text = _text()
    budget_block = text[
        text.index("Enforce post-acquisition logical-request budget ceiling") : text.index(
            "Validate live research source outputs"
        )
    ]
    assert "scripts/check_budget_ceiling.py" in budget_block, (
        "budget step must call python scripts/check_budget_ceiling.py"
    )


def test_check_budget_ceiling_script_contains_fail_closed_contracts() -> None:
    """The deterministic budget ceiling validator must enforce all required contracts:
    api_budget_plan.json, query_execution_log.csv, maximum_total_logical_requests,
    logical_pages_attempted, and sys.exit on any violation."""
    script = Path("scripts/check_budget_ceiling.py").read_text(encoding="utf-8")
    assert "api_budget_plan.json" in script
    assert "query_execution_log.csv" in script
    assert "maximum_total_logical_requests" in script
    assert "logical_pages_attempted" in script
    assert "sys.exit" in script


def test_check_budget_ceiling_script_rejects_bool_ceiling() -> None:
    """The validator must reject boolean maximum_total_logical_requests."""
    script = Path("scripts/check_budget_ceiling.py").read_text(encoding="utf-8")
    assert "bool" in script, (
        "validator must explicitly check for and reject boolean ceiling values"
    )


def test_check_budget_ceiling_script_requires_header_column() -> None:
    """The validator must explicitly verify logical_pages_attempted is in CSV fieldnames."""
    script = Path("scripts/check_budget_ceiling.py").read_text(encoding="utf-8")
    assert "fieldnames" in script, (
        "validator must check CSV fieldnames to ensure the required column is present"
    )


def test_no_github_expression_in_shell_run_blocks() -> None:
    """No ${{ github.* }} expression must appear in any run: shell body."""
    run_text = _run_block_text()
    assert "${{ github." not in run_text, (
        "github.* values must be passed through env:, not interpolated in shell"
    )


def test_live_requests_and_audit_share_protected_postgres_ledger() -> None:
    import yaml

    jobs = yaml.safe_load(_text())["jobs"]
    job = jobs["live-analysis"]
    assert job["env"]["ATTEMPT_LEDGER_BACKEND"] == "postgres"
    steps = {step.get("name"): step for step in job["steps"]}
    for name in (
        "Initialize physical HTTP-attempt budget and ledger",
        "Provider health preflight",
        "Export live research records",
        "Write sanitized physical HTTP-attempt audit",
    ):
        step = steps[name]
        assert step["env"]["ATTEMPT_LEDGER_DSN"] == (
            "${{ secrets.LIVE_ATTEMPT_LEDGER_RUNTIME_DSN }}"
        )
        assert "--ledger " not in step["run"]
    assert steps["Initialize physical HTTP-attempt budget and ledger"]["id"] == "init_budget"
    assert steps["Write sanitized physical HTTP-attempt audit"]["if"] == (
        "always() && steps.init_budget.outcome == 'success'"
    )


def test_checkout_state_audit_is_cleared_before_python_setup() -> None:
    text = _text()
    clear = text.index("Clear checkout-state audit evidence before tool setup")
    setup = text.index("Set up Python", clear)
    install = text.index("Install dependencies", setup)
    assert clear < setup < install
    block = text[clear:setup]
    for path in (
        "outputs/research_api_health.json",
        "outputs/research_sources/query_execution_log.csv",
        "outputs/research_sources/query_protocol_constraints.json",
        "outputs/cumulative_database/novelty_gate_report.json",
        "outputs/cumulative_database/provider_sensitivity_analysis.json",
        "outputs/cumulative_database/validated_credential_supply_audit.json",
        "outputs/governance/physical_attempt_budget.json",
        "outputs/governance/physical_attempt_audit.json",
    ):
        assert f"rm -f {path}" in block


def test_provider_sensitivity_uses_authoritative_protocol() -> None:
    text = _text()
    start = text.index("Build fail-closed provider sensitivity diagnostics")
    end = text.index("Evaluate live novelty gates", start)
    block = text[start:end]
    assert "--protocol-path config/live_query_protocol.yml" in block


def test_live_job_clears_checkout_state_audits_immediately_after_checkout() -> None:
    text = _text()
    live = text[text.index("  live-analysis:"):]
    checkout = live.index("- name: Checkout")
    clear = live.index("- name: Clear checkout-state audit evidence before tool setup")
    setup = live.index("- name: Set up Python")
    assert checkout < clear < setup
    assert live[checkout:clear].count("- name:") == 1
    block = live[clear:setup]
    for path in (
        "outputs/research_api_health.json",
        "outputs/research_sources/query_execution_log.csv",
        "outputs/research_sources/query_protocol_constraints.json",
        "outputs/cumulative_database/novelty_gate_report.json",
        "outputs/cumulative_database/provider_sensitivity_analysis.json",
        "outputs/cumulative_database/validated_credential_supply_audit.json",
    ):
        assert path in block
