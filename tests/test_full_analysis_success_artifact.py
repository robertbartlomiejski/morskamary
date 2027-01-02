"""Offline regression tests for the successful Full Analysis artifact."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/full-analysis.yml"
DESTINATION = Path("diagnostics/first-static-run")
# Independent expected inventory, derived from the tracked generated-output tree.
EXPECTED = {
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
    "sector_pathways.json",
    "sector_qmbd_learning_pathways.json",
} | {
    f"sector_dictionaries/{sector}_tmbd_dictionary.json"
    for sector in (
        "blue_biotech", "coastal_tourism", "desalination", "infra_robotics",
        "living_res", "maritime_defence", "maritime_transport", "non_living_res",
        "port_activities", "r_i", "renewable_energy", "ship_repair",
    )
} | {
    f"performative_demand_cross_axis/{name}"
    for name in (
        "axis_screening_feature_shares.csv",
        "external_comparison_coastal_tourism_axis_realm_case.csv",
        "hypothesis_outcomes.json", "linked_evidence_sector_axis_lineage.csv",
        "package_manifest.json", "package_schema.json",
        "sector_axis_expected.csv", "sector_axis_observed.csv",
        "sector_axis_realm_screening.csv", "sector_axis_residuals.csv",
        "sector_axis_screening_features.csv", "sector_screening_profile.csv",
        "statistics_summary.json", "validity_threats.json", "value_labels.json",
    )
}


def _steps():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["run-analysis"]["steps"]


def _stage(steps):
    return next(s for s in steps if s.get("name") == "Stage static baseline for artifact upload")


def _run_stage(tmp_path, baseline):
    stage = _stage(_steps())
    return subprocess.run(
        ["bash", "-c", stage["run"]], cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "STATIC_COMPARE_ROOT": str(baseline)},
        capture_output=True, text=True, check=False,
    )


def _populate(root):
    for name in EXPECTED:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(name.encode("utf-8") + b"\x00\xff\n")


def test_success_artifact_contract():
    steps = _steps()
    stage = _stage(steps)
    upload = next(s for s in steps if s.get("name") == "Upload analysis outputs")
    audit = next(s for s in steps if s.get("name") == "Validate retained cumulative database for final audit")
    assert steps.index(audit) < steps.index(stage) == steps.index(upload) - 1
    # GitHub implicitly applies success() to both conditions (no status function).
    guard = (
        "github.event_name == 'workflow_dispatch' || "
        "(github.event_name == 'push' && github.ref == 'refs/heads/main')"
    )
    assert stage["if"] == upload["if"] == guard
    assert stage["env"]["STATIC_COMPARE_ROOT"] == "${{ runner.temp }}/full-analysis-static-baseline"
    assert upload["uses"] == "actions/upload-artifact@v4"
    assert upload["with"]["name"] == "Morskamary_QMBD_Audit_Run_${{ github.run_id }}"
    assert upload["with"]["retention-days"] == 30
    assert upload["with"]["path"].splitlines() == [
        "outputs/", "data/derived/", "diagnostics/first-static-run/",
    ]
    failure_uploads = [
        step for step in steps
        if step.get("with", {}).get("name", "").startswith("regenerated-outputs-")
    ]
    assert len(failure_uploads) <= 1
    for failure_upload in failure_uploads:
        assert failure_upload["with"]["retention-days"] == 1
        assert "failure()" in failure_upload["if"]
        assert "github.event_name == 'pull_request'" in failure_upload["if"]
        assert "diagnostics/first-static-run/" not in failure_upload["with"]["path"]


def test_success_stage_copies_exact_inventory_and_bytes(tmp_path):
    baseline = tmp_path / "baseline"
    _populate(baseline)
    for name in (
        "research_sources/live_records_triangulated.json",
        "cumulative_database/evidence_records.jsonl", "run_archive/retained.json",
        "manual_sources/private.csv", "release_packages/archive.zip",
        ".env", "research_api_health.json", "arbitrary.json",
        "sector_dictionaries/unapproved_tmbd_dictionary.json",
        "performative_demand_cross_axis/unapproved.json",
        "performative_demand_cross_axis/subdir/unapproved.csv",
    ):
        target = baseline / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("excluded synthetic fixture", encoding="utf-8")
    restored = tmp_path / "outputs/competences_full_database.json"
    restored.parent.mkdir()
    restored.write_bytes(b"committed-mode, not first-static")
    before = {p.relative_to(baseline): p.read_bytes() for p in baseline.rglob("*") if p.is_file()}
    result = _run_stage(tmp_path, baseline)
    assert result.returncode == 0, result.stderr
    target = tmp_path / DESTINATION
    actual = {p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()}
    assert len(EXPECTED) == 42
    assert actual == EXPECTED
    assert all((target / name).read_bytes() == (baseline / name).read_bytes() for name in EXPECTED)
    assert restored.read_bytes() == b"committed-mode, not first-static"
    assert before == {p.relative_to(baseline): p.read_bytes() for p in baseline.rglob("*") if p.is_file()}


@pytest.mark.parametrize("defect", ["missing-root", "missing-file", "file-symlink", "dir-symlink", "root-symlink"])
def test_success_stage_rejects_missing_or_unsafe_source(tmp_path, defect):
    baseline = tmp_path / "baseline"
    outside = tmp_path / "outside"
    outside.mkdir()
    if defect != "missing-root":
        _populate(baseline)
        candidate = baseline / "competences_full_database.json"
        if defect == "missing-file":
            candidate.unlink()
        elif defect == "file-symlink":
            candidate.unlink()
            (outside / "data.json").write_bytes(b"synthetic excluded data")
            candidate.symlink_to(outside / "data.json")
        elif defect == "dir-symlink":
            directory = baseline / "sector_dictionaries"
            directory.rename(outside / "sector_dictionaries")
            directory.symlink_to(outside / "sector_dictionaries", target_is_directory=True)
        elif defect == "root-symlink":
            baseline.rename(outside / "baseline")
            baseline.symlink_to(outside / "baseline", target_is_directory=True)
    result = _run_stage(tmp_path, baseline)
    assert result.returncode != 0
    assert not (tmp_path / DESTINATION).exists()


@pytest.mark.parametrize("defect", ["existing", "parent-symlink", "destination-symlink"])
def test_success_stage_rejects_unsafe_destination(tmp_path, defect):
    baseline = tmp_path / "baseline"
    _populate(baseline)
    outside = tmp_path / "outside"
    outside.mkdir()
    destination = tmp_path / DESTINATION
    if defect == "existing":
        destination.mkdir(parents=True)
        (destination / "stale.json").write_bytes(b"stale")
    elif defect == "parent-symlink":
        destination.parent.symlink_to(outside, target_is_directory=True)
    else:
        destination.parent.mkdir()
        destination.symlink_to(outside, target_is_directory=True)
    result = _run_stage(tmp_path, baseline)
    assert result.returncode != 0
    assert list(outside.iterdir()) == []
    if defect == "existing":
        assert list(destination.iterdir()) == [destination / "stale.json"]
        assert (destination / "stale.json").read_bytes() == b"stale"
