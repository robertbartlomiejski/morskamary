from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import textwrap
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator

from scripts.validate_abrp_gold_corpus import validate_file, validate_payload


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "schemas" / "abrp_gold_corpus.schema.json"
FIXTURES = ROOT / "tests" / "fixtures"


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _assert_semantic_errors(payload: dict, expected: list[str]) -> None:
    schema = _schema()
    assert list(Draft202012Validator(schema).iter_errors(payload)) == []
    assert validate_payload(payload, schema) == expected


def test_abrp_schema_is_valid_draft_2020_12() -> None:
    Draft202012Validator.check_schema(_schema())


def test_valid_phase_a_fixture_passes() -> None:
    assert validate_file(FIXTURES / "abrp_gold_corpus_valid_phase_a.json") == []


def test_no_exact_action_span_fails_closed() -> None:
    errors = validate_file(FIXTURES / "abrp_gold_corpus_invalid_no_action.json")
    assert errors
    assert any("action" in item.lower() for item in errors)


def test_span_offsets_must_match_exact_evidence_span() -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    payload["records"][0]["span_start"] = 1
    _assert_semantic_errors(
        payload,
        ["records[0]: exact_evidence_span does not match evidence_text offsets"],
    )


def test_integer_valued_float_offsets_are_checked(tmp_path: Path) -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    row = payload["records"][0]
    row["span_start"], row["span_end"] = 0.0, 92.0
    path = tmp_path / "float-offsets.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert validate_file(path) == []
    row["span_start"] = 1.0
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert validate_file(path) == [
        "records[0]: exact_evidence_span does not match evidence_text offsets"
    ]
    row["span_start"], row["span_end"] = 92.0, 92.0
    _assert_semantic_errors(payload, ["records[0]: invalid exact-span offsets"])
    row["span_start"], row["span_end"] = 0.0, 93.0
    _assert_semantic_errors(payload, ["records[0]: invalid exact-span offsets"])


def test_annotation_ids_must_be_unique() -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    payload["records"].append(json.loads(json.dumps(payload["records"][0])))
    _assert_semantic_errors(
        payload,
        ["records[1]: duplicate annotation_id 'ann-001'"],
    )


def test_gold_requires_adjudicated_corpus_and_agreed_or_resolved_status() -> None:
    source = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    source["annotation_phase"] = "ADJUDICATED"
    source["records"][0]["sector"] = "maritime_transport"
    source["records"][0]["axis_revealed_phase_B"] = True
    source["records"][0]["qmbd_axis_group"] = "MARITIME"
    source["records"][0]["qmbd_axis_code"] = "T"
    source["records"][0]["axis_fit"] = "fit"
    source["records"][0]["is_gold"] = True
    source["records"][0]["adjudication_status"] = "agreed"
    _assert_semantic_errors(
        source,
        ["records[0]: is_gold=true requires corpus_status=adjudicated_gold"],
    )

    source["corpus_status"] = "adjudicated_gold"
    source["records"][0]["adjudication_status"] = "pending"
    _assert_semantic_errors(
        source,
        ["records[0]: gold records require agreed/resolved adjudication"],
    )


def test_gold_requires_adjudicated_phase(tmp_path: Path) -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    payload["corpus_status"] = "adjudicated_gold"
    row = payload["records"][0]
    row["is_gold"] = True
    row["adjudication_status"] = "agreed"
    _assert_semantic_errors(
        payload,
        ["records[0]: gold records require annotation_phase=ADJUDICATED"],
    )

    payload["annotation_phase"] = "B_REVEALED"
    row["sector"] = "maritime_transport"
    row["axis_revealed_phase_B"] = True
    row["qmbd_axis_group"] = "MARITIME"
    row["qmbd_axis_code"] = "T"
    row["axis_fit"] = "fit"
    _assert_semantic_errors(
        payload,
        ["records[0]: gold records require annotation_phase=ADJUDICATED"],
    )

    payload["annotation_phase"] = "ADJUDICATED"
    path = tmp_path / "gold.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert validate_file(path) == []
    row["adjudication_status"] = "resolved"
    _assert_semantic_errors(payload, [])


def test_whitespace_only_action_span_fails_schema_validation() -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    payload["records"][0]["action_span"] = " "
    errors = list(Draft202012Validator(_schema()).iter_errors(payload))
    assert any(list(error.path)[-1] == "action_span" for error in errors)


def test_phase_a_rejects_axis_or_candidate_leakage() -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    row = payload["records"][0]
    row["sector"] = "maritime_transport"
    row["qmbd_axis_group"] = "MARITIME"
    row["qmbd_axis_code"] = "T"
    errors = validate_payload(payload, _schema())
    assert errors


def test_revealed_phases_require_axis_and_fit() -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    row = payload["records"][0]
    row["sector"] = "maritime_transport"
    row["axis_revealed_phase_B"] = True
    for phase in ("B_REVEALED", "ADJUDICATED"):
        payload["annotation_phase"] = phase
        _assert_semantic_errors(
            payload,
            [
                "records[0]: revealed phases require QMBD axis",
                "records[0]: revealed phases require axis_fit",
            ],
        )
        row["qmbd_axis_group"], row["qmbd_axis_code"] = "MARITIME", "T"
        _assert_semantic_errors(
            payload, ["records[0]: revealed phases require axis_fit"]
        )
        row["axis_fit"] = "fit"
        _assert_semantic_errors(payload, [])
        row["qmbd_axis_group"], row["qmbd_axis_code"], row["axis_fit"] = "", "", ""


def test_qmbd_axis_name_code_pair_is_coupled() -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    payload["annotation_phase"] = "B_REVEALED"
    row = payload["records"][0]
    row["sector"] = "maritime_transport"
    row["qmbd_axis_group"] = "MARINE"
    row["qmbd_axis_code"] = "H"
    row["axis_hidden_phase_A"] = True
    row["axis_revealed_phase_B"] = True
    row["axis_fit"] = "mismatch"
    row["candidate_capability"] = "inspect mooring equipment"
    row["canonicalization_level"] = "candidate"
    errors = validate_payload(payload, _schema())
    assert errors


def _pilot_v7_seed_manifest() -> dict:
    return json.loads(
        (
            ROOT
            / "docs"
            / "review_templates"
            / "abrp_pilot_v7_seed_manifest.json"
        ).read_text(encoding="utf-8")
    )


def test_pilot_v7_seed_manifest_binds_recovered_ids_without_gold_claims() -> None:
    payload = _pilot_v7_seed_manifest()
    assert payload["evidence_ids_status"] == "verified_attached_wip_inventory"
    assert payload["case_count"] == 24
    assert payload["is_gold"] is False
    assert payload["blinding_status"] == "not_blinded_retrospective"
    assert payload["review_status"] == "review_required"
    assert payload["eligible_for_analysis"] is False
    ids = payload["evidence_ids"]
    assert len(ids) == len(set(ids)) == payload["case_count"]
    # Pin the ordered IDs independently verified in the historical source blob.
    # This guard uses no network or access to private attachment files in CI.
    assert hashlib.sha256(("\n".join(ids) + "\n").encode()).hexdigest() == (
        "f84c0cb8e4d9696f9b4a2c941f1278c5f9a98868820c68c9ec956958bb35bd2c"
    )
    source = payload["source_inventory"]
    assert source["commit"] == "082b725e3f09fe69daea24cc327e4a47aeeb7ca6"
    assert source["path"] == "tests/fixtures/pilot_v7_phase_a_seed.csv"
    assert source["sha256"] == (
        "6efa48ad95f200d914d6e01542f28761dc407433d1d7923207613bfba31b2eed"
    )
    assert source["url"] == (
        "https://github.com/robertbartlomiejski/morskamary/blob/"
        + source["commit"] + "/" + source["path"]
    )
    assert payload["baseline_counts_basis"] == (
        "historical_MOR-15A_issue_specification_not_recomputed"
    )
    assert payload["phase_a_ratings_status"] == "not_available_in_attached_WIP_sources"
    assert sum(payload["baseline_counts"].values()) == 24


def test_pilot_v7_inventory_is_not_a_governed_abrp_corpus() -> None:
    errors = validate_payload(_pilot_v7_seed_manifest(), _schema())
    assert errors
    assert any("records" in error and "required property" in error for error in errors)


def test_legacy_qmbd_gold_schema_rejects_mismatched_or_incomplete_axis_pair() -> None:
    schema = json.loads(
        (ROOT / "schemas" / "qmbd_gold_review_set.schema.json").read_text(
            encoding="utf-8"
        )
    )
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    payload = [{
        "gold_set_version": "0.1.0",
        "review_case_id": "case-x",
        "evidence_scope": "sentence",
        "evidence_text": "example",
        "sector": "maritime_transport",
        "domain": "skills",
        "discipline": "sociology",
        "proposed_axis_group": "MARINE",
        "proposed_axis_code": "H",
        "uncertainty_typology": "ambiguous_context",
        "indicator_rule": "test",
        "review_status": "reviewed",
        "adjudication_note": ""
    }]
    assert list(validator.iter_errors(payload))
    payload[0].pop("proposed_axis_code")
    assert list(validator.iter_errors(payload))


def test_validated_capability_requires_all_minimum_abrp_components() -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    schema = _schema()
    assert validate_payload(payload, schema) == []
    components = (
        "actor_span", "actor", "action_span", "primary_action", "action_object_span",
        "action_object", "transformation_span", "transformation_driver",
        "affected_relation",
    )
    capability_condition = next(
        condition
        for condition in schema["$defs"]["record"]["allOf"]
        if condition.get("if", {}).get("required") == ["validated_human_capability"]
    )
    assert set(components).issubset(capability_condition["then"]["required"])
    for field in components:
        invalid_payload = json.loads(json.dumps(payload))
        invalid_payload["records"][0][field] = ""
        errors = list(Draft202012Validator(schema).iter_errors(invalid_payload))
        assert any(list(error.path)[-1] == field for error in errors), field
        del invalid_payload["records"][0][field]
        errors = list(Draft202012Validator(schema).iter_errors(invalid_payload))
        assert any(
            error.validator == "required" and field in error.validator_value
            for error in errors
        ), field


def test_validated_capability_rejects_whitespace_only_components() -> None:
    payload = json.loads(
        (FIXTURES / "abrp_gold_corpus_valid_phase_a.json").read_text(encoding="utf-8")
    )
    schema = _schema()
    assert validate_payload(payload, schema) == []
    row = payload["records"][0]
    for field in (
        "actor_span", "actor", "action_span", "primary_action", "action_object_span",
        "action_object", "transformation_span", "transformation_driver",
        "affected_relation",
    ):
        original = row[field]
        for value in (" ", "\t\n"):
            row[field] = value
            errors = list(Draft202012Validator(schema).iter_errors(payload))
            assert any(list(error.path)[-1] == field for error in errors), field
        row[field] = original


def test_legacy_qmbd_gold_schema_accepts_omitted_axis_pair() -> None:
    schema = json.loads(
        (ROOT / "schemas" / "qmbd_gold_review_set.schema.json").read_text(
            encoding="utf-8"
        )
    )
    validator = Draft202012Validator(schema)
    payload = [{
        "gold_set_version": "0.1.0",
        "review_case_id": "case-no-axis",
        "evidence_scope": "sentence",
        "evidence_text": "example",
        "sector": "maritime_transport",
        "domain": "skills",
        "discipline": "sociology",
        "uncertainty_typology": "boundary_threshold",
        "indicator_rule": "test",
        "review_status": "proposed",
        "adjudication_note": ""
    }]
    assert list(validator.iter_errors(payload)) == []


def test_governance_workflow_paginates_and_checks_renames() -> None:
    text = (
        ROOT / ".github" / "workflows" / "abrp-gold-corpus-governance.yml"
    ).read_text(encoding="utf-8")
    assert "pull_request_target:" in text
    assert "types: [opened, synchronize, reopened, ready_for_review]" in text
    assert "workflow_run:" in text
    assert 'workflows: ["ABRP Gold Corpus Review Signal"]' in text
    assert "github.event.workflow_run.event == 'pull_request_review'" in text
    assert "github.event.workflow_run.head_branch" in text
    assert "\n  pull_request_review:" not in text
    assert "def get_all(path):" in text
    assert "per_page=100&page={page}" in text
    assert "files = get_all" in text
    assert "reviews = get_all" in text
    assert 'previous_filename = row.get("previous_filename")' in text
    assert '"COMMENTED"' not in text.split("decision_states =", 1)[1].split("\n", 1)[0]
    assert '".github/workflows/abrp-gold-corpus-governance.yml"' in text
    assert '".github/workflows/abrp-gold-corpus-recovery.yml"' in text
    assert '".github/workflows/abrp-gold-corpus-review-signal.yml"' in text
    assert "statuses: write" in text
    assert 'status_context = "ABRP Gold Corpus Governance"' in text
    assert "statuses/{sha}" in text
    assert "WORKFLOW_RUN_PULL_REQUESTS" in text
    assert "related_pull_requests[0]" in text


def test_governance_startup_recovery_is_bounded_and_scoped() -> None:
    text = (
        ROOT / ".github" / "workflows" / "abrp-gold-corpus-recovery.yml"
    ).read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    events = workflow.get("on", workflow.get(True))
    job = workflow["jobs"]["retry-runner-startup"]
    assert events["workflow_run"]["workflows"] == ["ABRP Gold Corpus Governance"]
    assert events["workflow_run"]["types"] == ["completed"]
    assert re.sub(r"\s+", " ", job["if"]).strip() == (
        "github.event.workflow_run.name == 'ABRP Gold Corpus Governance' && "
        "github.event.workflow_run.path == "
        "'.github/workflows/abrp-gold-corpus-governance.yml' && "
        "github.event.workflow_run.repository.full_name == github.repository && "
        "github.event.workflow_run.conclusion == 'startup_failure' && "
        "github.event.workflow_run.run_attempt == 1"
    )
    assert job["permissions"] == {"actions": "write"}
    assert workflow["permissions"] == {}
    assert "group: abrp-governance-recovery-${{ github.event.workflow_run.id }}" in text
    assert "cancel-in-progress: false" in text
    assert "actions/runs/${RUN_ID}/rerun" in text


def _require_recovery_tools() -> None:
    missing = [tool for tool in ("bash", "jq") if not shutil.which(tool)]
    if missing:
        message = f"Recovery eligibility tests require: {', '.join(missing)}"
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail(message)
        pytest.skip(message)


@pytest.mark.parametrize("tool", ["bash", "jq"])
@pytest.mark.parametrize("ci", [False, True])
def test_recovery_tool_prerequisites(
    monkeypatch: pytest.MonkeyPatch, tool: str, ci: bool
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None if name == tool else "/tool")
    monkeypatch.setenv("CI", "true" if ci else "false")
    exception = pytest.fail.Exception if ci else pytest.skip.Exception
    with pytest.raises(exception, match=tool):
        _require_recovery_tools()


@pytest.mark.parametrize(
    ("response", "expected_post"),
    [
        ({"status": "completed", "conclusion": "startup_failure", "run_attempt": 1}, True),
        ({"status": "completed", "conclusion": "failure", "run_attempt": 1}, False),
        ({"status": "in_progress", "conclusion": "startup_failure", "run_attempt": 1}, False),
        ({"status": "completed", "conclusion": "failure", "run_attempt": 2}, False),
        ({"status": "in_progress", "conclusion": None, "run_attempt": 2}, False),
        ({"status": "completed", "conclusion": "startup_failure", "run_attempt": 2}, False),
        ({
            "status": "completed", "conclusion": "startup_failure", "run_attempt": 1,
            "path": ".github/workflows/ABRP-gold-corpus-governance.yml",
        }, False),
        ({
            "status": "completed", "conclusion": "startup_failure", "run_attempt": 1,
            "path": None,
        }, False),
        ({}, False),
    ],
)
def test_governance_recovery_rechecks_current_run(
    tmp_path: Path, response: dict, expected_post: bool
) -> None:
    _require_recovery_tools()
    text = (
        ROOT / ".github" / "workflows" / "abrp-gold-corpus-recovery.yml"
    ).read_text(encoding="utf-8")
    script = textwrap.dedent(text.split("        run: |\n", 1)[1])
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/bash\n'
        'printf "%s\\n" "$*" >> "$CALLS"\n'
        'if [[ "$*" != *"--method POST"* ]]; then\n'
        '  if [[ "${FAIL_GET:-0}" == 1 ]]; then exit 1; fi\n'
        '  printf "%s\\n" "$RESPONSE"\n'
        'fi\n',
        encoding="utf-8",
    )
    gh.chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "FAIL_GET": "0",
        "RESPONSE": json.dumps({
            "path": ".github/workflows/abrp-gold-corpus-governance.yml", **response
        }),
        "GITHUB_REPOSITORY": "owner/repo",
        "RUN_ID": "123",
    }
    subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], env=env, check=True)
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "api repos/owner/repo/actions/runs/123"
    assert len(lines) == 1 + expected_post
    if expected_post:
        assert lines[1] == "api --method POST repos/owner/repo/actions/runs/123/rerun"
    calls.unlink()
    env["FAIL_GET"] = "1"
    failed = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script], env=env, check=False
    )
    assert failed.returncode != 0
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "api repos/owner/repo/actions/runs/123"
    ]


def test_governance_requires_complete_paginated_files(monkeypatch: pytest.MonkeyPatch) -> None:
    text = (
        ROOT / ".github" / "workflows" / "abrp-gold-corpus-governance.yml"
    ).read_text(encoding="utf-8")
    script = textwrap.dedent(text.split("        run: |\n", 1)[1])
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("PR_NUMBER", "1")
    monkeypatch.setenv("GH_TOKEN", "test")
    files = [{"filename": f"other/{n}"} for n in range(100)]
    files.append({"filename": "other/renamed", "previous_filename": "data/gold_corpus/a"})
    files.append({"filename": ".github/workflows/abrp-gold-corpus-governance.yml"})
    reviews = [{"user": {"login": "reviewer"}, "state": "COMMENTED"}] * 100
    reviews.append({"user": {"login": "reviewer"}, "state": "APPROVED", "commit_id": "head"})
    reviews.append({"user": {"login": "reviewer"}, "state": "COMMENTED"})
    posted_statuses: list[tuple[str, dict[str, Any]]] = []
    responses: dict[str, Any] = {
        "/repos/owner/repo/pulls/1": {
            "number": 1,
            "user": {"login": "author"},
            "head": {
                "sha": "head",
                "ref": "feature",
                "repo": {"full_name": "owner/repo"},
            },
            "changed_files": 102,
        },
        "/repos/owner/repo/pulls/1/files?page=1": files[:100],
        "/repos/owner/repo/pulls/1/files?page=2": files[100:],
        "/repos/owner/repo/pulls/1/reviews?page=1": reviews[:100],
        "/repos/owner/repo/pulls/1/reviews?page=2": reviews[100:],
    }

    def urlopen(request: urllib.request.Request, timeout: int) -> io.BytesIO:
        parsed = urllib.parse.urlsplit(request.full_url)
        if request.get_method() == "POST":
            posted_statuses.append((parsed.path, json.loads(request.data or b"{}")))
            return io.BytesIO(b"{}")
        page = urllib.parse.parse_qs(parsed.query).get("page")
        key = parsed.path + (f"?page={page[0]}" if page else "")
        return io.BytesIO(json.dumps(responses[key]).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    exec(script, {})
    assert posted_statuses[-1] == (
        "/repos/owner/repo/statuses/head",
        {
            "state": "success",
            "context": "ABRP Gold Corpus Governance",
            "description": "Current-head governance approval(s): reviewer",
        },
    )

    original_reviews = list(reviews)
    monkeypatch.setenv("PR_NUMBER", "")
    monkeypatch.setenv("HEAD_BRANCH", "feature")
    monkeypatch.setenv("HEAD_REPOSITORY", "owner/repo")
    monkeypatch.setenv("WORKFLOW_RUN_PULL_REQUESTS", "[]")
    for associated_prs in ("[]", '[{"number":1},{"number":2}]'):
        monkeypatch.setenv("WORKFLOW_RUN_PULL_REQUESTS", associated_prs)
        with pytest.raises(SystemExit, match="exactly one associated pull request"):
            exec(script, {})
    monkeypatch.setenv("WORKFLOW_RUN_PULL_REQUESTS", '[{"number":1}]')
    exec(script, {})
    assert posted_statuses[-1] == (
        "/repos/owner/repo/statuses/head",
        {
            "state": "success",
            "context": "ABRP Gold Corpus Governance",
            "description": "Current-head governance approval(s): reviewer",
        },
    )
    reviews.clear()
    responses["/repos/owner/repo/pulls/1/reviews?page=1"] = []
    with pytest.raises(SystemExit, match="requires one non-author"):
        exec(script, {})
    assert posted_statuses[-1][1]["state"] == "failure"
    reviews[:] = original_reviews
    responses["/repos/owner/repo/pulls/1/reviews?page=1"] = reviews[:100]
    responses["/repos/owner/repo/pulls/1/reviews?page=2"] = reviews[100:]
    monkeypatch.setenv("PR_NUMBER", "1")

    original_files = list(files)
    reviews.clear()
    responses["/repos/owner/repo/pulls/1"]["changed_files"] = 1
    responses["/repos/owner/repo/pulls/1/files?page=1"] = files
    responses["/repos/owner/repo/pulls/1/reviews?page=1"] = []
    for path in (
        ".github/workflows/abrp-gold-corpus-governance.yml",
        ".github/workflows/abrp-gold-corpus-recovery.yml",
    ):
        files[:] = [{"filename": path}]
        with pytest.raises(SystemExit, match="requires one non-author"):
            exec(script, {})
        assert posted_statuses[-1][1]["state"] == "failure"

    files[:] = original_files
    reviews[:] = original_reviews
    responses["/repos/owner/repo/pulls/1"]["changed_files"] = 102
    responses["/repos/owner/repo/pulls/1/files?page=1"] = files[:100]
    responses["/repos/owner/repo/pulls/1/files?page=2"] = files[100:]
    responses["/repos/owner/repo/pulls/1/reviews?page=1"] = reviews[:100]
    responses["/repos/owner/repo/pulls/1/reviews?page=2"] = reviews[100:]
    for state in ("CHANGES_REQUESTED", "DISMISSED"):
        reviews.append({"user": {"login": "reviewer"}, "state": state})
        responses["/repos/owner/repo/pulls/1/reviews?page=2"] = reviews[100:]
        with pytest.raises(SystemExit, match="requires one non-author"):
            exec(script, {})
        assert posted_statuses[-1][1]["state"] == "failure"
        reviews.pop()
    responses["/repos/owner/repo/pulls/1"]["changed_files"] = 103
    with pytest.raises(SystemExit, match="complete changed-file list"):
        exec(script, {})
    assert posted_statuses[-1][1]["state"] == "failure"


def test_review_signal_has_no_permissions_and_only_notifies_trusted_gate() -> None:
    text = (
        ROOT / ".github" / "workflows" / "abrp-gold-corpus-review-signal.yml"
    ).read_text(encoding="utf-8")
    assert "pull_request_review:" in text
    assert "types: [submitted, dismissed]" in text
    assert "permissions: {}" in text
    assert "trusted governance workflow verifies current PR state" in text
