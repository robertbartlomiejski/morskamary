"""Tests for the release package builder and final H3 report contract."""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import re
import sys
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.scientific_sources.schema_v2_identity import make_decision_content_hash

REPO_ROOT = Path(__file__).resolve().parents[1]

_PACKAGE_SPEC = importlib.util.spec_from_file_location(
    "build_live_cumulative_release_package",
    str(REPO_ROOT / "scripts" / "build_live_cumulative_release_package.py"),
)
assert _PACKAGE_SPEC and _PACKAGE_SPEC.loader
_PACKAGE = importlib.util.module_from_spec(_PACKAGE_SPEC)
_PACKAGE_SPEC.loader.exec_module(_PACKAGE)
build_main = _PACKAGE.main
DEMAND_STRENGTH_FORMULA = _PACKAGE.DEMAND_STRENGTH_FORMULA
CSV_FILES = _PACKAGE.CSV_FILES
CSV_REQUIRED_COLUMNS = _PACKAGE.CSV_REQUIRED_COLUMNS
JSONL_FILES = _PACKAGE.JSONL_FILES
EVIDENCE_OBSERVATIONS_JSONL = _PACKAGE.EVIDENCE_OBSERVATIONS_JSONL
ALLOW_EMPTY_JSONL = _PACKAGE.ALLOW_EMPTY_JSONL
DATABASE_METADATA_FILES = _PACKAGE.DATABASE_METADATA_FILES
LAYER4_STAT_FILES = _PACKAGE.LAYER4_STAT_FILES
REPORT_FILES = _PACKAGE.REPORT_FILES
SCHEMA_V2_SCHEMA_FILENAMES = _PACKAGE.SCHEMA_V2_SCHEMA_FILENAMES

_REPORT_SPEC = importlib.util.spec_from_file_location(
    "build_statistical_research_report",
    str(REPO_ROOT / "scripts" / "build_statistical_research_report.py"),
)
assert _REPORT_SPEC and _REPORT_SPEC.loader
_REPORT = importlib.util.module_from_spec(_REPORT_SPEC)
_REPORT_SPEC.loader.exec_module(_REPORT)


def _required_source_args(db: Path) -> list[str]:
    root = db.parent
    return [
        "--stats-dir", str(root / "stats"),
        "--protocol-path", str(root / "protocol.yml"),
        "--projection-path", str(root / "projection.yml"),
        "--constraints-path", str(root / "constraints.json"),
        "--query-execution-log", str(root / "query_execution_log.csv"),
        "--raw-acquisition-index", str(root / "raw_acquisition_index.csv"),
    ]


def _h1_payload() -> dict[str, object]:
    return {
        "hypothesis_id": "H1",
        "hypothesis_label": "Maritimisation Shift",
        "sample_size_maritime": 7,
        "sample_size_oceanic": 6,
        "effect_size_cohens_d": 0.3,
        "interpretation": "partially_supported_maritime",
        "validity_warning": "",
    }


def _h2_payload() -> dict[str, object]:
    return {
        "hypothesis_id": "H2",
        "hypothesis_label": "Hydronization Lag",
        "hydronization_demand_count": 8,
        "validated_covered_demand_count": 2,
        "validated_missing_demand_count": 6,
        "missing_ratio": 0.5,
        "interpretation": "not_computable",
        "validity_warning": "no_validated_supply_map",
    }


def _h3_payload() -> dict[str, object]:
    return {
        "hypothesis_id": "H3",
        "hypothesis_label": "MARINE vs OCEANIC Differential Coverage",
        "marine_fragment_count": 7,
        "oceanic_fragment_count": 5,
        "balance_score": 0.833333,
        "semantic_bridge_count": 2,
        "interpretation": "supported",
        "validity_warning": "",
    }


def _all_hypotheses() -> dict[str, object]:
    return {"H1": _h1_payload(), "H2": _h2_payload(), "H3": _h3_payload()}


def _write_csv_rows(
    path: Path,
    fieldnames: tuple[str, ...],
    rows: list[dict[str, object]],
) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fieldnames))
        writer.writeheader()
        writer.writerows(rows)


def _refresh_fragment_integrity(
    fragment: dict[str, object], *, source_provider_id: str
) -> str:
    """Refresh fixture hashes from the published source-occurrence preimage."""
    fragment["source_provider_id"] = source_provider_id
    source_query_text = re.sub(
        r"\s+", " ", str(fragment["source_query_text"])
    ).strip().lower()
    payload = "\x1f".join(
        (
            str(fragment["run_id"]),
            str(fragment["evidence_id"]),
            str(fragment["source_retrieved_at_utc"]),
            str(fragment["source_provider"]),
            source_provider_id.strip().lower(),
            str(fragment["source_query_id"]),
            source_query_text,
        )
    )
    provenance_id = "prov:" + hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()
    fragment["source_provenance_id"] = provenance_id
    fragment["provenance_hash"] = hashlib.sha256(
        provenance_id.encode("utf-8")
    ).hexdigest()
    normalized_context = re.sub(
        r"\s+", " ", str(fragment["fragment_text"])
    ).strip().lower()
    fragment["surface_text_hash"] = hashlib.sha256(
        normalized_context.encode("utf-8")
    ).hexdigest()
    return provenance_id


def _fixture_signal_id(signal: dict[str, object]) -> str:
    """Return the runtime-compatible v2 semantic-signal fixture identity."""
    normalized_phrase = re.sub(
        r"\s+", " ", str(signal["matched_phrase"])
    ).strip().lower()
    payload = "\x1f".join(
        (
            str(signal["evidence_id"]),
            str(signal["signal_type"]),
            normalized_phrase,
            str(signal["evidence_text_hash"]),
            str(signal["classifier_version"]),
        )
    )
    return "signal:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _refresh_fixture_fragment_id(
    fragment: dict[str, object], signal: dict[str, object]
) -> str:
    """Refresh one fixture fragment's runtime-compatible occurrence ID."""
    payload = "\x1f".join(
        (
            str(fragment["evidence_id"]),
            str(signal["signal_id"]),
            str(fragment["source_provenance_id"]),
            str(fragment["source_field"]),
            str(fragment["span_start_offset"]),
            str(fragment["span_end_offset"]),
        )
    )
    fragment_id = "fragment:" + hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()
    fragment["fragment_id"] = fragment_id
    return fragment_id


def _fixture_candidate_id(candidate: dict[str, object]) -> str:
    """Return the runtime-compatible v2 competence-candidate identity."""
    payload = "\x1f".join(
        (
            str(candidate["signal_id"]),
            str(candidate["evidence_id"]),
            "candidate",
        )
    )
    return "candidate:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _additional_fixture_signal_component(
    rows: dict[str, dict[str, object]],
    *,
    sector: str = "ports",
    axis_group: str = "MARINE",
    axis_code: str = "M",
) -> tuple[dict[str, object], dict[str, object]]:
    """Return a valid second occurrence for one aggregate v2 candidate."""
    fragment = dict(rows["evidence_fragments"])
    _refresh_fragment_integrity(fragment, source_provider_id="source:second")
    signal = dict(rows["semantic_signals"])
    signal.update(
        {
            "source_provenance_id": fragment["source_provenance_id"],
            "sector": sector,
            "axis_group": axis_group,
            "axis_code": axis_code,
        }
    )
    signal["fragment_id"] = _refresh_fixture_fragment_id(fragment, signal)
    return fragment, signal


def _schema_v2_rows() -> dict[str, dict[str, object]]:
    fragment: dict[str, object] = {
        "fragment_id": "",
        "evidence_id": "E-0001",
        "run_id": "RUN-1",
        "source_provenance_id": "",
        "source_provider": "Crossref",
        "source_provider_id": "source:test",
        "source_retrieved_at_utc": "2026-07-10T00:00:00+00:00",
        "source_query_id": "Q1",
        "source_query_text": "fixture query",
        "source_field": "title",
        "language": "en",
        "fragment_text": "marine skill",
        "span_start_offset": 0,
        "span_end_offset": 12,
        "surface_text_hash": "",
        "provenance_hash": "",
    }
    source_provenance_id = _refresh_fragment_integrity(
        fragment, source_provider_id="source:test"
    )
    semantic_signal: dict[str, object] = {
            "signal_id": "",
            "fragment_id": "",
            "evidence_id": "E-0001",
            "run_id": "RUN-1",
            "source_provenance_id": source_provenance_id,
            "sector": "ports",
            "axis_group": "MARINE",
            "axis_code": "M",
            "query_id": "Q1",
            "query_family": "core_sector",
            "signal_type": "governance_skill",
            "signal_category_label": "marine skill",
            "signal_category_description": "Fixture semantic signal.",
            "matched_phrase": "marine",
            "confidence_score": 0.8,
            "classifier_version": "v1",
            "negation_status": "not_detected",
            "speculation_status": "not_detected",
            "actor_text": "",
            "action_text": "",
            "object_text": "",
            "context_text": "marine skill",
            "evidence_text_hash": hashlib.sha256(
                b"fixture evidence scope"
            ).hexdigest(),
            "manual_review_status": "auto_accepted",
            "validity_warning": "",
    }
    semantic_signal["signal_id"] = _fixture_signal_id(semantic_signal)
    fragment_id = _refresh_fixture_fragment_id(fragment, semantic_signal)
    semantic_signal["fragment_id"] = fragment_id
    candidate: dict[str, object] = {
            "candidate_id": "",
            "signal_id": semantic_signal["signal_id"],
            "fragment_id": fragment_id,
            "evidence_id": "E-0001",
            "run_id": "RUN-1",
            "sector": "ports",
            "axis_group": "MARINE",
            "axis_code": "M",
            "source_provenance_ids": source_provenance_id,
            "fragment_ids": fragment_id,
            "candidate_label": "Marine skill",
            "candidate_definition": "Fixture candidate definition.",
            "capability_proposition": "Apply marine skill.",
            "knowledge_dimension": "marine knowledge",
            "skill_dimension": "marine skill",
            "responsibility_autonomy_dimension": "independent practice",
            "candidate_status": "candidate",
            "review_status": "auto_accepted",
            "exact_evidence_span": "marine skill",
            "exact_span_start_offset": 0,
            "exact_span_end_offset": 12,
    }
    candidate["candidate_id"] = _fixture_candidate_id(candidate)
    validation_decision: dict[str, object] = {
            "validation_decision_id": "decision:test",
            "target_candidate_id": candidate["candidate_id"],
            "canonical_label": "Marine skill",
            "decision_status": "accepted",
            "reviewer": "reviewer-fixture",
            "decision_at_utc": "2026-07-10T00:00:00+00:00",
            "decision_reason": "Fixture acceptance.",
            "evidence_ids": "E-0001",
            "fragment_ids": fragment_id,
            "source_provenance_ids": source_provenance_id,
            "superseded_validation_decision_id": "",
    }
    validation_decision["decision_content_sha256"] = make_decision_content_hash(
        validation_decision_id=str(validation_decision["validation_decision_id"]),
        decision_status=str(validation_decision["decision_status"]),
        target_candidate_id=str(validation_decision["target_candidate_id"]),
        canonical_label=str(validation_decision["canonical_label"]),
        reviewer_identifier=str(validation_decision["reviewer"]),
        decision_rationale=str(validation_decision["decision_reason"]),
        decision_at_utc=str(validation_decision["decision_at_utc"]),
        evidence_ids=str(validation_decision["evidence_ids"]),
        fragment_ids=str(validation_decision["fragment_ids"]),
        source_provenance_ids=str(validation_decision["source_provenance_ids"]),
        superseded_validation_decision_id=str(
            validation_decision["superseded_validation_decision_id"]
        ),
    )
    canonical_competence: dict[str, object] = {
            "canonical_competence_id": "",
            "validation_decision_id": "decision:test",
            "source_candidate_id": candidate["candidate_id"],
            "preferred_label": "Marine skill",
            "canonical_definition": "Fixture candidate definition.",
            "aliases": "",
            "validation_status": "accepted",
            "schema_version": "2.0.0",
            "provenance_guard_status": "passed",
    }
    canonical_competence["canonical_competence_id"] = (
        _PACKAGE._expected_canonical_competence_id(canonical_competence)
    )
    assignment: dict[str, object] = {
            "assignment_id": "assignment:test",
            "canonical_competence_id": canonical_competence[
                "canonical_competence_id"
            ],
            "validation_decision_id": "decision:test",
            "source_candidate_id": candidate["candidate_id"],
            "sector": "ports",
            "axis_group": "MARINE",
            "axis_code": "M",
            "evidence_ids": "E-0001",
    }
    _seed = "\x1f".join((
        str(canonical_competence["canonical_competence_id"]),
        "decision:test",
        "ports",
        "MARINE",
        "M",
    ))
    assignment["assignment_id"] = (
        "assignment:" + hashlib.sha256(_seed.encode("utf-8")).hexdigest()
    )
    return {
        "evidence_fragments": fragment,
        "semantic_signals": semantic_signal,
        "competence_candidates": candidate,
        "validation_decisions": validation_decision,
        "canonical_competences": canonical_competence,
        "sector_competence_assignments": assignment,
    }


def _write_canonical_derived_demand(
    db: Path,
    *,
    competence_demand_id: str = "cd:canonical-test",
    schema_rows: dict[str, dict[str, object]] | None = None,
) -> None:
    """Replace the legacy fixture row with its fully retained v2 projection."""
    rows = schema_rows or _schema_v2_rows()
    canonical = rows["canonical_competences"]
    candidate = rows["competence_candidates"]
    assignment = rows["sector_competence_assignments"]
    demand: dict[str, object] = {
        "competence_demand_id": competence_demand_id,
        "competence_label": canonical["preferred_label"],
        "competence_definition": canonical["canonical_definition"],
        "view_kind": "accepted_canonical_lineage_view",
        "scientific_status": "validated_canonical_competence",
        "canonical_competence_id": canonical["canonical_competence_id"],
        "validation_decision_ids": canonical["validation_decision_id"],
        "source_candidate_ids": candidate["candidate_id"],
        "assignment_ids": assignment["assignment_id"],
        "sector": assignment["sector"],
        "axis_group": assignment["axis_group"],
        "axis_code": assignment["axis_code"],
        "demand_strength_score": "0.55",
        "evidence_ids": assignment["evidence_ids"],
        "manual_review_status": "manually_reviewed",
    }
    fieldnames = tuple(
        dict.fromkeys(
            [
                *CSV_REQUIRED_COLUMNS["derived_competence_demands.csv"],
                "competence_definition",
                "canonical_competence_id",
                "validation_decision_ids",
                "source_candidate_ids",
                "assignment_ids",
                "axis_code",
                "manual_review_status",
            ]
        )
    )
    _write_csv_rows(db / "derived_competence_demands.csv", fieldnames, [demand])
    (db / "derived_competence_demands.jsonl").write_text(
        json.dumps(demand, sort_keys=True) + "\n", encoding="utf-8"
    )
    outcome_path = db / "learning_outcomes.csv"
    with outcome_path.open(encoding="utf-8", newline="") as handle:
        outcome_reader = csv.DictReader(handle)
        outcome_fields = outcome_reader.fieldnames
        outcome_rows = list(outcome_reader)
    assert outcome_fields and len(outcome_rows) == 1
    outcome_rows[0].update(
        {
            "competence_demand_id": competence_demand_id,
            "sector": assignment["sector"],
            "evidence_id": assignment["evidence_ids"],
        }
    )
    _write_csv_rows(outcome_path, outcome_fields, outcome_rows)


def _update_canonical_derived_demand(
    db: Path, updates: dict[str, object]
) -> None:
    """Apply one identical mutation to both derived-demand projections."""
    csv_path = db / "derived_competence_demands.csv"
    with csv_path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames
        rows = list(reader)
    assert fieldnames and len(rows) == 1
    rows[0].update({key: str(value) for key, value in updates.items()})
    _write_csv_rows(csv_path, fieldnames, rows)
    jsonl_path = db / "derived_competence_demands.jsonl"
    row = json.loads(jsonl_path.read_text(encoding="utf-8"))
    row.update(updates)
    jsonl_path.write_text(json.dumps(row, sort_keys=True) + "\n", encoding="utf-8")


def _write_min_bundle(db: Path, reports: Path) -> None:
    """Create the complete minimal release fixture and its canonical protocol."""
    root = db.parent
    stats = root / "stats"
    db.mkdir(parents=True, exist_ok=True)
    reports.mkdir(parents=True, exist_ok=True)
    stats.mkdir(parents=True, exist_ok=True)

    schema_rows = _schema_v2_rows()
    empty_by_default = {
        "canonical_competences",
        "sector_competence_assignments",
        "validation_decisions",
    }
    derived_demand: dict[str, object] = {
        "competence_demand_id": "cd:test",
        "competence_label": "marine skill",
        "view_kind": "legacy_category_aggregate_compatibility_view",
        "scientific_status": "legacy_not_validated_canonical_competence",
        "sector": "ports",
        "axis_group": "MARINE",
        "demand_strength_score": "0.55",
        "evidence_ids": "E-0001",
    }
    for name in CSV_FILES:
        required_columns = CSV_REQUIRED_COLUMNS.get(name)
        if not required_columns:
            (db / name).write_text("col_a\nval_1\n", encoding="utf-8")
            continue
        entity_name = name.removesuffix(".csv")
        if entity_name in empty_by_default:
            _write_csv_rows(db / name, required_columns, [])
        elif entity_name == "evidence_records":
            row: dict[str, object] = {
                field_name: "x" for field_name in required_columns
            }
            row["evidence_id"] = "E-0001"
            _write_csv_rows(db / name, required_columns, [row])
        elif entity_name in schema_rows:
            _write_csv_rows(
                db / name, required_columns, [schema_rows[entity_name]]
            )
        else:
            _write_csv_rows(
                db / name,
                required_columns,
                [{field_name: "x" for field_name in required_columns}],
            )

    _write_csv_rows(
        db / "derived_competence_demands.csv",
        CSV_REQUIRED_COLUMNS["derived_competence_demands.csv"],
        [derived_demand],
    )
    _write_csv_rows(
        db / "learning_outcomes.csv",
        CSV_REQUIRED_COLUMNS["learning_outcomes.csv"],
        [{
            "outcome_id": "lo:test",
            "credential_id": "cred:test",
            "sector": "ports",
            "eqf_level": "6",
            "outcome_statement": "Outcome statement",
            "competence_demand_id": "cd:test",
            "evidence_id": "E-0001",
        }],
    )

    for name in JSONL_FILES:
        if name.removesuffix(".jsonl") in empty_by_default:
            (db / name).write_text("", encoding="utf-8")
            continue
        jsonl_payload: dict[str, object]
        if name == "hypothesis_semantic_fragments.jsonl":
            jsonl_payload = {
                "fragment_id": "fragment:S-0001:H3:test",
                "hypothesis_id": "H3",
                "hypothesis_ids": "H3",
                "signal_id": "S-0001",
                "evidence_id": "E-0001",
                "run_id": "RUN-1",
                "sector": "ports",
                "axis_group": "MARINE",
                "axis_code": "M",
                "signal_type": "competence_demand",
                "demand_phrase": "marine",
                "matched_hypothesis_phrase": "marine",
                "theory_term_family": "bridge_semantics",
                "indicator_family": "marine_ecological",
                "semantic_fragment": "marine",
                "evidence_surface": "title+subject",
                "semantic_scope": "title+subject",
                "evidence_text_hash": "abc",
                "classifier_version": "v1",
                "manual_review_status": "auto_accepted",
                "validity_warning": "",
            }
        elif name == "derived_competence_demands.jsonl":
            jsonl_payload = derived_demand
        elif name.removesuffix(".jsonl") in schema_rows:
            jsonl_payload = schema_rows[name.removesuffix(".jsonl")]
        elif name == "competence_demand_signals.jsonl":
            jsonl_payload = {"signal_id": "S-0001", "evidence_id": "E-0001"}
        elif name == "evidence_records.jsonl":
            jsonl_payload = {
                "evidence_id": "E-0001", "record_recurrence_count": 1,
                "first_seen_run_id": "RUN-1", "latest_seen_run_id": "RUN-1",
                "first_seen_at_utc": "2026-07-10T00:00:00+00:00",
                "latest_seen_at_utc": "2026-07-10T00:00:00+00:00",
            }
        else:
            jsonl_payload = {"evidence_id": "E-0001"}
        (db / name).write_text(
            json.dumps(jsonl_payload, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    # Write all metadata files except _checksums.sha256 first, so we can
    # compute real SHA-256 digests for the checksum file.
    for name in DATABASE_METADATA_FILES:
        if name.endswith(".sha256"):
            continue
        if name == "layer5_manifest.json":
            metadata_payload = {
                "hypothesis_results": _all_hypotheses(),
                "current_run_id": "RUN-FIXTURE",
            }
            (db / name).write_text(
                json.dumps(metadata_payload, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        elif name in ("run_novelty_metrics.json", "layer4_manifest.json"):
            (db / name).write_text(
                json.dumps({"current_run_id": "RUN-FIXTURE"}) + "\n",
                encoding="utf-8",
            )
        elif name.endswith(".json"):
            (db / name).write_text("{}\n", encoding="utf-8")
        else:
            (db / name).write_text("fixture data\n", encoding="utf-8")
    (db / EVIDENCE_OBSERVATIONS_JSONL).write_text(
        json.dumps(
            {
                "evidence_id": "E-0001",
                "run_id": "RUN-1",
                "observed_at_utc": "2026-07-10T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _sync_schema_v2_manifest_counts(db)
    # Build a real _checksums.sha256 with actual digests.
    checksum_lines: list[str] = []
    for name in sorted(
        list(CSV_FILES) + list(JSONL_FILES) + [EVIDENCE_OBSERVATIONS_JSONL]
        + [n for n in DATABASE_METADATA_FILES if not n.endswith(".sha256")]
    ):
        fp = db / name
        if fp.is_file():
            digest = hashlib.sha256(fp.read_bytes()).hexdigest()
            checksum_lines.append(f"{digest}  {name}")
    (db / "_checksums.sha256").write_text(
        "\n".join(checksum_lines) + "\n", encoding="utf-8"
    )
    (db / "VARIABLE_LABELS.csv").write_text(
        "variable,label\nx,y\n",
        encoding="utf-8",
    )
    (db / "VALUE_LABELS.csv").write_text(
        "variable,value,label\n",
        encoding="utf-8",
    )
    for name in REPORT_FILES:
        if name == "publication_readiness.json":
            (reports / name).write_text(
                json.dumps(
                    {
                        "schema_version": "1.0.0",
                        "generated_at_utc": "2026-07-10T00:00:00+00:00",
                        "current_run_id": "RUN-FIXTURE",
                        "engineering_status": "pass",
                        "scientific_status": (
                            "screening_only_with_noncomputable_components"
                        ),
                        "publication_status": "degraded",
                        "degraded_components": [
                            "H2_not_computable",
                            "pdf_omitted",
                        ],
                        "blockers": [],
                        "hypotheses": {
                            "H1": "partially_supported_maritime",
                            "H2": "not_computable",
                            "H3": "supported",
                        },
                        "claim_boundary": {
                            "validated_supply_available": False,
                            "objective_competence_gap_established": False,
                            "generated_credentials_are_supply": False,
                            "h3_translation_validated": False,
                        },
                    },
                    sort_keys=True,
                ) + "\n",
                encoding="utf-8",
            )
        else:
            (reports / name).write_text(
                (
                    "<html><body>"
                    "Scientific hypothesis verification H1 H2 H3 "
                    "Validity threats Reproducibility appendix "
                    "Candidate-demand validation deficit "
                    "Credential-design candidates "
                    "Cannot conclude "
                    "Observational unit"
                    "</body></html>"
                ),
                encoding="utf-8",
            )
    for name in LAYER4_STAT_FILES:
        if name.endswith(".json"):
            (stats / name).write_text("{}\n", encoding="utf-8")
        else:
            (stats / name).write_text("col_a\nval_1\n", encoding="utf-8")

    (root / "protocol.yml").write_bytes((REPO_ROOT / "config/live_query_protocol.yml").read_bytes())
    (root / "projection.yml").write_text("query_groups: {}\n", encoding="utf-8")
    (root / "constraints.json").write_text("{}\n", encoding="utf-8")
    (root / "query_execution_log.csv").write_text(
        "query_id,status\nQ1,applied\n",
        encoding="utf-8",
    )
    (root / "raw_acquisition_index.csv").write_text(
        "query_id,provider\nQ1,Crossref\n",
        encoding="utf-8",
    )


def _stamp_current_run_id(db: Path, run_id: str) -> None:
    for name in ("run_novelty_metrics.json", "layer4_manifest.json", "layer5_manifest.json"):
        path = db / name
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            payload = {}
        payload["current_run_id"] = run_id
        path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    readiness_path = db.parent / "reports" / "publication_readiness.json"
    if readiness_path.is_file():
        readiness = json.loads(readiness_path.read_text(encoding="utf-8"))
        readiness["current_run_id"] = run_id
        readiness_path.write_text(
            json.dumps(readiness, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def _build_fixture_package(db: Path, reports: Path, output: Path) -> int:
    return int(build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(output),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        *_required_source_args(db),
    ]))


def _sync_schema_v2_manifest_counts(db: Path) -> None:
    """Refresh only schema-v2 manifest counts after fixture row changes."""
    manifest_path = db / "cumulative_database_manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    counts: dict[str, int] = {}
    for entity_name in _PACKAGE.SCHEMA_V2_ENTITY_NAMES:
        with (db / f"{entity_name}.csv").open(encoding="utf-8") as handle:
            counts[entity_name] = sum(1 for _ in csv.DictReader(handle))
    payload["counts"] = counts
    manifest_path.write_text(
        json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8"
    )


def _append_schema_v2_row(
    db: Path,
    entity_name: str,
    row: dict[str, object],
) -> None:
    csv_path = db / f"{entity_name}.csv"
    with csv_path.open(encoding="utf-8", newline="") as handle:
        csv_rows: list[dict[str, object]] = [
            {
                str(key): value
                for key, value in parsed_row.items()
                if key is not None
            }
            for parsed_row in csv.DictReader(handle)
        ]
    csv_rows.append(row)
    _write_csv_rows(csv_path, CSV_REQUIRED_COLUMNS[csv_path.name], csv_rows)
    jsonl_path = db / f"{entity_name}.jsonl"
    with jsonl_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")
    _sync_schema_v2_manifest_counts(db)


def _write_schema_v2_decision_chain(db: Path) -> None:
    """Populate the accepted fixture chain in both package projections."""
    rows = _schema_v2_rows()
    for entity_name in (
        "validation_decisions",
        "canonical_competences",
        "sector_competence_assignments",
    ):
        row = rows[entity_name]
        _write_csv_rows(
            db / f"{entity_name}.csv",
            CSV_REQUIRED_COLUMNS[f"{entity_name}.csv"],
            [row],
        )
        (db / f"{entity_name}.jsonl").write_text(
            json.dumps(row, sort_keys=True) + "\n", encoding="utf-8"
        )
    _sync_schema_v2_manifest_counts(db)


def _update_schema_v2_first_row(
    db: Path, entity_name: str, updates: dict[str, object]
) -> None:
    """Apply the same field mutation to one schema-v2 CSV/JSONL row."""
    csv_path = db / f"{entity_name}.csv"
    csv_rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    assert csv_rows
    csv_rows[0].update(updates)
    _write_csv_rows(
        csv_path,
        CSV_REQUIRED_COLUMNS[csv_path.name],
        [dict(row) for row in csv_rows],
    )
    jsonl_path = db / f"{entity_name}.jsonl"
    jsonl_rows = [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert jsonl_rows
    jsonl_rows[0].update(updates)
    jsonl_path.write_text(
        "".join(
            json.dumps(row, sort_keys=True) + "\n" for row in jsonl_rows
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("module_docstring", (None, "\n\n"))
def test_main_accepts_absent_or_blank_module_docstring(
    monkeypatch: pytest.MonkeyPatch, module_docstring: str | None
) -> None:
    """CLI parser creation does not assume that a module docstring exists."""
    monkeypatch.setattr(_PACKAGE, "__doc__", module_docstring)
    with pytest.raises(SystemExit) as exit_info:
        build_main(["--help"])
    assert exit_info.value.code == 0


def test_package_is_deterministic(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    out1 = tmp_path / "pkg1.zip"
    out2 = tmp_path / "pkg2.zip"
    for out in (out1, out2):
        rc = build_main([
            "--database-dir", str(db),
            "--reports-dir", str(reports),
            "--output", str(out),
            "--version-tag", "test",
            "--generated-at-utc", "2026-07-10T00:00:00+00:00",
            *_required_source_args(db),
        ])
        assert rc == 0
    assert out1.read_bytes() == out2.read_bytes()


def test_package_contains_required_files(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    out = tmp_path / "pkg.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        *_required_source_args(db),
    ])
    assert rc == 0
    with zipfile.ZipFile(out) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("RELEASE_MANIFEST.json"))
        checksums = archive.read("CHECKSUMS.sha256").decode("utf-8")
        packaged_layer5 = json.loads(
            archive.read("metadata/layer5_manifest.json")
        )

    for required in (
        "README_DATA_PACKAGE.md",
        "RELEASE_MANIFEST.json",
        "CHECKSUMS.sha256",
        "CITATION_APA.txt",
        "VARIABLE_LABELS.csv",
        "VALUE_LABELS.csv",
    ):
        assert required in names, f"missing {required}"
    assert manifest["demand_strength_formula"] == DEMAND_STRENGTH_FORMULA
    assert manifest["version_tag"] == "test"
    assert "RELEASE_MANIFEST.json" in checksums
    assert "CHECKSUMS.sha256" not in checksums
    assert "protocol/live_query_protocol.yml" in names
    assert "provenance/raw_acquisition_index.csv" in names
    assert "data/jsonl/hypothesis_semantic_fragments.jsonl" in names

    for schema_name in SCHEMA_V2_SCHEMA_FILENAMES:
        archive_name = f"schemas/{schema_name}"
        assert archive_name in names
        assert f"  {archive_name}\n" in checksums

    for name in LAYER4_STAT_FILES:
        archive_name = f"statistics/{name}"
        assert archive_name in names
        assert f"  {archive_name}\n" in checksums

    assert packaged_layer5["hypothesis_results"]["H3"]["hypothesis_id"] == "H3"


def test_reports_render_executable_h3(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    db.mkdir()
    (db / "layer5_manifest.json").write_text(
        json.dumps({"current_run_id": "fixture-run", "hypothesis_results": _all_hypotheses()}),
        encoding="utf-8",
    )

    html_path = _REPORT.build_html_report(
        database_dir=db,
        reports_dir=reports,
        generated_at="2026-07-14T00:00:00+00:00",
    )
    audit_path = _REPORT.build_methodological_audit(
        database_dir=db,
        reports_dir=reports,
        generated_at="2026-07-14T00:00:00+00:00",
    )

    for path in (html_path, audit_path):
        text = path.read_text(encoding="utf-8")
        assert "H3 — Omniocean Axis Translation" in text
        assert "marine_fragment_count" in text
        assert "semantic_bridge_count" in text
        assert "supported" in text


def test_report_separates_legacy_and_canonical_demand_views(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    db.mkdir()
    demand_fields = (
        "sector",
        "axis_group",
        "competence_label",
        "view_kind",
        "scientific_status",
        "demand_strength_score",
        "status",
        "eqf_relevance",
    )
    _write_csv_rows(
        db / "derived_competence_demands.csv",
        demand_fields,
        [
            {
                "sector": "Blue Biotech",
                "axis_group": "MARINE",
                "competence_label": "Legacy marine demand",
                "view_kind": "legacy_category_aggregate_compatibility_view",
                "scientific_status": "legacy_not_validated_canonical_competence",
                "demand_strength_score": "0.61",
                "status": "medium_demand",
                "eqf_relevance": "EQF6",
            },
            {
                "sector": "Blue Biotech",
                "axis_group": "MARINE",
                "competence_label": "Validated canonical demand",
                "view_kind": "accepted_canonical_lineage_view",
                "scientific_status": "validated_canonical_competence",
                "demand_strength_score": "0.91",
                "status": "high_demand",
                "eqf_relevance": "EQF7",
            },
        ],
    )
    (db / "layer5_manifest.json").write_text(
        json.dumps({"current_run_id": "fixture-run", "hypothesis_results": _all_hypotheses()}),
        encoding="utf-8",
    )

    html_path = _REPORT.build_html_report(
        database_dir=db,
        reports_dir=reports,
        generated_at="2026-07-14T00:00:00+00:00",
    )

    text = html_path.read_text(encoding="utf-8")
    assert "Total derived demands across all views: 2." in text
    assert "Legacy aggregate view rows: 1." in text
    assert "Accepted canonical lineage rows: 1." in text
    assert "legacy_category_aggregate_compatibility_view" in text
    assert "accepted_canonical_lineage_view" in text
    assert "Validated canonical demand" in text
    assert "Legacy marine demand" in text


def test_package_rejects_text_stub_pdf(tmp_path: Path, capsys: object) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    (reports / "morskamary_statistical_report.pdf").write_text(
        "PDF stub\n", encoding="utf-8"
    )
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "invalid_pdf_magic" in captured.err


def test_package_accepts_omitted_optional_pdf(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    assert not (reports / "morskamary_statistical_report.pdf").exists()
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 0
    assert out.exists()


def test_package_rejects_marker_bearing_malformed_pdf(
    tmp_path: Path, capsys: object
) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    (reports / "morskamary_statistical_report.pdf").write_bytes(
        b"%PDF-1.7\n/Type /Page\n%%EOF\n"
    )
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "invalid_pdf_structure" in captured.err


def test_package_accepts_structurally_valid_pdf(tmp_path: Path) -> None:
    from pypdf import PdfWriter

    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    pdf_path = reports / "morskamary_statistical_report.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf_path)
    readiness_path = reports / "publication_readiness.json"
    readiness = json.loads(readiness_path.read_text(encoding="utf-8"))
    readiness["degraded_components"].remove("pdf_omitted")
    readiness_path.write_text(json.dumps(readiness) + "\n", encoding="utf-8")
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 0
    with zipfile.ZipFile(out) as archive:
        assert archive.read("reports/" + pdf_path.name) == pdf_path.read_bytes()


@pytest.mark.parametrize(
    "field,value",
    [
        ("publication_status", "blocked"),
        ("engineering_status", "fail"),
        ("blockers", ["current_run_id_mismatch_or_missing"]),
    ],
)
def test_package_rejects_blocked_readiness(
    tmp_path: Path, capsys: object, field: str, value: object
) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    readiness_path = reports / "publication_readiness.json"
    payload = json.loads(readiness_path.read_text(encoding="utf-8"))
    payload[field] = value
    readiness_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "publication_readiness_blocked" in captured.err


@pytest.mark.parametrize(
    "pdf_status,noncomputable_hypothesis",
    [
        ("generated", None),
        ("skipped", None),
        ("generated", "H1"),
        ("skipped", "H1"),
        ("generated", "H2"),
        ("skipped", "H2"),
        ("skipped", "H3"),
    ],
)
def test_scientific_readiness_is_independent_of_pdf_availability(
    tmp_path: Path, pdf_status: str, noncomputable_hypothesis: str | None
) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _stamp_current_run_id(db, "readiness-test")
    layer5_path = db / "layer5_manifest.json"
    layer5 = json.loads(layer5_path.read_text(encoding="utf-8"))
    for hypothesis_id in ("H1", "H2", "H3"):
        layer5["hypothesis_results"][hypothesis_id]["interpretation"] = (
            "not_computable"
            if hypothesis_id == noncomputable_hypothesis else "supported"
        )
    layer5_path.write_text(json.dumps(layer5) + "\n", encoding="utf-8")
    path = _REPORT.build_publication_readiness(
        database_dir=db,
        reports_dir=reports,
        pdf_status={"pdf_status": pdf_status},
        generated_at="2026-10-29T12:00:00+00:00",
    )
    readiness = json.loads(path.read_text(encoding="utf-8"))
    expected = (
        "screening_only_with_noncomputable_components"
        if noncomputable_hypothesis else "qualified_for_declared_results"
    )
    assert readiness["scientific_status"] == expected
    assert readiness["engineering_status"] == "pass"
    assert readiness["blockers"] == []
    assert readiness["publication_status"] == (
        "degraded" if noncomputable_hypothesis or pdf_status == "skipped"
        else "candidate"
    )
    assert ("pdf_omitted" in readiness["degraded_components"]) == (
        pdf_status == "skipped"
    )


def test_html_only_report_removes_stale_pdf_before_packaging(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _stamp_current_run_id(db, "html-only-test")
    _rewrite_checksums(db)
    pdf_path = reports / "morskamary_statistical_report.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\n/Type /Page\n%%EOF\n")
    assert _REPORT.main([
        "--database-dir", str(db), "--output-dir", str(reports),
        "--formats", "html", "--current-run-id", "html-only-test",
    ]) == 0
    assert not pdf_path.exists()
    readiness = json.loads(
        (reports / "publication_readiness.json").read_text(encoding="utf-8")
    )
    assert "pdf_omitted" in readiness["degraded_components"]
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 0
    with zipfile.ZipFile(out) as archive:
        assert "reports/" + pdf_path.name not in archive.namelist()


@pytest.mark.parametrize(
    "filename", [
        "run_novelty_metrics.json", "layer4_manifest.json", "layer5_manifest.json",
    ],
)
@pytest.mark.parametrize("run_id", ["absent", "", "   ", None, 123])
def test_missing_run_identity_blocks_report_and_package_without_guard(
    tmp_path: Path, capsys: object, filename: str, run_id: object
) -> None:
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    path = db / filename
    payload = json.loads(path.read_text(encoding="utf-8"))
    if run_id == "absent":
        payload.pop("current_run_id")
    else:
        payload["current_run_id"] = run_id
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _rewrite_checksums(db)
    assert _REPORT.main([
        "--database-dir", str(db), "--output-dir", str(reports),
        "--formats", "html",
    ]) == 0
    readiness = json.loads(
        (reports / "publication_readiness.json").read_text(encoding="utf-8")
    )
    assert readiness["engineering_status"] == "fail"
    assert readiness["publication_status"] == "blocked"
    assert "current_run_id_mismatch_or_missing" in readiness["blockers"]
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "publication_readiness_current_run_id_mismatch_or_missing" in captured.err


@pytest.mark.parametrize(
    "field,value",
    [
        ("scientific_status", "qualified_for_declared_results"),
        ("publication_status", "candidate"),
        ("degraded_components", []),
        ("degraded_components", ["pdf_omitted"]),
    ],
)
def test_package_rejects_aggregate_qualification_contradictions(
    tmp_path: Path, capsys: object, field: str, value: object
) -> None:
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    path = reports / "publication_readiness.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload[field] = value
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "publication_readiness_aggregate_mismatch:" + field in captured.err


def _pdf_with_compressed_page_objects() -> bytes:
    """One-page PDF 1.5 with catalog/page dictionaries in an object stream."""
    dictionaries = [
        b"<< /Type /Catalog /Pages 3 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 3 0 R /MediaBox [0 0 72 72] /Resources << >> >>",
    ]
    header, body = b"", b""
    for number, dictionary in enumerate(dictionaries, 2):
        header += f"{number} {len(body)} ".encode()
        body += dictionary + b"\n"
    stream = zlib.compress(header + body)
    pdf = b"%PDF-1.5\n"
    object_offset = len(pdf)
    pdf += (
        f"1 0 obj\n<< /Type /ObjStm /N 3 /First {len(header)} "
        f"/Filter /FlateDecode /Length {len(stream)} >>\nstream\n"
    ).encode() + stream + b"\nendstream\nendobj\n"
    xref_offset = len(pdf)
    entries = [(0, 0, 65535), (1, object_offset, 0)]
    entries += [(2, 1, index) for index in range(3)]
    entries.append((1, xref_offset, 0))
    xref = b"".join(
        kind.to_bytes(1, "big") + offset.to_bytes(4, "big")
        + generation.to_bytes(2, "big")
        for kind, offset, generation in entries
    )
    return pdf + (
        f"5 0 obj\n<< /Type /XRef /Size 6 /Root 2 0 R /W [1 4 2] "
        f"/Length {len(xref)} >>\nstream\n"
    ).encode() + xref + (
        f"\nendstream\nendobj\nstartxref\n{xref_offset}\n%%EOF\n"
    ).encode()


@pytest.mark.parametrize("field", [
    "validated_supply_available", "h3_translation_validated",
    "objective_competence_gap_established", "generated_credentials_are_supply",
])
def test_package_rejects_unsupported_claim_boundary(
    tmp_path: Path, capsys: object, field: str
) -> None:
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    path = reports / "publication_readiness.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["claim_boundary"][field] = True
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    if field == "generated_credentials_are_supply":
        # This invariant is enforced by the schema before semantic comparison.
        assert "publication_readiness_schema_validation:" in captured.err
    else:
        assert "publication_readiness_claim_boundary_mismatch:" + field in captured.err


def test_source_backed_supply_and_translation_flags_survive_packaging(
    tmp_path: Path,
) -> None:
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    path = db / "layer5_manifest.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["hypothesis_results"]["H2"]["validated_supply_map_provided"] = True
    payload["hypothesis_results"]["H2"]["validity_warning"] = "small_cell_stability"
    payload["hypothesis_results"]["H3"]["validated_semantic_bridge_count"] = 2
    payload["hypothesis_results"]["H3"]["validation_status"] = "validated"
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _rewrite_checksums(db)
    _REPORT.build_publication_readiness(
        database_dir=db, reports_dir=reports,
        pdf_status={"pdf_status": "skipped"},
        generated_at="2026-10-29T12:00:00+00:00",
    )
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 0
    with zipfile.ZipFile(out) as archive:
        readiness = json.loads(archive.read("reports/publication_readiness.json"))
    assert readiness["claim_boundary"] == {
        "validated_supply_available": True,
        "h3_translation_validated": True,
        "objective_competence_gap_established": False,
        "generated_credentials_are_supply": False,
    }
    assert readiness["degraded_components"] == ["H2_not_computable", "pdf_omitted"]


def test_provided_empty_supply_map_does_not_establish_available_supply(
    tmp_path: Path,
) -> None:
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    source = db / "layer5_manifest.json"
    payload = json.loads(source.read_text(encoding="utf-8"))
    h2 = payload["hypothesis_results"]["H2"]
    h2["validated_supply_map_provided"] = True
    h2["validated_covered_demand_count"] = 0
    h2["validated_missing_demand_count"] = h2["hydronization_demand_count"]
    h2["validity_warning"] = "small_cell_stability"
    source.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _rewrite_checksums(db)
    path = _REPORT.build_publication_readiness(
        database_dir=db, reports_dir=reports,
        pdf_status={"pdf_status": "skipped"},
        generated_at="2026-10-29T12:00:00+00:00",
    )
    readiness = json.loads(path.read_text(encoding="utf-8"))
    assert readiness["claim_boundary"]["validated_supply_available"] is False
    assert _build_fixture_package(db, reports, tmp_path / "valid.zip") == 0
    readiness["claim_boundary"]["validated_supply_available"] = True
    path.write_text(json.dumps(readiness) + "\n", encoding="utf-8")
    out = tmp_path / "forged.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()


def test_report_keeps_generated_pdf_with_compressed_page_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_bytes = _pdf_with_compressed_page_objects()
    assert b"/Type /Page" not in pdf_bytes

    class Renderer:
        def __init__(self, **kwargs: object) -> None:
            pass

        def write_pdf(self, path: str) -> None:
            Path(path).write_bytes(pdf_bytes)

    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=Renderer))
    html_path, pdf_path = tmp_path / "report.html", tmp_path / "report.pdf"
    html_path.write_text("<html><body>Report</body></html>", encoding="utf-8")
    status = _REPORT.maybe_build_pdf(html_path, pdf_path)
    assert status["pdf_status"] == "generated"
    assert pdf_path.read_bytes() == pdf_bytes


def test_report_rejects_malformed_marker_bearing_pdf(tmp_path: Path) -> None:
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.7\n/Type /Page\n%%EOF\n")
    assert not _REPORT._is_genuine_pdf(path)


def test_package_rejects_readiness_hypothesis_mismatch(
    tmp_path: Path, capsys: object
) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    readiness_path = reports / "publication_readiness.json"
    payload = json.loads(readiness_path.read_text(encoding="utf-8"))
    payload["hypotheses"]["H2"] = "supported"
    readiness_path.write_text(
        json.dumps(payload, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "publication_readiness_hypothesis_mismatch:H2" in captured.err


def test_package_rejects_unsafe_public_report_terminology(
    tmp_path: Path, capsys: object
) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    report_path = reports / "morskamary_statistical_report.html"
    report_path.write_text(
        report_path.read_text(encoding="utf-8") + " competence gap ",
        encoding="utf-8",
    )
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "publication_report_prohibited_term:competence_gap" in captured.err


def test_package_rejects_invalid_publication_readiness(
    tmp_path: Path, capsys: object
) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    (reports / "publication_readiness.json").write_text(
        json.dumps({"schema_version": "1.0.0"}) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "publication_readiness_schema_validation" in captured.err


def test_package_reports_schema_invalid_blockers_without_traceback(
    tmp_path: Path, capsys: object
) -> None:
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    readiness_path = reports / "publication_readiness.json"
    payload = json.loads(readiness_path.read_text(encoding="utf-8"))
    payload["blockers"] = 1
    readiness_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "publication_readiness_schema_validation:" in captured.err
    assert "release ZIP was not created" in captured.err
    assert "Traceback" not in captured.err


def test_package_reports_invalid_utf8_readiness_without_traceback(
    tmp_path: Path, capsys: object
) -> None:
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    (reports / "publication_readiness.json").write_bytes(b"{\xff}\n")
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "malformed_publication_readiness:" in captured.err
    assert "release ZIP was not created" in captured.err
    assert "Traceback" not in captured.err


def test_package_fails_when_required_csv_missing(tmp_path: Path) -> None:
    """Missing required Layer 5 artifacts must fail non-zero."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    (db / "learning_outcomes.csv").unlink()
    (db / "credential_translation_eqf4_7.csv").unlink()
    out = tmp_path / "pkg_fail.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        *_required_source_args(db),
    ])
    assert rc == 1, "expected non-zero exit when required artifacts are missing"
    assert not out.exists(), "ZIP must not be written when pre-flight fails"


def test_package_rejects_stale_current_run_id(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _stamp_current_run_id(db, "RUN-OLDER")
    out = tmp_path / "pkg.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        "--current-run-id", "RUN-NEW",
        *_required_source_args(db),
    ])
    assert rc == 1
    assert not out.exists()


def test_report_rejects_stale_current_run_id(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _stamp_current_run_id(db, "RUN-OLDER")
    rc = _REPORT.main([
        "--database-dir", str(db),
        "--output-dir", str(reports),
        "--formats", "html",
        "--current-run-id", "RUN-NEW",
    ])
    assert rc == 1


@pytest.mark.parametrize(
    "corruption",
    [
        "missing", "malformed", "empty_object", "unknown_evidence",
        "missing_run", "invalid_time", "wrong_endpoint", "duplicate_observation",
    ],
)
def test_package_rejects_missing_or_malformed_observation_timeline(
    tmp_path: Path, corruption: str
) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    timeline = db / EVIDENCE_OBSERVATIONS_JSONL
    if corruption == "missing":
        timeline.unlink()
    elif corruption == "malformed":
        timeline.write_text("{not json\n", encoding="utf-8")
    elif corruption == "empty_object":
        timeline.write_text("{}\n", encoding="utf-8")
    else:
        observation = json.loads(timeline.read_text(encoding="utf-8"))
        if corruption == "unknown_evidence":
            observation["evidence_id"] = "not-retained"
        elif corruption == "missing_run":
            del observation["run_id"]
        elif corruption == "invalid_time":
            observation["observed_at_utc"] = "not-a-timestamp"
        elif corruption == "wrong_endpoint":
            observation["observed_at_utc"] = "2026-07-02T00:00:00+00:00"
        payload = json.dumps(observation) + "\n"
        if corruption == "duplicate_observation":
            payload += payload
        timeline.write_text(payload, encoding="utf-8")
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        *_required_source_args(db),
    ])
    assert rc == 1
    assert not out.exists()


def test_package_rejects_false_checksum(tmp_path: Path) -> None:
    """A syntactically valid but incorrect checksum must fail preflight."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    # Corrupt the checksum file with a wrong digest.
    (db / "_checksums.sha256").write_text(
        "0" * 64 + "  evidence_records.csv\n", encoding="utf-8"
    )
    out = tmp_path / "pkg.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        *_required_source_args(db),
    ])
    assert rc == 1
    assert not out.exists()


def test_package_rejects_missing_csv_columns(tmp_path: Path) -> None:
    """CSVs with wrong headers must fail preflight."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    # Overwrite a required CSV with a wrong header and recompute checksums.
    (db / "evidence_records.csv").write_text(
        "wrong_col\nval\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        *_required_source_args(db),
    ])
    assert rc == 1
    assert not out.exists()


def test_package_allows_byte_empty_null_result_jsonl_tables(
    tmp_path: Path,
) -> None:
    """Null-result projections are valid only when their JSONL is byte-empty."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    for name in ALLOW_EMPTY_JSONL:
        (db / name).write_text("", encoding="utf-8")
        csv_name = name.removesuffix(".jsonl") + ".csv"
        if csv_name in CSV_REQUIRED_COLUMNS:
            _write_csv_rows(
                db / csv_name,
                CSV_REQUIRED_COLUMNS[csv_name],
                [],
            )
    _sync_schema_v2_manifest_counts(db)
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 0
    assert out.exists()


def test_package_rejects_whitespace_only_allowed_empty_jsonl(
    tmp_path: Path,
) -> None:
    """An allowed-empty projection must hold zero bytes, not blank lines."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    (db / "canonical_competences.jsonl").write_text(
        "\n   \n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()


def test_package_rejects_schema_v2_row_missing_required_field(
    tmp_path: Path,
) -> None:
    """A partially populated v2 row cannot bypass required-field validation."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    jsonl_path = db / "competence_candidates.jsonl"
    payload = json.loads(jsonl_path.read_text(encoding="utf-8"))
    del payload["candidate_definition"]
    jsonl_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()


def test_package_reports_physical_csv_line_for_schema_failure(
    tmp_path: Path, capsys: object
) -> None:
    """Schema diagnostics retain the physical CSV line after blank records."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    candidate_path = db / "competence_candidates.csv"
    rows = list(csv.DictReader(candidate_path.open(encoding="utf-8")))
    assert rows
    rows[0]["candidate_definition"] = ""
    _write_csv_rows(
        candidate_path,
        CSV_REQUIRED_COLUMNS[candidate_path.name],
        [dict(rows[0])],
    )
    header, separator, payload = candidate_path.read_text(
        encoding="utf-8"
    ).partition("\n")
    assert separator
    candidate_path.write_text(
        f"{header}\n\n{payload}", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_empty_required_field:"
        "competence_candidates.csv:L3:candidate_definition"
    ) in captured.err


def test_package_rejects_surplus_csv_values_with_physical_line(
    tmp_path: Path, capsys: object
) -> None:
    """CSV values without a header are rejected instead of being discarded."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    candidate_path = db / "competence_candidates.csv"
    candidate_path.write_text(
        candidate_path.read_text(encoding="utf-8").rstrip("\n")
        + ",surplus-value\n",
        encoding="utf-8",
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "csv_surplus_values:competence_candidates.csv:L2" in captured.err


def test_package_rejects_duplicate_csv_headers_on_header_line(
    tmp_path: Path, capsys: object
) -> None:
    """Duplicate header names cannot be silently overwritten by DictReader."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    candidate_path = db / "competence_candidates.csv"
    header, separator, payload = candidate_path.read_text(
        encoding="utf-8"
    ).partition("\n")
    assert separator
    headers = next(csv.reader([header]))
    headers[1] = headers[0]
    candidate_path.write_text(
        ",".join(headers) + "\n" + payload, encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "csv_duplicate_headers:competence_candidates.csv:L1:candidate_id"
    ) in captured.err


def test_package_applies_full_draft_schema_to_jsonl_rows(
    tmp_path: Path, capsys: object
) -> None:
    """A JSONL scalar type error cannot pass the required-column checks."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    jsonl_path = db / "competence_candidates.jsonl"
    payload = json.loads(jsonl_path.read_text(encoding="utf-8"))
    payload["exact_span_start_offset"] = "not-an-integer"
    jsonl_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_schema_validation:competence_candidates.jsonl:L1:"
        "exact_span_start_offset:type"
    ) in captured.err


@pytest.mark.parametrize("literal", ("NaN", "Infinity", "-Infinity", "1e9999"))
def test_package_rejects_nonfinite_jsonl_numbers(
    tmp_path: Path, capsys: object, literal: str
) -> None:
    """JSONL must reject non-standard and overflowed non-finite numbers."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    jsonl_path = db / "semantic_signals.jsonl"
    serialized = jsonl_path.read_text(encoding="utf-8")
    updated = re.sub(
        r'("confidence_score": )[^,}]+',
        rf"\g<1>{literal}",
        serialized,
    )
    assert updated != serialized
    jsonl_path.write_text(updated, encoding="utf-8")
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "nonfinite_jsonl_number:semantic_signals.jsonl:L1:"
    ) in captured.err


def test_package_rejects_nonfinite_csv_numbers(
    tmp_path: Path, capsys: object
) -> None:
    """CSV coercion must fail closed rather than retain an IEEE non-finite."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    csv_path = db / "semantic_signals.csv"
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    rows[0]["confidence_score"] = "NaN"
    _write_csv_rows(
        csv_path,
        CSV_REQUIRED_COLUMNS[csv_path.name],
        [dict(row) for row in rows],
    )
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_nonfinite_number:"
        "semantic_signals.csv:L2:confidence_score"
    ) in captured.err


def test_package_requires_utc_source_provenance_timestamps(
    tmp_path: Path, capsys: object
) -> None:
    """Evidence-fragment provenance timestamps are explicitly UTC records."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _update_schema_v2_first_row(
        db,
        "evidence_fragments",
        {"source_retrieved_at_utc": "2026-07-10T01:00:00+01:00"},
    )
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_invalid_source_retrieved_at_utc:"
        "evidence_fragments.csv:L2:source_retrieved_at_utc"
    ) in captured.err


def test_package_rejects_blank_reason_and_non_utc_decision_time(
    tmp_path: Path, capsys: object
) -> None:
    """Published decisions retain the runtime audit-field requirements."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    _update_schema_v2_first_row(
        db,
        "validation_decisions",
        {
            "decision_reason": "",
            "decision_at_utc": "2026-07-10T01:00:00+01:00",
        },
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_empty_required_field:"
        "validation_decisions.csv:L2:decision_reason"
    ) in captured.err
    assert (
        "schema_v2_invalid_decision_at_utc:"
        "validation_decisions.csv:L2:decision_at_utc"
    ) in captured.err


def test_package_rejects_broken_schema_v2_foreign_keys(
    tmp_path: Path,
) -> None:
    """Both package projections must retain the fragment-to-signal link."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    csv_path = db / "semantic_signals.csv"
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    assert rows
    rows[0]["fragment_id"] = "fragment:missing"
    _write_csv_rows(
        csv_path,
        CSV_REQUIRED_COLUMNS[csv_path.name],
        [dict(row) for row in rows],
    )
    jsonl_path = db / "semantic_signals.jsonl"
    payload = json.loads(jsonl_path.read_text(encoding="utf-8"))
    payload["fragment_id"] = "fragment:missing"
    jsonl_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()


def test_package_rejects_schema_v2_projection_key_mismatch(
    tmp_path: Path, capsys: object
) -> None:
    """Every schema-v2 primary key is retained in both package projections."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    candidate_path = db / "competence_candidates.csv"
    rows = list(csv.DictReader(candidate_path.open(encoding="utf-8")))
    assert rows
    second_candidate = dict(rows[0])
    second_candidate["candidate_id"] = "candidate:csv-only"
    _write_csv_rows(
        candidate_path,
        CSV_REQUIRED_COLUMNS[candidate_path.name],
        [dict(rows[0]), second_candidate],
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_cross_projection_missing_jsonl_key:"
        "competence_candidates:csv:L3"
    ) in captured.err


def test_package_rejects_projection_evidence_ids_mismatch(
    tmp_path: Path, capsys: object
) -> None:
    """Decision evidence IDs cannot differ between CSV and JSONL projections."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    decision_path = db / "validation_decisions.jsonl"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    decision["evidence_ids"] = "E-0001|"
    decision_path.write_text(
        json.dumps(decision, sort_keys=True) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_cross_projection_value_mismatch:"
        "validation_decisions:evidence_ids:csv:L2:jsonl:L1"
    ) in captured.err


def test_package_rejects_stale_schema_v2_manifest_count(
    tmp_path: Path, capsys: object
) -> None:
    """Manifested schema-v2 row counts cannot diverge from either projection."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    manifest_path = db / "cumulative_database_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["counts"]["competence_candidates"] = 0
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_manifest_count_mismatch:"
        "cumulative_database_manifest.json:competence_candidates:"
        "manifest=0:csv=1:jsonl=1"
    ) in captured.err


def test_package_rejects_canonical_rows_without_validation_decisions(
    tmp_path: Path,
) -> None:
    """Canonical promotion cannot bypass a retained validation decision."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    canonical = _schema_v2_rows()["canonical_competences"]
    _write_csv_rows(
        db / "canonical_competences.csv",
        CSV_REQUIRED_COLUMNS["canonical_competences.csv"],
        [canonical],
    )
    (db / "canonical_competences.jsonl").write_text(
        json.dumps(canonical) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()


def test_package_requires_canonical_label_to_match_decision(
    tmp_path: Path, capsys: object
) -> None:
    """An accepted decision's label binds the promoted canonical row."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    canonical_path = db / "canonical_competences.csv"
    canonical_rows = list(csv.DictReader(canonical_path.open(encoding="utf-8")))
    assert canonical_rows
    canonical_rows[0]["preferred_label"] = "A different competence"
    _write_csv_rows(
        canonical_path,
        CSV_REQUIRED_COLUMNS[canonical_path.name],
        [dict(canonical_rows[0])],
    )
    canonical_jsonl_path = db / "canonical_competences.jsonl"
    canonical = json.loads(canonical_jsonl_path.read_text(encoding="utf-8"))
    canonical["preferred_label"] = "A different competence"
    canonical_jsonl_path.write_text(
        json.dumps(canonical, sort_keys=True) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "canonical_competences.csv:L2:canonical_label"
    ) in captured.err


def test_package_requires_semantic_phrase_to_remain_in_fragment(
    tmp_path: Path, capsys: object
) -> None:
    """A semantic signal remains bound to the retained fragment content."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    semantic_path = db / "semantic_signals.csv"
    semantic_rows = list(csv.DictReader(semantic_path.open(encoding="utf-8")))
    assert semantic_rows
    semantic_rows[0]["matched_phrase"] = "unlinked phrase"
    _write_csv_rows(
        semantic_path,
        CSV_REQUIRED_COLUMNS[semantic_path.name],
        [dict(semantic_rows[0])],
    )
    semantic_jsonl_path = db / "semantic_signals.jsonl"
    semantic = json.loads(semantic_jsonl_path.read_text(encoding="utf-8"))
    semantic["matched_phrase"] = "unlinked phrase"
    semantic_jsonl_path.write_text(
        json.dumps(semantic, sort_keys=True) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "semantic_signals.csv:L2:matched_phrase"
    ) in captured.err


def test_package_requires_fragment_context_offsets_and_surface_hash(
    tmp_path: Path, capsys: object
) -> None:
    """Fragment coordinates and surface hash remain bound to semantic context."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _update_schema_v2_first_row(
        db,
        "evidence_fragments",
        {"span_end_offset": 13},
    )
    _update_schema_v2_first_row(
        db,
        "competence_candidates",
        {"exact_span_end_offset": 13},
    )
    _update_schema_v2_first_row(
        db,
        "semantic_signals",
        {"context_text": "marine craft"},
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "semantic_signals.csv:L2:fragment_context_offsets"
    ) in captured.err
    assert (
        "schema_v2_lineage_mismatch:"
        "semantic_signals.csv:L2:surface_text_hash"
    ) in captured.err


@pytest.mark.parametrize(
    ("field_name", "value"),
    (
        ("exact_evidence_span", "unlinked evidence span"),
        ("exact_span_start_offset", 1),
        ("exact_span_end_offset", 11),
    ),
)
def test_package_requires_candidate_span_to_match_selected_fragment(
    tmp_path: Path,
    capsys: object,
    field_name: str,
    value: str | int,
) -> None:
    """Candidate exact spans cannot diverge from their selected fragment."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _update_schema_v2_first_row(
        db,
        "competence_candidates",
        {field_name: value},
    )
    _rewrite_checksums(db)
    out = tmp_path / f"pkg-{field_name}.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "competence_candidates.csv:L2:selected_fragment_content"
    ) in captured.err


def test_package_recomputes_fragment_provenance_preimage_and_hash(
    tmp_path: Path, capsys: object
) -> None:
    """Direct provenance fields cannot diverge from published identifiers."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _update_schema_v2_first_row(
        db,
        "evidence_fragments",
        {
            "source_provider_id": "tampered-source-id",
            "provenance_hash": "0" * 64,
        },
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "evidence_fragments.csv:L2:source_provenance_id"
    ) in captured.err
    assert (
        "schema_v2_lineage_mismatch:"
        "evidence_fragments.csv:L2:provenance_hash"
    ) in captured.err


@pytest.mark.parametrize(
    ("entity_name", "field_name", "value", "expected_issue"),
    (
        (
            "semantic_signals",
            "signal_id",
            "signal:tampered",
            "semantic_signals.csv:L2:signal_id",
        ),
        (
            "evidence_fragments",
            "fragment_id",
            "fragment:tampered",
            "evidence_fragments.csv:L2:fragment_id",
        ),
        (
            "competence_candidates",
            "candidate_id",
            "candidate:tampered",
            "competence_candidates.csv:L2:candidate_id",
        ),
    ),
)
def test_package_rejects_tampered_deterministic_v2_identities(
    tmp_path: Path,
    capsys: object,
    entity_name: str,
    field_name: str,
    value: str,
    expected_issue: str,
) -> None:
    """Release preflight re-derives every published v2 identity preimage."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _update_schema_v2_first_row(db, entity_name, {field_name: value})
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert f"schema_v2_lineage_mismatch:{expected_issue}" in captured.err


def test_package_rejects_forged_canonical_id_before_missing_decision_return(
    tmp_path: Path, capsys: object
) -> None:
    """Canonical IDs are re-derived even when the decision reference is broken."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    canonical = _schema_v2_rows()["canonical_competences"]
    canonical.update(
        {
            "canonical_competence_id": "canonical:forged",
            "validation_decision_id": "decision:missing",
        }
    )
    _write_csv_rows(
        db / "canonical_competences.csv",
        CSV_REQUIRED_COLUMNS["canonical_competences.csv"],
        [canonical],
    )
    (db / "canonical_competences.jsonl").write_text(
        json.dumps(canonical, sort_keys=True) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "canonical_competences.csv:L2:canonical_competence_id"
    ) in captured.err


def test_package_requires_assignment_semantic_context_and_label_guard(
    tmp_path: Path, capsys: object
) -> None:
    """Assignments and canonical labels remain grounded in semantic evidence."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    _update_schema_v2_first_row(
        db,
        "sector_competence_assignments",
        {"sector": "not-in-signal"},
    )
    _update_schema_v2_first_row(
        db,
        "validation_decisions",
        {"canonical_label": "Crossref: marine skill"},
    )
    _update_schema_v2_first_row(
        db,
        "canonical_competences",
        {"preferred_label": "Crossref: marine skill"},
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "sector_competence_assignments.csv:L2:semantic_context"
    ) in captured.err
    assert (
        "schema_v2_lineage_mismatch:"
        "canonical_competences.csv:L2:canonical_label_guard:"
        "provider_metadata_prefix"
    ) in captured.err


def test_package_rejects_assignment_classification_outside_candidate_context(
    tmp_path: Path, capsys: object
) -> None:
    """Assignments cannot substitute a valid but unlinked sector/axis pair."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    _update_schema_v2_first_row(
        db,
        "sector_competence_assignments",
        {
            "sector": "shipping",
            "axis_group": "MARITIME",
            "axis_code": "T",
        },
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "sector_competence_assignments.csv:L2:semantic_context"
    ) in captured.err


def test_package_requires_all_candidate_fragments_and_bound_assignments(
    tmp_path: Path, capsys: object
) -> None:
    """Candidate aggregates and active decisions retain every bound context."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    rows = _schema_v2_rows()
    second_fragment, second_signal = _additional_fixture_signal_component(
        rows,
        sector="shipping",
        axis_group="MARITIME",
        axis_code="T",
    )
    _append_schema_v2_row(db, "evidence_fragments", second_fragment)
    _append_schema_v2_row(db, "semantic_signals", second_signal)
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "competence_candidates.csv:L2:fragment_ids"
    ) in captured.err

    references = "|".join(
        sorted(
            {
                str(rows["evidence_fragments"]["fragment_id"]),
                str(second_fragment["fragment_id"]),
            }
        )
    )
    provenance_ids = "|".join(
        sorted(
            {
                str(rows["evidence_fragments"]["source_provenance_id"]),
                str(second_fragment["source_provenance_id"]),
            }
        )
    )
    _update_schema_v2_first_row(
        db,
        "competence_candidates",
        {
            "fragment_ids": references,
            "source_provenance_ids": provenance_ids,
        },
    )
    _write_schema_v2_decision_chain(db)
    _update_schema_v2_first_row(
        db,
        "validation_decisions",
        {
            "fragment_ids": references,
            "source_provenance_ids": provenance_ids,
        },
    )
    _rewrite_checksums(db)
    assert _build_fixture_package(db, reports, out) == 1
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "validation_decisions.csv:L2:sector_competence_assignments"
    ) in captured.err


def test_package_rejects_promotions_from_superseded_decisions(
    tmp_path: Path, capsys: object
) -> None:
    """Canonical rows and assignments cannot retain inactive decisions."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    superseding = dict(_schema_v2_rows()["validation_decisions"])
    superseding.update(
        {
            "validation_decision_id": "decision:replacement",
            "decision_status": "review_required",
            "superseded_validation_decision_id": "decision:test",
            "decision_reason": "Replaces the earlier decision.",
        }
    )
    _append_schema_v2_row(db, "validation_decisions", superseding)
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "canonical_competences.csv:L2:inactive_validation_decision_id"
    ) in captured.err
    assert (
        "schema_v2_lineage_mismatch:"
        "sector_competence_assignments.csv:L2:inactive_validation_decision_id"
    ) in captured.err


def test_package_rejects_invalid_supersession_links(
    tmp_path: Path, capsys: object
) -> None:
    """Supersession cannot self-reference or cross candidate lineage."""
    scenarios = (
        (
            "self",
            "superseded_validation_decision_self_reference",
        ),
        (
            "cross-candidate",
            "superseded_validation_decision_target_candidate",
        ),
    )
    for scenario, expected_issue in scenarios:
        db = tmp_path / f"db-{scenario}"
        reports = tmp_path / f"reports-{scenario}"
        _write_min_bundle(db, reports)
        _write_schema_v2_decision_chain(db)
        if scenario == "self":
            _update_schema_v2_first_row(
                db,
                "validation_decisions",
                {"superseded_validation_decision_id": "decision:test"},
            )
        else:
            cross_candidate = dict(_schema_v2_rows()["validation_decisions"])
            cross_candidate.update(
                {
                    "validation_decision_id": "decision:cross-candidate",
                    "target_candidate_id": "candidate:other",
                    "decision_status": "review_required",
                    "superseded_validation_decision_id": "decision:test",
                    "decision_reason": "Invalid cross-candidate fixture.",
                }
            )
            _append_schema_v2_row(db, "validation_decisions", cross_candidate)
        _rewrite_checksums(db)
        out = tmp_path / f"pkg-{scenario}.zip"
        assert _build_fixture_package(db, reports, out) == 1
        assert not out.exists()
        captured = capsys.readouterr()  # type: ignore[attr-defined]
        assert (
            "schema_v2_lineage_mismatch:validation_decisions.csv:"
            f"L{2 if scenario == 'self' else 3}:{expected_issue}"
        ) in captured.err


def test_package_rejects_superseding_decision_that_is_not_later(
    tmp_path: Path, capsys: object
) -> None:
    """A replacement decision must carry a strictly later UTC timestamp."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    replacement = dict(_schema_v2_rows()["validation_decisions"])
    replacement.update(
        {
            "validation_decision_id": "decision:replacement",
            "canonical_label": "",
            "decision_status": "review_required",
            "decision_reason": "Equal-time replacement is invalid.",
            "superseded_validation_decision_id": "decision:test",
        }
    )
    _append_schema_v2_row(db, "validation_decisions", replacement)
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "validation_decisions.csv:L3:"
        "superseding_validation_decision_not_later"
    ) in captured.err


@pytest.mark.parametrize(
    ("scenario", "expected_issue"),
    (
        ("cycle", "supersession_cycle"),
        ("multiple-active", "multiple_active_validation_decisions"),
    ),
)
def test_package_rejects_supersession_cycles_and_multiple_active_decisions(
    tmp_path: Path,
    capsys: object,
    scenario: str,
    expected_issue: str,
) -> None:
    """A candidate can have one acyclic active validation decision at most."""
    db = tmp_path / f"db-{scenario}"
    reports = tmp_path / f"reports-{scenario}"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    replacement = dict(_schema_v2_rows()["validation_decisions"])
    replacement.update(
        {
            "validation_decision_id": "decision:replacement",
            "decision_status": "review_required",
            "decision_reason": "Fixture review replacement.",
            "superseded_validation_decision_id": (
                "decision:test" if scenario == "cycle" else ""
            ),
        }
    )
    _append_schema_v2_row(db, "validation_decisions", replacement)
    if scenario == "cycle":
        _update_schema_v2_first_row(
            db,
            "validation_decisions",
            {"superseded_validation_decision_id": "decision:replacement"},
        )
    _rewrite_checksums(db)

    out = tmp_path / f"pkg-{scenario}.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert f"validation_decisions.csv:L{3 if scenario == 'multiple-active' else 2}:" in captured.err
    assert expected_issue in captured.err


@pytest.mark.parametrize(
    "evidence_ids",
    (
        "E-OTHER",
        "E-0001|E-OTHER",
        "|",
        " E-0001 ",
        "E-0001|E-0001",
    ),
)
def test_package_rejects_assignment_evidence_unlinked_from_candidate(
    tmp_path: Path,
    evidence_ids: str,
    capsys: object,
) -> None:
    """Assignments retain their source candidate's nonempty evidence lineage."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)

    evidence_csv_path = db / "evidence_records.csv"
    evidence_rows = list(
        csv.DictReader(evidence_csv_path.open(encoding="utf-8"))
    )
    assert evidence_rows
    other_evidence = dict(evidence_rows[0])
    other_evidence["evidence_id"] = "E-OTHER"
    _write_csv_rows(
        evidence_csv_path,
        CSV_REQUIRED_COLUMNS[evidence_csv_path.name],
        [dict(evidence_rows[0]), other_evidence],
    )
    with (db / "evidence_records.jsonl").open(
        "a", encoding="utf-8"
    ) as handle:
        handle.write(json.dumps(other_evidence, sort_keys=True) + "\n")

    _update_schema_v2_first_row(
        db,
        "sector_competence_assignments",
        {"evidence_ids": evidence_ids},
    )

    _rewrite_checksums(db)
    out = tmp_path / f"pkg-{evidence_ids.replace('|', 'pipe')}.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "sector_competence_assignments.csv:L2:evidence_ids"
    ) in captured.err


def test_package_allows_immutable_decision_snapshot_subset_of_candidate(
    tmp_path: Path,
) -> None:
    """A decision retains its original evidence snapshot after aggregation grows."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    rows = _schema_v2_rows()
    second_fragment, second_signal = _additional_fixture_signal_component(rows)
    _append_schema_v2_row(db, "evidence_fragments", second_fragment)
    _append_schema_v2_row(db, "semantic_signals", second_signal)

    candidate_path = db / "competence_candidates.csv"
    candidate_rows = list(csv.DictReader(candidate_path.open(encoding="utf-8")))
    assert candidate_rows
    candidate_rows[0]["fragment_ids"] = "|".join(
        sorted(
            {
                str(rows["evidence_fragments"]["fragment_id"]),
                str(second_fragment["fragment_id"]),
            }
        )
    )
    candidate_rows[0]["source_provenance_ids"] = "|".join(
        sorted(
            {
                str(rows["evidence_fragments"]["source_provenance_id"]),
                str(second_fragment["source_provenance_id"]),
            }
        )
    )
    _write_csv_rows(
        candidate_path,
        CSV_REQUIRED_COLUMNS[candidate_path.name],
        [dict(candidate_rows[0])],
    )
    candidate_jsonl_path = db / "competence_candidates.jsonl"
    candidate = json.loads(candidate_jsonl_path.read_text(encoding="utf-8"))
    candidate["fragment_ids"] = candidate_rows[0]["fragment_ids"]
    candidate["source_provenance_ids"] = candidate_rows[0][
        "source_provenance_ids"
    ]
    candidate_jsonl_path.write_text(
        json.dumps(candidate, sort_keys=True) + "\n", encoding="utf-8"
    )
    _write_schema_v2_decision_chain(db)
    _write_canonical_derived_demand(db)
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 0
    assert out.exists()


@pytest.mark.parametrize(
    ("field_name", "value"),
    (
        ("evidence_ids", "E-OTHER"),
        ("fragment_ids", "fragment:missing"),
        ("source_provenance_ids", "prov:missing"),
    ),
)
def test_package_rejects_decision_snapshot_unlinked_from_candidate(
    tmp_path: Path,
    capsys: object,
    field_name: str,
    value: str,
) -> None:
    """Immutable decision snapshots must resolve to the retained candidate chain."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    _update_schema_v2_first_row(
        db, "validation_decisions", {field_name: value}
    )
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        f"validation_decisions.csv:L2:{field_name}"
    ) in captured.err


def test_package_rejects_snapshot_evidence_retrieved_after_decision(
    tmp_path: Path, capsys: object
) -> None:
    """A decision cannot cite an evidence snapshot retrieved after its timestamp."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    _update_schema_v2_first_row(
        db,
        "validation_decisions",
        {"decision_at_utc": "2026-07-09T00:00:00+00:00"},
    )
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "validation_decisions.csv:L2:source_retrieved_at_utc"
    ) in captured.err


def test_package_accepts_later_unreviewed_candidate_context_outside_decision_snapshot(
    tmp_path: Path, capsys: object
) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    rows = _schema_v2_rows()
    second_fragment, second_signal = _additional_fixture_signal_component(
        rows,
        sector="coastal_tourism",
        axis_group="MARITIME",
        axis_code="T",
    )
    rows["evidence_fragments_extra"] = second_fragment  # keep local reference only
    rows["semantic_signals_extra"] = second_signal
    candidate_path = db / "competence_candidates.csv"
    candidate_rows = list(csv.DictReader(candidate_path.open(encoding="utf-8")))
    candidate_rows[0]["fragment_ids"] = "|".join(
        sorted(
            {
                candidate_rows[0]["fragment_ids"],
                str(second_fragment["fragment_id"]),
            }
        )
    )
    candidate_rows[0]["source_provenance_ids"] = "|".join(
        sorted(
            {
                candidate_rows[0]["source_provenance_ids"],
                str(second_fragment["source_provenance_id"]),
            }
        )
    )
    _write_csv_rows(
        candidate_path,
        CSV_REQUIRED_COLUMNS[candidate_path.name],
        [dict(candidate_rows[0])],
    )
    candidate_jsonl_path = db / "competence_candidates.jsonl"
    candidate = json.loads(candidate_jsonl_path.read_text(encoding="utf-8"))
    candidate["fragment_ids"] = candidate_rows[0]["fragment_ids"]
    candidate["source_provenance_ids"] = candidate_rows[0]["source_provenance_ids"]
    candidate_jsonl_path.write_text(
        json.dumps(candidate, sort_keys=True) + "\n", encoding="utf-8"
    )
    _append_schema_v2_row(db, "evidence_fragments", second_fragment)
    _append_schema_v2_row(db, "semantic_signals", second_signal)
    _rewrite_checksums(db)

    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 0
    assert out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "schema_v2_lineage_mismatch" not in captured.err


def test_package_rejects_legacy_metadata_projection_mismatch(
    tmp_path: Path,
) -> None:
    """The CSV and JSONL compatibility views share ID-keyed metadata."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    jsonl_path = db / "derived_competence_demands.jsonl"
    payload = json.loads(jsonl_path.read_text(encoding="utf-8"))
    payload["evidence_ids"] = "E-OTHER"
    jsonl_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()


def test_package_accepts_and_verifies_canonical_derived_demand_lineage(
    tmp_path: Path, capsys: object
) -> None:
    """A canonical Layer-4 view must retain its accepted v2 provenance."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    chain = _schema_v2_rows()
    canonical = chain["canonical_competences"]
    candidate = chain["competence_candidates"]
    assignment = chain["sector_competence_assignments"]
    demand = {
        "competence_demand_id": "cd:test",
        "competence_label": canonical["preferred_label"],
        "competence_definition": canonical["canonical_definition"],
        "view_kind": "accepted_canonical_lineage_view",
        "scientific_status": "validated_canonical_competence",
        "canonical_competence_id": canonical["canonical_competence_id"],
        "validation_decision_ids": canonical["validation_decision_id"],
        "source_candidate_ids": candidate["candidate_id"],
        "assignment_ids": assignment["assignment_id"],
        "sector": "ports",
        "axis_group": "MARINE",
        "axis_code": "M",
        "demand_strength_score": "0.55",
        "evidence_ids": "E-0001",
        "manual_review_status": "manually_reviewed",
    }
    fieldnames = tuple(
        dict.fromkeys(
            [
                *CSV_REQUIRED_COLUMNS["derived_competence_demands.csv"],
                "competence_definition",
                "canonical_competence_id",
                "validation_decision_ids",
                "source_candidate_ids",
                "assignment_ids",
                "axis_code",
                "manual_review_status",
            ]
        )
    )
    _write_csv_rows(db / "derived_competence_demands.csv", fieldnames, [demand])
    (db / "derived_competence_demands.jsonl").write_text(
        json.dumps(demand, sort_keys=True) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)

    valid_out = tmp_path / "valid.zip"
    assert _build_fixture_package(db, reports, valid_out) == 0
    assert valid_out.exists()

    demand["assignment_ids"] = "assignment:forged"
    _write_csv_rows(db / "derived_competence_demands.csv", fieldnames, [demand])
    (db / "derived_competence_demands.jsonl").write_text(
        json.dumps(demand, sort_keys=True) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    invalid_out = tmp_path / "invalid.zip"
    assert _build_fixture_package(db, reports, invalid_out) == 1
    assert not invalid_out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "derived_demand_canonical_lineage_mismatch:"
        "derived_competence_demands.csv:L2:assignment_ids"
    ) in captured.err
    assert (
        "derived_demand_canonical_lineage_mismatch:"
        "derived_competence_demands.jsonl:L1:assignment_ids"
    ) in captured.err


def test_package_requires_every_accepted_assignment_context_projection(
    tmp_path: Path, capsys: object
) -> None:
    """An accepted assignment cannot be silently omitted from Layer 4."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    _rewrite_checksums(db)

    out = tmp_path / "missing-projection.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "derived_demand_canonical_lineage_missing_projection:"
        "derived_competence_demands.csv:"
    ) in captured.err
    assert (
        "derived_demand_canonical_lineage_missing_projection:"
        "derived_competence_demands.jsonl:"
    ) in captured.err


@pytest.mark.parametrize(
    ("field_name", "value", "expected_field"),
    (
        ("assignment_ids", "assignment:test|assignment:test", "assignment_ids"),
        ("assignment_ids", " assignment:test ", "assignment_ids"),
        (
            "view_kind",
            " accepted_canonical_lineage_view ",
            "view_kind",
        ),
    ),
)
def test_package_rejects_noncanonical_derived_lineage_serialization(
    tmp_path: Path,
    capsys: object,
    field_name: str,
    value: str,
    expected_field: str,
) -> None:
    """Canonical Layer-4 provenance must retain exact deterministic syntax."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _write_schema_v2_decision_chain(db)
    _write_canonical_derived_demand(db)
    _update_canonical_derived_demand(db, {field_name: value})
    _rewrite_checksums(db)

    out = tmp_path / "noncanonical-lineage.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "derived_demand_canonical_lineage_mismatch:"
        f"derived_competence_demands.csv:L2:{expected_field}"
    ) in captured.err
    assert (
        "derived_demand_canonical_lineage_mismatch:"
        f"derived_competence_demands.jsonl:L1:{expected_field}"
    ) in captured.err


def test_package_uses_runtime_lower_not_casefold_for_canonical_links(
    tmp_path: Path, capsys: object
) -> None:
    """Unicode casefold-only label equality must not forge a canonical link."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    rows = _schema_v2_rows()
    canonical = rows["canonical_competences"]
    assignment = rows["sector_competence_assignments"]
    canonical["preferred_label"] = "Straße"
    canonical["canonical_competence_id"] = (
        _PACKAGE._expected_canonical_competence_id(canonical)
    )
    assignment["canonical_competence_id"] = canonical["canonical_competence_id"]
    rows["validation_decisions"]["canonical_label"] = "STRASSE"
    _write_schema_v2_decision_chain(db)
    _update_schema_v2_first_row(db, "canonical_competences", canonical)
    _update_schema_v2_first_row(
        db,
        "validation_decisions",
        {"canonical_label": "STRASSE"},
    )
    _update_schema_v2_first_row(
        db,
        "sector_competence_assignments",
        {"canonical_competence_id": canonical["canonical_competence_id"]},
    )
    _write_canonical_derived_demand(db, schema_rows=rows)
    _rewrite_checksums(db)

    out = tmp_path / "unicode-label-link.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "schema_v2_lineage_mismatch:"
        "canonical_competences.csv:L2:canonical_label"
    ) in captured.err


def test_package_allows_shared_signal_id_for_distinct_fragments(
    tmp_path: Path,
) -> None:
    """One candidate aggregates all fragment pairs for its shared signal ID."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    rows = _schema_v2_rows()
    second_fragment, second_signal = _additional_fixture_signal_component(rows)
    for entity_name, row in (
        ("evidence_fragments", second_fragment),
        ("semantic_signals", second_signal),
    ):
        _append_schema_v2_row(db, entity_name, row)
    candidate_path = db / "competence_candidates.csv"
    candidate_rows = list(csv.DictReader(candidate_path.open(encoding="utf-8")))
    assert candidate_rows
    candidate_rows[0]["fragment_ids"] = "|".join(
        sorted(
            {
                str(rows["evidence_fragments"]["fragment_id"]),
                str(second_fragment["fragment_id"]),
            }
        )
    )
    candidate_rows[0]["source_provenance_ids"] = "|".join(
        sorted(
            {
                str(rows["evidence_fragments"]["source_provenance_id"]),
                str(second_fragment["source_provenance_id"]),
            }
        )
    )
    _write_csv_rows(
        candidate_path,
        CSV_REQUIRED_COLUMNS[candidate_path.name],
        [dict(candidate_rows[0])],
    )
    candidate_jsonl_path = db / "competence_candidates.jsonl"
    candidate = json.loads(candidate_jsonl_path.read_text(encoding="utf-8"))
    candidate["fragment_ids"] = candidate_rows[0]["fragment_ids"]
    candidate["source_provenance_ids"] = candidate_rows[0][
        "source_provenance_ids"
    ]
    candidate_jsonl_path.write_text(
        json.dumps(candidate, sort_keys=True) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 0
    assert out.exists()


def test_package_rejects_unknown_superseded_validation_decision(
    tmp_path: Path,
) -> None:
    """A populated superseded-decision reference is a validation-decision FK."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    decision = _schema_v2_rows()["validation_decisions"]
    decision["superseded_validation_decision_id"] = "decision:missing"
    _write_csv_rows(
        db / "validation_decisions.csv",
        CSV_REQUIRED_COLUMNS["validation_decisions.csv"],
        [decision],
    )
    (db / "validation_decisions.jsonl").write_text(
        json.dumps(decision) + "\n", encoding="utf-8"
    )
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()


def test_package_rejects_demand_without_supporting_evidence_ids(tmp_path: Path) -> None:
    """Derived demands without supporting evidence IDs must fail preflight."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    rows = list(csv.DictReader((db / "derived_competence_demands.csv").open(encoding="utf-8")))
    assert rows
    rows[0]["evidence_ids"] = ""
    with (db / "derived_competence_demands.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        *_required_source_args(db),
    ])
    assert rc == 1
    assert not out.exists()


def test_package_rejects_jsonl_demand_without_supporting_evidence_ids(
    tmp_path: Path, capsys: object
) -> None:
    """Compatibility projections require supporting evidence independently."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    csv_path = db / "derived_competence_demands.csv"
    csv_rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    assert csv_rows
    csv_rows[0]["evidence_ids"] = ""
    _write_csv_rows(
        csv_path,
        CSV_REQUIRED_COLUMNS[csv_path.name],
        [dict(csv_rows[0])],
    )
    jsonl_path = db / "derived_competence_demands.jsonl"
    payload = json.loads(jsonl_path.read_text(encoding="utf-8"))
    payload["evidence_ids"] = ""
    jsonl_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    assert _build_fixture_package(db, reports, out) == 1
    assert not out.exists()
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert (
        "derived_demand_missing_supporting_evidence_ids:"
        "derived_competence_demands.csv:L2:cd:test"
    ) in captured.err
    assert (
        "derived_demand_missing_supporting_evidence_ids:"
        "derived_competence_demands.jsonl:L1:cd:test"
    ) in captured.err


def test_package_allows_non_hypothesis_demand_evidence_not_in_fragments(
    tmp_path: Path,
) -> None:
    """Non-hypothesis demand rows should not require fragment-backed evidence."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    rows = list(
        csv.DictReader((db / "derived_competence_demands.csv").open(encoding="utf-8"))
    )
    assert rows
    rows[0]["evidence_ids"] = "E-NONH"
    rows[0]["hypothesis_ids"] = ""
    fieldnames = list(rows[0].keys())
    if "hypothesis_ids" not in fieldnames:
        fieldnames.append("hypothesis_ids")
    with (db / "derived_competence_demands.csv").open(
        "w", encoding="utf-8", newline=""
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    demand_jsonl_path = db / "derived_competence_demands.jsonl"
    demand_jsonl = json.loads(demand_jsonl_path.read_text(encoding="utf-8"))
    demand_jsonl["evidence_ids"] = "E-NONH"
    demand_jsonl_path.write_text(
        json.dumps(demand_jsonl) + "\n", encoding="utf-8"
    )
    learning_rows = list(csv.DictReader((db / "learning_outcomes.csv").open(encoding="utf-8")))
    assert learning_rows
    learning_rows[0]["evidence_id"] = "E-NONH"
    with (db / "learning_outcomes.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(learning_rows[0].keys()))
        writer.writeheader()
        writer.writerows(learning_rows)
    _rewrite_checksums(db)
    out = tmp_path / "pkg.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        *_required_source_args(db),
    ])
    assert rc == 0
    assert out.exists()


def test_package_rejects_wrong_path_contract(tmp_path: Path) -> None:
    """A raw-acquisition-index path that doesn't match the contract fails."""
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    _write_min_bundle(db, reports)
    _stamp_current_run_id(db, "RUN-NEW")
    # Create a path that has run ID as a substring but wrong structure.
    bad_path = tmp_path / "live_runs" / "RUN-NEW-old" / "raw"
    bad_path.mkdir(parents=True)
    idx = bad_path / "raw_acquisition_index.csv"
    idx.write_text("query_id,provider\nQ1,Crossref\n", encoding="utf-8")
    out = tmp_path / "pkg.zip"
    rc = build_main([
        "--database-dir", str(db),
        "--reports-dir", str(reports),
        "--output", str(out),
        "--version-tag", "test",
        "--generated-at-utc", "2026-07-10T00:00:00+00:00",
        "--current-run-id", "RUN-NEW",
        "--stats-dir", str(tmp_path / "stats"),
        "--protocol-path", str(tmp_path / "protocol.yml"),
        "--projection-path", str(tmp_path / "projection.yml"),
        "--constraints-path", str(tmp_path / "constraints.json"),
        "--query-execution-log", str(tmp_path / "query_execution_log.csv"),
        "--raw-acquisition-index", str(idx),
    ])
    assert rc == 1
    assert not out.exists()


def _rewrite_checksums(db: Path) -> None:
    """Recompute _checksums.sha256 from current file contents."""
    checksum_lines: list[str] = []
    for name in sorted(
        list(CSV_FILES) + list(JSONL_FILES) + [EVIDENCE_OBSERVATIONS_JSONL]
        + [n for n in DATABASE_METADATA_FILES if not n.endswith(".sha256")]
    ):
        fp = db / name
        if fp.is_file():
            digest = hashlib.sha256(fp.read_bytes()).hexdigest()
            checksum_lines.append(f"{digest}  {name}")
    (db / "_checksums.sha256").write_text(
        "\n".join(checksum_lines) + "\n", encoding="utf-8"
    )


def test_report_rejects_missing_declared_hypothesis_required_fields(tmp_path: Path) -> None:
    db = tmp_path / "db"
    reports = tmp_path / "reports"
    db.mkdir()
    (db / "layer5_manifest.json").write_text(
        json.dumps(
            {
                "current_run_id": "fixture-run",
                "hypothesis_results": {
                    "H1": {"hypothesis_id": "H1", "hypothesis_label": "Maritimisation Shift"},
                    "H2": _h2_payload(),
                    "H3": _h3_payload(),
                }
            }
        ),
        encoding="utf-8",
    )
    try:
        _REPORT.build_html_report(
            database_dir=db,
            reports_dir=reports,
            generated_at="2026-07-14T00:00:00+00:00",
        )
    except ValueError as exc:
        assert "Declared hypothesis result fields missing" in str(exc)
    else:
        raise AssertionError("Expected report build to fail on missing required hypothesis fields")


@pytest.mark.parametrize("damage", ("csv", "json_missing", "all_missing"))
def test_publication_projections_are_packaged_and_stale_report_is_rejected(
    tmp_path: Path, capsys: object, damage: str,
) -> None:
    """Verify publication projections are packaged and stale report is rejected."""
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    _REPORT.build_html_report(database_dir=db, reports_dir=reports, generated_at="2026-07-10T00:00:00+00:00")
    out = tmp_path / "package.zip"
    assert _build_fixture_package(db, reports, out) == 0
    with zipfile.ZipFile(out) as archive:
        prefix = "statistics/publication/"
        for name in ("publication_tables.json", "sector_qmbd_publication.csv", "publication_tables.html"):
            assert archive.read(prefix + name) == (reports / name).read_bytes()
        sqlite_file = tmp_path / "package.sqlite"
        sqlite_file.write_bytes(archive.read("data/sqlite/morskamary_live_cumulative.sqlite"))
    import sqlite3
    from src.scientific_sources.publication_tables import validate_publication_outputs
    model = json.loads((reports / "publication_tables.json").read_text())
    with sqlite3.connect(sqlite_file) as conn:
        validate_publication_outputs(model, reports, conn)
        assert conn.execute("SELECT count(*) FROM evidence_records").fetchone()[0] > 0
    if damage == "csv":
        (reports / "sector_qmbd_publication.csv").write_text("wrong units and values")
    else:
        missing = ("publication_tables.json",) if damage == "json_missing" else _PACKAGE.PUBLICATION_FILES
        for name in missing:
            (reports / name).unlink()
    assert _build_fixture_package(db, reports, tmp_path / "rejected.zip") == 1
    assert "publication_projection_mismatch" in capsys.readouterr().err  # type: ignore[attr-defined]
    assert not (tmp_path / "rejected.zip").exists()


@pytest.mark.parametrize("bound", [True, False])
def test_publication_packaging_uses_bound_protocol_over_configured_fallback(tmp_path: Path, bound: bool) -> None:
    """Verify publication packaging uses bound protocol over configured fallback."""
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    retained = db / ("retained_protocol/frozen.yml" if bound else "retained_protocol/live_query_protocol.yml")
    retained.parent.mkdir()
    retained.write_bytes((db.parent / "protocol.yml").read_bytes() + b"# frozen snapshot variant\n")
    manifest_path = db / "cumulative_database_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if bound:
        manifest["protocol_binding"] = {
            "retained_protocol_artifact": "retained_protocol/frozen.yml",
            "protocol_sha256": hashlib.sha256(retained.read_bytes()).hexdigest(),
        }
    else:
        manifest.pop("protocol_binding", None)
    manifest_path.write_text(json.dumps(manifest))
    _rewrite_checksums(db)
    _REPORT.build_html_report(database_dir=db, reports_dir=reports, generated_at="2026-07-10T00:00:00+00:00",
                              protocol_path=db.parent / "protocol.yml")
    out = tmp_path / "package.zip"
    assert _build_fixture_package(db, reports, out) == 0
    with zipfile.ZipFile(out) as archive:
        assert archive.read("statistics/publication/live_query_protocol.yml") == retained.read_bytes()
        model = json.loads(archive.read("statistics/publication/publication_tables.json"))
        assert model["protocol_sha256"] == hashlib.sha256(retained.read_bytes()).hexdigest()


def test_report_cli_forwards_protocol_fallback_to_package(tmp_path: Path) -> None:
    db, reports = tmp_path / "db", tmp_path / "reports"
    _write_min_bundle(db, reports)
    protocol = tmp_path / "protocol.yml"
    protocol.write_bytes(protocol.read_bytes() + b"\n# configured fallback\n")
    assert _REPORT.main(["--database-dir", str(db), "--output-dir", str(reports),
                         "--formats", "html", "--protocol-path", str(protocol)]) == 0
    model = json.loads((reports / "publication_tables.json").read_text())
    assert model["protocol_sha256"] == hashlib.sha256(protocol.read_bytes()).hexdigest()
    out = tmp_path / "package.zip"
    assert _build_fixture_package(db, reports, out) == 0
    with zipfile.ZipFile(out) as archive:
        assert archive.read("statistics/publication/live_query_protocol.yml") == protocol.read_bytes()
        packaged = json.loads(archive.read("statistics/publication/publication_tables.json"))
        assert packaged["protocol_sha256"] == hashlib.sha256(protocol.read_bytes()).hexdigest()
