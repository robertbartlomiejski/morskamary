from __future__ import annotations

import configparser
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

WORKFLOW_TEXT = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
).read_text(encoding="utf-8")
BLANK_WORKFLOW_TEXT = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "blank.yml"
).read_text(encoding="utf-8")
FULL_ANALYSIS_WORKFLOW_TEXT = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "full-analysis.yml"
).read_text(encoding="utf-8")
FULL_ANALYSIS_WORKFLOW = yaml.safe_load(FULL_ANALYSIS_WORKFLOW_TEXT)
CI_WORKFLOW = yaml.safe_load(WORKFLOW_TEXT)
STATIC_MODE_PATTERN = re.compile(r"--analysis-input-mode\s+['\"]?static\b")


def _static_recovery_scope_errors(workflow: dict[str, Any]) -> tuple[int, list[str]]:
    job = workflow["jobs"]["run-analysis"]
    job_env = job.get("env", {})
    invocation_count = 0
    errors = []

    for step in job["steps"]:
        step_invocation_count = len(
            STATIC_MODE_PATTERN.findall(step.get("run", ""))
        )
        if step_invocation_count == 0:
            continue
        invocation_count += step_invocation_count
        effective_env = {**job_env, **step.get("env", {})}
        if effective_env.get("ALLOW_STATIC_RECOVERY_MODE") != "true":
            errors.append(step["name"])
            continue
        if not effective_env.get("STATIC_RECOVERY_REASON"):
            errors.append(step["name"])

    return invocation_count, errors


def test_quick_mode_gate_validates_run_archive_integrity() -> None:
    assert "Validate archived run integrity (if archive exists)" in WORKFLOW_TEXT
    assert (
        "python scripts/validate_run_archive_integrity.py --archive-root outputs/run_archive"
        in WORKFLOW_TEXT
    )


def test_blank_workflow_installs_and_runs_flake8_via_python_module() -> None:
    assert "name: Install flake8" in BLANK_WORKFLOW_TEXT
    assert "python -m pip install flake8" in BLANK_WORKFLOW_TEXT
    assert "python -m flake8 src/ tests/" in BLANK_WORKFLOW_TEXT


def test_ci_static_quality_job_runs_module_based_flake8_and_mypy() -> None:
    assert "static-quality:" in WORKFLOW_TEXT
    assert 'python-version: "3.10"' in WORKFLOW_TEXT
    assert "python -m flake8 src scripts tests run_full_analysis.py main.py" in WORKFLOW_TEXT
    assert 'python -m flake8 $(git ls-files "*.py")' not in WORKFLOW_TEXT
    assert "python -m mypy src scripts run_full_analysis.py main.py" in WORKFLOW_TEXT


def test_ci_retains_coverage_xml_independently_of_codecov() -> None:
    steps = CI_WORKFLOW["jobs"]["test-suite"]["steps"]
    test_step = next(step for step in steps if step["name"] == "Run test suite")
    assert "--cov-report=xml" in test_step["run"]
    artifact = next(
        step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    validation = next(step for step in steps if step["name"] == "Validate coverage paths")
    codecov = next(
        step for step in steps if step.get("uses", "").startswith("codecov/codecov-action@")
    )
    assert steps.index(test_step) < steps.index(validation) < steps.index(artifact)
    assert steps.index(artifact) < steps.index(codecov)
    assert validation["if"] == "matrix.python-version == '3.11'"
    assert artifact["if"] == "matrix.python-version == '3.11'"
    assert artifact["with"]["path"] == "coverage.xml"
    assert artifact["with"]["if-no-files-found"] == "error"
    assert artifact["with"]["name"] == (
        "coverage-python-3.11-${{ github.sha }}-"
        "${{ github.run_id }}-${{ github.run_attempt }}"
    )


def test_coverage_config_scopes_relative_paths_to_source_and_scripts() -> None:
    config = configparser.ConfigParser()
    config.read(Path(__file__).resolve().parents[1] / ".coveragerc")

    assert config.getboolean("run", "relative_files")
    assert [
        path.strip()
        for path in config.get("run", "source").splitlines()
        if path.strip()
    ] == ["src", "scripts"]


@pytest.mark.parametrize(
    ("source", "filename", "expected"),
    [
        ("src", "module.py", 0),
        ("", "src/module.py", 0),
        ("src", None, 1),
        ("src", "", 1),
        ("/home/runner/work", "module.py", 1),
        ("src", "/home/runner/work/module.py", 1),
        (r"C:\runner\work", "module.py", 1),
        ("src", r"C:\runner\work\module.py", 1),
        ("C:src", "module.py", 1),
        ("src", "C:src/module.py", 1),
        (r"\\server\share", "module.py", 1),
        ("src", r"\\server\share\module.py", 1),
        ("../src", "module.py", 1),
        ("src", "../module.py", 1),
        (r"src\..\sources", "module.py", 1),
        ("src", r"sources\..\module.py", 1),
    ],
)
def test_ci_coverage_path_validation(
    tmp_path: Path, source: str, filename: str | None, expected: int
) -> None:
    root = ET.Element("coverage")
    ET.SubElement(ET.SubElement(root, "sources"), "source").text = source
    if filename is None:
        ET.SubElement(root, "class")
    else:
        ET.SubElement(root, "class", filename=filename)
    ET.ElementTree(root).write(tmp_path / "coverage.xml", encoding="utf-8")
    steps = CI_WORKFLOW["jobs"]["test-suite"]["steps"]
    validation = next(step for step in steps if step["name"] == "Validate coverage paths")
    completed = subprocess.run(
        ["bash", "-e", "-c", validation["run"]], cwd=tmp_path, capture_output=True
    )
    assert completed.returncode == expected


def test_ci_coverage_path_validation_rejects_empty_or_malformed_reports(
    tmp_path: Path,
) -> None:
    steps = CI_WORKFLOW["jobs"]["test-suite"]["steps"]
    validation = next(step for step in steps if step["name"] == "Validate coverage paths")

    (tmp_path / "coverage.xml").write_text("<coverage />", encoding="utf-8")
    empty_report = subprocess.run(
        ["bash", "-e", "-c", validation["run"]], cwd=tmp_path, capture_output=True
    )
    assert empty_report.returncode != 0

    (tmp_path / "coverage.xml").write_text("<coverage>", encoding="utf-8")
    malformed_report = subprocess.run(
        ["bash", "-e", "-c", validation["run"]], cwd=tmp_path, capture_output=True
    )
    assert malformed_report.returncode != 0


def test_black_dependency_scopes_require_patched_version() -> None:
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    dev_extra = re.search(r"(?ms)^dev = \[\n(.*?)^\]", pyproject)
    assert dev_extra is not None
    dev_black = re.search(r'^\s*"black>=([0-9.]+)"', dev_extra.group(1), re.M)
    assert dev_black is not None
    requirements = (root / "requirements.txt").read_text(encoding="utf-8")
    pinned_black = re.search(r"^black==([0-9.]+)$", requirements, re.M)
    assert pinned_black is not None
    for version in (dev_black.group(1), pinned_black.group(1)):
        assert tuple(map(int, version.split("."))) >= (26, 10, 1)


def test_pytest_dependency_scopes_are_aligned() -> None:
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    dev_extra = re.search(r"(?ms)^dev = \[\n(.*?)^\]", pyproject)
    assert dev_extra is not None
    dev_pytest = re.search(r'^\s*"pytest>=([0-9.]+)"', dev_extra.group(1), re.M)
    assert dev_pytest is not None
    requirements = (root / "requirements.txt").read_text(encoding="utf-8")
    pinned_pytest = re.search(r"^pytest==([0-9.]+)$", requirements, re.M)
    assert pinned_pytest is not None
    assert pinned_pytest.group(1) == dev_pytest.group(1)
    assert tuple(map(int, pinned_pytest.group(1).split("."))) >= (9, 2, 0)


def test_full_analysis_workflow_uses_explicit_static_recovery_mode() -> None:
    job = FULL_ANALYSIS_WORKFLOW["jobs"]["run-analysis"]
    job_env = job["env"]
    static_invocation_count, scope_errors = _static_recovery_scope_errors(
        FULL_ANALYSIS_WORKFLOW
    )

    assert job_env["ALLOW_STATIC_RECOVERY_MODE"] == "true"
    assert (
        job_env["STATIC_RECOVERY_REASON"] == "Full Analysis CI reproducibility check"
    )
    assert static_invocation_count > 0
    assert scope_errors == []
    assert '--baseline-root "$STATIC_COMPARE_ROOT"' in FULL_ANALYSIS_WORKFLOW_TEXT


def test_static_recovery_env_from_an_earlier_step_does_not_cover_later_steps() -> None:
    workflow = {
        "jobs": {
            "run-analysis": {
                "steps": [
                    {
                        "name": "First static invocation",
                        "env": {
                            "ALLOW_STATIC_RECOVERY_MODE": "true",
                            "STATIC_RECOVERY_REASON": "Regression fixture",
                        },
                        "run": "python run_full_analysis.py --analysis-input-mode static",
                    },
                    {
                        "name": "Second static invocation",
                        "run": "python run_full_analysis.py --analysis-input-mode static",
                    },
                ]
            }
        }
    }

    invocation_count, scope_errors = _static_recovery_scope_errors(workflow)

    assert invocation_count == 2
    assert scope_errors == ["Second static invocation"]


def test_full_analysis_clean_tree_blocks_stale_outputs_before_determinism() -> None:
    job = FULL_ANALYSIS_WORKFLOW["jobs"]["run-analysis"]
    steps = job["steps"]
    step_names = [step.get("name") for step in steps]
    snapshot_index = step_names.index(
        "Snapshot committed outputs and detect their analysis mode"
    )
    regeneration_index = step_names.index(
        "Regenerate outputs in the committed analysis mode"
    )
    freshness_index = step_names.index("Check committed outputs are fresh")
    determinism_index = step_names.index(
        "Check static outputs are reproducible in isolation"
    )

    assert snapshot_index < regeneration_index < freshness_index < determinism_index
    snapshot_step = steps[snapshot_index]
    assert snapshot_step["id"] == "committed-outputs"
    assert 'static|live-enriched)' in snapshot_step["run"]
    snapshot_script = snapshot_step["run"]
    assert (
        snapshot_step["env"]["RETAINED_INPUT_ROOT"]
        == "${{ runner.temp }}/full-analysis-retained-inputs"
    )
    assert '"research_sources/live_records_triangulated.json"' in snapshot_script
    assert 'cp -R outputs/. "$COMMITTED_COMPARE_ROOT/"' not in snapshot_script
    for generated_path in (
        "competences_full_database.json",
        "credentials_database.json",
        "credentials_dynamic_database.json",
        "credentials_generation_rationale.json",
        "credentials_matrix.html",
        "cumulative_qmbd_records.json",
        "gap_priority_ranking.csv",
        "gaps_by_sector.html",
        "gaps_by_sector_axis.csv",
        "gaps_detailed.json",
        "gaps_summary.csv",
        "literature_integration.html",
        "report_index.html",
        "sector_dictionaries",
        "sector_pathways.json",
        "sector_qmbd_learning_pathways.json",
    ):
        assert f'"{generated_path}"' in snapshot_script

    regeneration_step = steps[regeneration_index]
    assert (
        '${{ steps.committed-outputs.outputs.analysis_mode }}'
        in regeneration_step["run"]
    )
    cleanup_index = snapshot_script.index("rm -rf outputs")
    restore_index = snapshot_script.index(
        'cp "$RETAINED_INPUT_ROOT/$retained_path" "outputs/$retained_path"'
    )
    assert cleanup_index < restore_index
    assert 'cp -R "$COMMITTED_COMPARE_ROOT/." outputs/' not in snapshot_script

    freshness_step = steps[freshness_index]
    assert '--baseline-root "$COMMITTED_COMPARE_ROOT"' in freshness_step["run"]
    assert (
        freshness_step["env"]["COMMITTED_COMPARE_ROOT"]
        == "${{ runner.temp }}/full-analysis-committed"
    )

    stage_index = step_names.index("Stage first static run for failure diagnostics")
    stage = steps[stage_index]
    assert stage["name"] == "Stage first static run for failure diagnostics"
    assert "failure()" in stage["if"]
    assert "steps.committed-outputs.outcome == 'success'" in stage["if"]
    assert (
        stage["env"]["STATIC_COMPARE_ROOT"]
        == "${{ runner.temp }}/full-analysis-static-baseline"
    )
    assert '! -d "$STATIC_COMPARE_ROOT"' in stage["run"]
    assert "exit 0" in stage["run"]
    assert "run_archive" not in stage["run"]

    upload = steps[stage_index + 1]
    assert "static-baseline-diagnostics/" in upload["with"]["path"]
    assert upload["uses"] == "actions/upload-artifact@v4"
    assert "failure()" in upload["if"]
    assert "github.event_name == 'pull_request'" in upload["if"]
    assert "steps.committed-outputs.outcome == 'success'" in upload["if"]
    assert step_names[determinism_index + 1].startswith("Restore committed-mode")

    determinism_step = steps[determinism_index]
    determinism_script = determinism_step["run"]
    static_run = "python run_full_analysis.py --analysis-input-mode static"
    assert determinism_script.count(static_run) == 2
    assert (
        determinism_step["env"]["STATIC_INPUT_ROOT"]
        == "${{ runner.temp }}/full-analysis-static-input"
    )
    snapshot_input = 'cp -R outputs/. "$STATIC_INPUT_ROOT/"'
    restore_input = 'cp -R "$STATIC_INPUT_ROOT/." outputs/'
    first_run_index = determinism_script.index(static_run)
    baseline_index = determinism_script.index(
        'cp -R outputs/. "$STATIC_COMPARE_ROOT/"'
    )
    restore_index = determinism_script.index(restore_input)
    second_run_index = determinism_script.index(static_run, first_run_index + 1)
    assert determinism_script.index(snapshot_input) < first_run_index
    assert first_run_index < baseline_index < restore_index < second_run_index
    assert "rm -rf outputs" in determinism_script[baseline_index:restore_index]
    assert '--baseline-root "$STATIC_COMPARE_ROOT"' in determinism_script


@pytest.mark.parametrize(
    "failed_step",
    [
        "Regenerate outputs in the committed analysis mode",
        "Check committed outputs are fresh",
        "Check static outputs are reproducible in isolation",
        "Restore committed-mode output snapshot after reproducibility check",
        "Verify restored outputs match committed-mode snapshot exactly",
        "Restore retained cumulative database for final audit and upload",
        "Validate retained cumulative database for final audit",
    ],
)
def test_full_analysis_failure_capture_remains_reachable_after_validation(
    failed_step: str,
) -> None:
    """A failure must precede the sole diagnostic upload, including late audits."""
    steps = FULL_ANALYSIS_WORKFLOW["jobs"]["run-analysis"]["steps"]
    names = [step.get("name") for step in steps]
    stage_index = names.index("Stage first static run for failure diagnostics")
    captures = [
        (index, step)
        for index, step in enumerate(steps)
        if step.get("with", {}).get("name", "").startswith("regenerated-outputs-")
    ]
    assert len(captures) == 1, "One upload avoids same-name artifact collisions"
    capture_index, capture = captures[0]
    assert names.index(failed_step) < stage_index < capture_index
    for step in (steps[stage_index], capture):
        assert "failure()" in step["if"]
        assert "github.event_name == 'pull_request'" in step["if"]
        assert "steps.committed-outputs.outcome == 'success'" in step["if"]
    # Default-success restoration steps cannot erase an earlier failed run.
    for step in steps[names.index(failed_step) + 1:stage_index]:
        assert "if" not in step


@pytest.mark.parametrize("baseline_present", [False, True])
def test_full_analysis_diagnostic_staging_preserves_only_generated_whitelist(
    tmp_path: Path, baseline_present: bool,
) -> None:
    """Execute the staging shell for earlier failure and available-baseline paths."""
    steps = FULL_ANALYSIS_WORKFLOW["jobs"]["run-analysis"]["steps"]
    stage = next(
        step for step in steps
        if step.get("name") == "Stage first static run for failure diagnostics"
    )
    capture = next(
        step for step in steps
        if step.get("with", {}).get("name", "").startswith("regenerated-outputs-")
    )
    baseline = tmp_path / "baseline"
    expected: set[str] = set()
    if baseline_present:
        for pattern in capture["with"]["path"].splitlines():
            if not pattern.startswith("outputs/"):
                continue
            relative = pattern.removeprefix("outputs/").replace("*", "fixture")
            if relative.endswith("/"):
                relative += "fixture.json"
            target = baseline / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("generated fixture", encoding="utf-8")
            expected.add(relative)
        for relative in (
            "research_sources/retained_payload.json",
            "cumulative_database/evidence_records.jsonl",
            "run_archive/retained.json",
        ):
            target = baseline / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("excluded retained fixture", encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", stage["run"]], cwd=tmp_path,
        env={"PATH": os.defpath, "STATIC_COMPARE_ROOT": str(baseline)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    diagnostic_root = tmp_path / "static-baseline-diagnostics"
    actual = {
        str(path.relative_to(diagnostic_root))
        for path in diagnostic_root.rglob("*") if path.is_file()
    }
    assert actual == expected
    if not baseline_present:
        assert "No first static run baseline; earlier failure" in result.stdout


def test_ci_workflow_revalidates_tracked_protocol_projection_outputs() -> None:
    job = CI_WORKFLOW["jobs"]["governance-and-repro"]
    projection_step = next(
        step
        for step in job["steps"]
        if step.get("name") == "Verify authoritative protocol projection is committed and in sync"
    )
    run_script = projection_step["run"]

    assert (
        "python scripts/export_live_query_protocol_projection.py" in run_script
    )
    for artifact in (
        "outputs/research_sources/research_queries_from_protocol.yml",
        "outputs/research_sources/research_queries_from_protocol_summary.json",
        "outputs/research_sources/query_protocol_constraints.json",
    ):
        assert run_script.count(artifact) >= 2
    tracked_check_index = run_script.index("git ls-files --error-unmatch --")
    diff_check_index = run_script.index("git diff --exit-code --")
    assert tracked_check_index < diff_check_index
    assert '"${projection_paths[@]}"' in run_script
    assert "git diff --exit-code --" in run_script


def test_full_analysis_exports_retained_db_before_semantic_validation() -> None:
    job = FULL_ANALYSIS_WORKFLOW["jobs"]["run-analysis"]
    steps = job["steps"]
    step_names = [step.get("name") for step in steps]
    snapshot_index = step_names.index(
        "Snapshot committed outputs and detect their analysis mode"
    )
    propagation_index = step_names.index(
        "Verify retained cumulative database path propagation"
    )
    validation_index = step_names.index("Validate generated output semantics")
    assert snapshot_index < propagation_index < validation_index

    snapshot_script = steps[snapshot_index]["run"]
    assert (
        'echo "MORSKAMARY_CUMULATIVE_DATABASE_DIR=$retained_cumulative_database_dir" '
        '>> "$GITHUB_ENV"'
    ) in snapshot_script

    validate_step = steps[validation_index]
    assert (
        validate_step["env"]["MORSKAMARY_CUMULATIVE_DATABASE_DIR"]
        == "${{ env.MORSKAMARY_CUMULATIVE_DATABASE_DIR }}"
    )


def test_full_analysis_compares_snapshot_before_retained_db_final_audit_and_upload() -> None:
    job = FULL_ANALYSIS_WORKFLOW["jobs"]["run-analysis"]
    steps = job["steps"]
    step_names = [step.get("name") for step in steps]
    restore_snapshot_index = step_names.index(
        "Restore committed-mode output snapshot after reproducibility check"
    )
    exact_comparison_index = step_names.index(
        "Verify restored outputs match committed-mode snapshot exactly"
    )
    restore_database_index = step_names.index(
        "Restore retained cumulative database for final audit and upload"
    )
    final_audit_index = step_names.index(
        "Validate retained cumulative database for final audit"
    )
    upload_index = step_names.index("Upload analysis outputs")

    restore_snapshot_step = steps[restore_snapshot_index]
    assert (
        restore_snapshot_step["env"]["STATIC_INPUT_ROOT"]
        == "${{ runner.temp }}/full-analysis-static-input"
    )
    assert "cumulative_database" not in restore_snapshot_step["run"]

    comparison_step = steps[exact_comparison_index]
    assert '--baseline-root "$COMMITTED_COMPARE_ROOT"' in comparison_step["run"]

    restore_database_step = steps[restore_database_index]
    assert (
        restore_database_step["env"]["RETAINED_INPUT_ROOT"]
        == "${{ runner.temp }}/full-analysis-retained-inputs"
    )
    restore_script = restore_database_step["run"]
    assert 'if [[ ! -d "$RETAINED_INPUT_ROOT/cumulative_database" ]]; then' in restore_script
    assert 'cp -R "$RETAINED_INPUT_ROOT/cumulative_database" outputs/cumulative_database' in restore_script

    final_audit_step = steps[final_audit_index]
    assert (
        final_audit_step["env"]["MORSKAMARY_CUMULATIVE_DATABASE_DIR"]
        == "outputs/cumulative_database"
    )
    assert final_audit_step["run"] == "python scripts/validate_generated_outputs.py"
    assert (
        restore_snapshot_index
        < exact_comparison_index
        < restore_database_index
        < final_audit_index
        < upload_index
    )


def test_ci_changelog_guard_step_fetches_non_shallow_base_history() -> None:
    job = CI_WORKFLOW["jobs"]["governance-and-repro"]
    changelog_step = next(
        step
        for step in job["steps"]
        if step.get("name")
        == "Enforce CHANGELOG update on PRs that change tracked artifacts (lightweight rule)"
    )
    run_script = changelog_step["run"]
    assert "git fetch --no-tags --prune --unshallow origin || true" in run_script
    assert 'git fetch --no-tags --prune origin "$base_ref"' in run_script
    assert '--depth=1' not in run_script
