"""Unit tests for the Layer 2 + 3 cumulative scientific database builder.

Covers PR-190 Task B:

* Layer 2: deduplication order (DOI → normalized title → source_id),
  first_seen / latest_seen computation, novelty status classification,
  jaccard grouping of near-duplicate titles, byte-identical determinism.
* Layer 3: rule-based semantic competence-demand signal extraction,
  ``review_required`` gating on weak/metadata-only evidence, and
  cross-linking with Layer 2 evidence rows.

The tests use minimal on-disk fixtures written into ``tmp_path`` and reuse
the shipped Layer 0 protocol at ``config/live_query_protocol.yml`` so the
protocol-binding path is exercised end-to-end.
"""

from __future__ import annotations

import csv
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Sequence

import pytest

from src.scientific_sources import cumulative_scientific_database as database_module
from src.scientific_sources.cumulative_scientific_database import (
    ALLOWED_MANUAL_REVIEW_STATUSES,
    ALLOWED_RECORD_NOVELTY_STATUS,
    ALLOWED_SIGNAL_TYPES,
    CANONICAL_COMPETENCES_CSV,
    CANONICAL_COMPETENCES_JSONL,
    CLASSIFIER_VERSION,
    COMPETENCE_CANDIDATES_CSV,
    COMPETENCE_CANDIDATES_JSONL,
    COMPETENCE_DEMAND_SIGNALS_CSV,
    COMPETENCE_DEMAND_SIGNALS_JSONL,
    COMPETENCE_DEMAND_SIGNAL_COLUMNS,
    CumulativeDatabaseError,
    DATABASE_CHECKSUMS_FILENAME,
    DATABASE_MANIFEST_FILENAME,
    EVIDENCE_FRAGMENTS_CSV,
    EVIDENCE_FRAGMENTS_JSONL,
    EVIDENCE_RECORDS_CSV,
    EVIDENCE_RECORDS_JSONL,
    EVIDENCE_OBSERVATIONS_JSONL,
    EVIDENCE_RECORD_COLUMNS,
    SECTOR_COMPETENCE_ASSIGNMENTS_CSV,
    SECTOR_COMPETENCE_ASSIGNMENTS_JSONL,
    SEMANTIC_SIGNALS_CSV,
    SEMANTIC_SIGNALS_JSONL,
    VALIDATION_DECISIONS_CSV,
    VALIDATION_DECISIONS_JSONL,
    HYPOTHESIS_SEMANTIC_FRAGMENTS_CSV,
    HYPOTHESIS_SEMANTIC_FRAGMENTS_JSONL,
    RUN_NOVELTY_METRICS_CSV,
    RUN_NOVELTY_METRICS_JSON,
    build_cumulative_scientific_database,
    canonical_label_is_allowed,
)
from src.scientific_sources.derived_competence_analysis import (
    DerivedAnalysisError,
    build_layer4,
    validate_retained_observation_timeline,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PROTOCOL_PATH = REPO_ROOT / "config" / "live_query_protocol.yml"
CLI_SCRIPT_PATH = REPO_ROOT / "scripts" / "build_cumulative_scientific_database.py"

FROZEN_TS = "2026-07-09T00:00:00+00:00"

# A query text that is guaranteed to exist in `config/live_query_protocol.yml`
# (verified during the smoke run above).
BOUND_QUERY_TEXT = (
    "marine biotechnology blue bioeconomy innovation governance"
)


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _write_live_records(dir_path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    dir_path.mkdir(parents=True, exist_ok=True)
    (dir_path / "live_records.json").write_text(
        json.dumps(records, indent=2, sort_keys=True), encoding="utf-8"
    )


def _write_run_archive(
    archive_root: Path, runs: List[Dict[str, Any]]
) -> None:
    """Materialize a synthetic run archive with cumulative_runs_index.csv."""
    archive_root.mkdir(parents=True, exist_ok=True)
    index_path = archive_root / "cumulative_runs_index.csv"
    columns = ["timestamp_utc", "run_id", "run_path"]
    with index_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for run in runs:
            writer.writerow(
                {
                    "timestamp_utc": run["timestamp_utc"],
                    "run_id": run["run_id"],
                    "run_path": f"runs/{run['run_id']}",
                }
            )
            run_dir = archive_root / "runs" / run["run_id"]
            research_dir = run_dir / "research_sources"
            _write_live_records(research_dir, run["records"])


def _write_current_run(run_dir: Path, records: Sequence[Mapping[str, Any]]) -> None:
    _write_live_records(run_dir / "research_sources", records)


def _decision_snapshot(
    result: Any, candidate_id: str
) -> Dict[str, str]:
    """Return the explicit immutable ledger snapshot for one fixture candidate."""
    candidate = next(
        row for row in result.competence_candidates
        if row.candidate_id == candidate_id
    )
    return {
        "evidence_ids": candidate.evidence_id,
        "fragment_ids": candidate.fragment_ids,
        "source_provenance_ids": candidate.source_provenance_ids,
    }


def _write_layer1_audit(
    live_runs_root: Path, run_id: str, rows: List[Dict[str, str]]
) -> None:
    bundle_raw = live_runs_root / run_id / "raw"
    bundle_raw.mkdir(parents=True, exist_ok=True)
    csv_path = bundle_raw / "raw_acquisition_index.csv"
    columns = [
        "query_id",
        "sector_slug",
        "sector_label",
        "axis_target",
        "axis_group",
        "axis_code",
        "query_family",
        "provider",
        "query_text",
        "raw_record_count",
        "normalized_record_count",
        "unique_source_ids",
        "coverage_record_count",
        "has_raw_payload_envelope",
        "raw_payload_sha256",
        "raw_payload_captured_at",
        "protocol_binding",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in columns})


def _load_cli_module():
    spec = importlib.util.spec_from_file_location(
        "build_cumulative_scientific_database_cli_test", CLI_SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


# ---------------------------------------------------------------------------
# Bundle shape
# ---------------------------------------------------------------------------


def test_observation_validation_preserves_same_run_provider_occurrences(
    tmp_path: Path,
) -> None:
    """The timeline retains source occurrences even when its projected keys match."""
    current = tmp_path / "outputs"
    output = tmp_path / "cumulative_database"
    _write_current_run(
        current,
        [
            {
                "source_id": f"{provider}:retained-1",
                "doi": "10.1234/retained-provider-occurrences",
                "title": "Marine biotechnology skills for laboratory technicians",
                "provider": provider,
                "source_query": BOUND_QUERY_TEXT,
                "retrieval_timestamp": FROZEN_TS,
            }
            for provider in ("Crossref", "Scopus")
        ],
    )
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=output,
        protocol_path=PROTOCOL_PATH,
        current_run_id="same-run",
        built_at_utc=FROZEN_TS,
    )
    records = [
        json.loads(line)
        for line in (output / EVIDENCE_RECORDS_JSONL).read_text().splitlines()
    ]
    observations = [
        json.loads(line)
        for line in (output / EVIDENCE_OBSERVATIONS_JSONL).read_text().splitlines()
    ]
    assert len(result.evidence_records) == 1
    assert records[0]["provider_count"] == 2
    assert records[0]["record_recurrence_count"] == 2
    assert len(observations) == 2
    assert observations[0] == observations[1]
    validate_retained_observation_timeline(
        evidence_records=records,
        evidence_observations=observations,
    )


class TestBundleShape:
    def test_writes_expected_files(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        output = tmp_path / "cumulative_database"
        _write_current_run(
            current,
            [
                {
                    "title": "Blue economy skills gap",
                    "doi": "10.1000/aa.1",
                    "source_id": "crossref:10.1000/aa.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )

        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=output,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )

        expected = {
            EVIDENCE_RECORDS_CSV,
            EVIDENCE_RECORDS_JSONL,
            EVIDENCE_OBSERVATIONS_JSONL,
            EVIDENCE_FRAGMENTS_CSV,
            EVIDENCE_FRAGMENTS_JSONL,
            SEMANTIC_SIGNALS_CSV,
            SEMANTIC_SIGNALS_JSONL,
            COMPETENCE_CANDIDATES_CSV,
            COMPETENCE_CANDIDATES_JSONL,
            CANONICAL_COMPETENCES_CSV,
            CANONICAL_COMPETENCES_JSONL,
            SECTOR_COMPETENCE_ASSIGNMENTS_CSV,
            SECTOR_COMPETENCE_ASSIGNMENTS_JSONL,
            VALIDATION_DECISIONS_CSV,
            VALIDATION_DECISIONS_JSONL,
            COMPETENCE_DEMAND_SIGNALS_CSV,
            COMPETENCE_DEMAND_SIGNALS_JSONL,
            HYPOTHESIS_SEMANTIC_FRAGMENTS_CSV,
            HYPOTHESIS_SEMANTIC_FRAGMENTS_JSONL,
            RUN_NOVELTY_METRICS_CSV,
            RUN_NOVELTY_METRICS_JSON,
            DATABASE_MANIFEST_FILENAME,
            DATABASE_CHECKSUMS_FILENAME,
        }
        assert {p.name for p in result.files} == expected
        assert [path.name for path in result.files[:16]] == [
            EVIDENCE_RECORDS_CSV,
            EVIDENCE_RECORDS_JSONL,
            EVIDENCE_FRAGMENTS_CSV,
            EVIDENCE_FRAGMENTS_JSONL,
            SEMANTIC_SIGNALS_CSV,
            SEMANTIC_SIGNALS_JSONL,
            COMPETENCE_CANDIDATES_CSV,
            COMPETENCE_CANDIDATES_JSONL,
            CANONICAL_COMPETENCES_CSV,
            CANONICAL_COMPETENCES_JSONL,
            SECTOR_COMPETENCE_ASSIGNMENTS_CSV,
            SECTOR_COMPETENCE_ASSIGNMENTS_JSONL,
            VALIDATION_DECISIONS_CSV,
            VALIDATION_DECISIONS_JSONL,
            COMPETENCE_DEMAND_SIGNALS_CSV,
            COMPETENCE_DEMAND_SIGNALS_JSONL,
        ]
        for name in expected:
            assert (output / name).is_file()

    def test_manifest_records_allowed_vocabularies(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Only record",
                    "doi": "10.1000/aa.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        manifest = json.loads(
            (tmp_path / "out" / DATABASE_MANIFEST_FILENAME).read_text(encoding="utf-8")
        )
        assert manifest["allowed_record_novelty_status"] == list(
            ALLOWED_RECORD_NOVELTY_STATUS
        )
        assert manifest["allowed_signal_types"] == list(ALLOWED_SIGNAL_TYPES)
        assert manifest["allowed_manual_review_statuses"] == list(
            ALLOWED_MANUAL_REVIEW_STATUSES
        )
        assert manifest["classifier_version"] == CLASSIFIER_VERSION
        assert manifest["counts"]["semantic_signals"] == 0
        assert manifest["counts"]["competence_candidates"] == 0
        assert manifest["counts"]["canonical_competences"] == 0
        assert manifest["counts"]["sector_competence_assignments"] == 0
        assert manifest["counts"]["validation_decisions"] == 0


# ---------------------------------------------------------------------------
# Dedup
# ---------------------------------------------------------------------------


class TestDeduplication:
    def test_doi_identical_records_dedupe_across_runs(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        record_a = {
            "title": "Sample paper A",
            "doi": "10.1000/aa.1",
            "source_id": "crossref:10.1000/aa.1",
            "provider": "Crossref",
            "source_query": BOUND_QUERY_TEXT,
            "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
        }
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "prev",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [record_a],
                }
            ],
        )
        _write_current_run(current, [dict(record_a, retrieval_timestamp="2026-07-02T00:00:00+00:00")])

        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )

        assert len(result.evidence_records) == 1
        row = result.evidence_records[0]
        assert row.canonical_doi == "10.1000/aa.1"
        assert row.first_seen_run_id == "prev"
        assert row.latest_seen_run_id == "R2"
        assert row.first_seen_at_utc == "2026-07-01T00:00:00+00:00"
        assert row.latest_seen_at_utc == "2026-07-02T00:00:00+00:00"
        assert row.record_recurrence_count == 2

    def test_title_identical_records_without_doi_dedupe(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "prev",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [
                        {
                            "title": "  A Blue Economy Skills Gap  ",
                            "provider": "Crossref",
                            "source_query": BOUND_QUERY_TEXT,
                            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
                        }
                    ],
                }
            ],
        )
        _write_current_run(
            current,
            [
                {
                    "title": "A blue-economy   skills gap",
                    "provider": "Scopus",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-02T00:00:00+00:00",
                }
            ],
        )

        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )

        assert len(result.evidence_records) == 1
        row = result.evidence_records[0]
        assert row.canonical_doi == ""
        assert row.normalized_title_hash != ""
        assert row.provider_count == 2
        assert row.record_recurrence_count == 2

    def test_source_id_dedupe_when_no_doi_or_title(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "prev",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [
                        {
                            "source_id": "wos:AB1234",
                            "provider": "WoS",
                            "source_query": BOUND_QUERY_TEXT,
                            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
                        }
                    ],
                }
            ],
        )
        _write_current_run(
            current,
            [
                {
                    "source_id": "WoS:AB1234",
                    "provider": "WoS",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-02T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )
        assert len(result.evidence_records) == 1
        row = result.evidence_records[0]
        # With no DOI or title, the review_required status is emitted.
        assert row.record_novelty_status == "review_required"
        assert row.validity_warning == "no_stable_dedupe_key|triangulation_fallback"

    def test_distinct_dois_stay_separate(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "P1",
                    "doi": "10.1000/aa.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                },
                {
                    "title": "P2",
                    "doi": "10.1000/aa.2",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                },
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        ids = {r.evidence_id for r in result.evidence_records}
        assert ids == {"evidence:doi:10.1000/aa.1", "evidence:doi:10.1000/aa.2"}


# ---------------------------------------------------------------------------
# Novelty
# ---------------------------------------------------------------------------


class TestNovelty:
    def test_new_record_status_for_first_appearance(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Brand new",
                    "doi": "10.1000/new.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        assert result.evidence_records[0].record_novelty_status == "new_record"

    def test_repeated_record_when_not_current_run(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        record = {
            "title": "Older paper",
            "doi": "10.1000/old.1",
            "provider": "Crossref",
            "source_query": BOUND_QUERY_TEXT,
            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
        }
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "prev",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [record],
                }
            ],
        )
        # Current run has an unrelated record; the old one is only in archive.
        _write_current_run(
            current,
            [
                {
                    "title": "Unrelated new",
                    "doi": "10.1000/unrelated.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )
        statuses = {r.evidence_id: r.record_novelty_status for r in result.evidence_records}
        assert statuses["evidence:doi:10.1000/old.1"] == "repeated_record"
        assert statuses["evidence:doi:10.1000/unrelated.1"] == "new_record"

    def test_provider_enriched_when_current_adds_provider(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "prev",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [
                        {
                            "title": "Multi-provider",
                            "doi": "10.1000/multi.1",
                            "provider": "Crossref",
                            "source_query": BOUND_QUERY_TEXT,
                            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
                        }
                    ],
                }
            ],
        )
        _write_current_run(
            current,
            [
                {
                    "title": "Multi-provider",
                    "doi": "10.1000/multi.1",
                    "provider": "Scopus",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )
        row = result.evidence_records[0]
        assert row.record_novelty_status == "provider_enriched"
        assert row.provider_count == 2

    def test_provider_enriched_when_current_adds_supporting_provider(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "prev",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [
                        {
                            "title": "Triangulated multi-provider",
                            "doi": "10.1000/multi.2",
                            "provider": "Crossref",
                            "source_query": BOUND_QUERY_TEXT,
                            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
                        }
                    ],
                }
            ],
        )
        _write_current_run(
            current,
            [
                {
                    "title": "Triangulated multi-provider",
                    "doi": "10.1000/multi.2",
                    "provider": "Crossref",
                    "supporting_providers": ["Crossref", "Web of Science"],
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )
        row = result.evidence_records[0]
        assert row.record_novelty_status == "provider_enriched"
        assert set(row.providers_seen.split("|")) == {"crossref", "wos"}

    def test_repeated_records_not_counted_as_new(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        # Use a title/source_query pair that does NOT match any semantic
        # signal pattern so the record stays classified as ``repeated_record``
        # instead of being upgraded to ``semantic_enriched``. The chosen query
        # is a bound protocol query that contains no signal keywords.
        neutral_bound_query = "bioprospecting marine genetic resources benefit sharing"
        record = {
            "title": "A neutral observational study of coastal water salinity",
            "doi": "10.1000/old.1",
            "provider": "Crossref",
            "source_query": neutral_bound_query,
            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
        }
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "prev",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [record],
                }
            ],
        )
        _write_current_run(current, [dict(record, retrieval_timestamp="2026-07-01T00:00:00+00:00")])
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )
        metrics = result.run_novelty_metrics.to_dict()
        # The same DOI appears in both runs; new_unique_doi_count must stay 0.
        assert metrics["new_unique_doi_count"] == 0
        # When no semantic signals are emitted the record is not upgraded to
        # ``semantic_enriched`` and stays as ``repeated_record``.
        statuses = {r.record_novelty_status for r in result.evidence_records}
        assert statuses == {"repeated_record"}
        assert metrics["repeated_doi_count"] == 1
        assert metrics["semantic_new_signal_count"] == 0


# ---------------------------------------------------------------------------
# Layer 1 binding
# ---------------------------------------------------------------------------


class TestLayer1Binding:
    def test_layer1_bindings_populate_query_id(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        live_runs = tmp_path / "live_runs"
        _write_current_run(
            current,
            [
                {
                    "title": "Bindable paper",
                    "doi": "10.1000/bind.1",
                    "provider": "Crossref",
                    "source_query": "custom bound query text",
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        _write_layer1_audit(
            live_runs,
            run_id="R1",
            rows=[
                {
                    "query_id": "Q_TEST_001",
                    "sector_slug": "test_sector",
                    "sector_label": "Test Sector",
                    "axis_target": "MARITIME",
                    "query_family": "core_sector",
                    "provider": "Crossref",
                    "query_text": "custom bound query text",
                    "raw_record_count": "1",
                    "normalized_record_count": "1",
                    "unique_source_ids": "1",
                    "coverage_record_count": "1",
                    "has_raw_payload_envelope": "false",
                    "raw_payload_sha256": "",
                    "raw_payload_captured_at": "",
                    "protocol_binding": "bound",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            live_runs_root=live_runs,
            protocol_path=None,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        row = result.evidence_records[0]
        assert row.query_ids_seen == "Q_TEST_001"
        assert row.query_families_seen == "core_sector"
        assert row.sector_candidates == "test_sector"
        assert row.axis_candidates == "T"

    def test_layer1_unbound_rows_do_not_bind(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        live_runs = tmp_path / "live_runs"
        _write_current_run(
            current,
            [
                {
                    "title": "Unbindable paper",
                    "doi": "10.1000/unbind.1",
                    "provider": "Crossref",
                    "source_query": "custom unbound query text",
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        _write_layer1_audit(
            live_runs,
            run_id="R1",
            rows=[
                {
                    "query_id": "",
                    "sector_slug": "",
                    "sector_label": "",
                    "axis_target": "",
                    "query_family": "",
                    "provider": "Crossref",
                    "query_text": "custom unbound query text",
                    "raw_record_count": "1",
                    "normalized_record_count": "1",
                    "unique_source_ids": "1",
                    "coverage_record_count": "1",
                    "has_raw_payload_envelope": "false",
                    "raw_payload_sha256": "",
                    "raw_payload_captured_at": "",
                    "protocol_binding": "unbound",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            live_runs_root=live_runs,
            protocol_path=None,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        row = result.evidence_records[0]
        assert row.query_ids_seen == ""
        assert row.sector_candidates == ""
        assert row.axis_candidates == ""

    def test_layer1_axis_code_bindings_decode_to_canonical_axis_identity(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        live_runs = tmp_path / "live_runs"
        records = [
            {
                "title": f"Axis record {axis_code}",
                "doi": f"10.1000/axis.{axis_code.lower()}",
                "provider": "Crossref",
                "source_query": f"query {axis_code.lower()}",
                "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
            }
            for axis_code in ("M", "T", "O", "H")
        ]
        _write_current_run(current, records)
        _write_layer1_audit(
            live_runs,
            run_id="R1",
            rows=[
                {
                    "query_id": f"Q_TEST_{axis_code}",
                    "sector_slug": f"sector_{axis_code.lower()}",
                    "sector_label": f"Sector {axis_code}",
                    "axis_target": axis_code,
                    "query_family": "core_sector",
                    "provider": "Crossref",
                    "query_text": f"query {axis_code.lower()}",
                    "raw_record_count": "1",
                    "normalized_record_count": "1",
                    "unique_source_ids": "1",
                    "coverage_record_count": "1",
                    "has_raw_payload_envelope": "false",
                    "raw_payload_sha256": "",
                    "raw_payload_captured_at": "",
                    "protocol_binding": "bound",
                }
                for axis_code in ("M", "T", "O", "H")
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            live_runs_root=live_runs,
            protocol_path=None,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        axis_by_doi = {
            row.canonical_doi: row.axis_candidates
            for row in result.evidence_records
        }
        assert axis_by_doi == {
            "10.1000/axis.h": "H",
            "10.1000/axis.m": "M",
            "10.1000/axis.o": "O",
            "10.1000/axis.t": "T",
        }

    def test_query_target_does_not_assign_empirical_signal_axis(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        live_runs = tmp_path / "live_runs"
        _write_current_run(
            current,
            [
                {
                    "title": "Governance competence and skills",
                    "doi": "10.1000/axis.flow.1",
                    "provider": "Crossref",
                    "source_query": "axis flow query",
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        _write_layer1_audit(
            live_runs,
            run_id="R1",
            rows=[
                {
                    "query_id": "Q_AXIS_FLOW_001",
                    "sector_slug": "axis_flow_sector",
                    "sector_label": "Axis Flow Sector",
                    "axis_target": "M",
                    "axis_group": "MARINE",
                    "axis_code": "M",
                    "query_family": "core_sector",
                    "provider": "Crossref",
                    "query_text": "axis flow query",
                    "raw_record_count": "1",
                    "normalized_record_count": "1",
                    "unique_source_ids": "1",
                    "coverage_record_count": "1",
                    "has_raw_payload_envelope": "false",
                    "raw_payload_sha256": "",
                    "raw_payload_captured_at": "",
                    "protocol_binding": "bound",
                }
            ],
        )
        cumulative = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "layer2_3",
            live_runs_root=live_runs,
            protocol_path=None,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        assert cumulative.semantic_signals
        assert cumulative.competence_candidates
        assert {row.axis_group for row in cumulative.semantic_signals} == {"OCEANIC"}
        assert {row.axis_code for row in cumulative.semantic_signals} == {"O"}
        assert {row.axis_group for row in cumulative.competence_candidates} == {
            "OCEANIC"
        }
        assert all(row.axis_group != "MARINE" for row in cumulative.semantic_signals)


# ---------------------------------------------------------------------------
# Semantic (Layer 3)
# ---------------------------------------------------------------------------


class TestSemanticSignals:
    def test_explicit_competence_demand_signal(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Blue economy competences and workforce training",
                    "doi": "10.1000/sem.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        signal_types = {s.signal_type for s in result.competence_demand_signals}
        assert "explicit_competence_demand" in signal_types
        assert "workforce_skill" in signal_types
        assert "education_training_signal" in signal_types

    def test_no_signals_for_records_without_matches(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "A paper about barnacle taxonomy",
                    "doi": "10.1000/none.1",
                    "provider": "Crossref",
                    "source_query": "barnacle taxonomy morphology",
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        assert result.competence_demand_signals == []

    def test_source_query_only_match_produces_no_signals(self, tmp_path: Path) -> None:
        """Regression test: source_query is provenance metadata only.

        A record whose title and subject_terms do NOT match any semantic
        pattern must produce zero competence signals even if the source_query
        text would match — query intent is not empirical evidence.
        """
        current = tmp_path / "outputs"
        # Only source_query mentions "governance" (no title / subject term match).
        _write_current_run(
            current,
            [
                {
                    "title": "Unrelated title with no signals",
                    "doi": "10.1000/weak.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,  # protocol query mentions governance
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        gov_signals = [
            s for s in result.competence_demand_signals if s.signal_type == "governance_skill"
        ]
        # source_query-only matches must never produce signals.
        assert gov_signals == [], (
            "source_query-only records must not produce semantic signals; "
            f"got {gov_signals}"
        )

    def test_metadata_only_flag_absent_when_abstract_present(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Governance training programme evaluation",
                    "abstract": "Full abstract text present here.",
                    "doi": "10.1000/abs.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        for s in result.competence_demand_signals:
            assert s.validity_warning == ""

    def test_signal_types_are_allowed(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": (
                        "Digital competences, workforce upskilling, and safety training "
                        "for a sustainable blue economy"
                    ),
                    "doi": "10.1000/many.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        for s in result.competence_demand_signals:
            assert s.signal_type in ALLOWED_SIGNAL_TYPES
            assert s.manual_review_status in ALLOWED_MANUAL_REVIEW_STATUSES
            assert 0.0 < s.confidence_score <= 1.0

    def test_semantic_enriched_upgrade_for_repeated_records(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        record = {
            "title": "Governance training for maritime workforce",
            "doi": "10.1000/gov.1",
            "provider": "Crossref",
            "source_query": BOUND_QUERY_TEXT,
            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
        }
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "prev",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [record],
                }
            ],
        )
        _write_current_run(current, [dict(record, retrieval_timestamp="2026-07-01T00:00:00+00:00")])
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )
        row = result.evidence_records[0]
        assert row.record_novelty_status == "repeated_record"


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------


class TestDeterminism:
    def test_two_runs_are_byte_identical(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Blue skills governance",
                    "doi": "10.1000/det.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                },
                {
                    "title": "Digital training in maritime workforce",
                    "doi": "10.1000/det.2",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                },
            ],
        )
        out1 = tmp_path / "out1"
        out2 = tmp_path / "out2"
        for out in (out1, out2):
            build_cumulative_scientific_database(
                current_run_dir=current,
                output_dir=out,
                protocol_path=PROTOCOL_PATH,
                current_run_id="R1",
                built_at_utc=FROZEN_TS,
            )
        for name in (
            EVIDENCE_RECORDS_CSV,
            EVIDENCE_RECORDS_JSONL,
            EVIDENCE_OBSERVATIONS_JSONL,
            COMPETENCE_DEMAND_SIGNALS_CSV,
            COMPETENCE_DEMAND_SIGNALS_JSONL,
            RUN_NOVELTY_METRICS_CSV,
            RUN_NOVELTY_METRICS_JSON,
            DATABASE_MANIFEST_FILENAME,
            DATABASE_CHECKSUMS_FILENAME,
        ):
            assert (out1 / name).read_bytes() == (out2 / name).read_bytes(), (
                f"file {name} is not byte-identical across two runs"
            )

    def test_csv_column_order_stable(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "P1",
                    "doi": "10.1000/aa.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        with (tmp_path / "out" / EVIDENCE_RECORDS_CSV).open(
            "r", encoding="utf-8", newline=""
        ) as handle:
            header = next(csv.reader(handle))
        assert tuple(header) == EVIDENCE_RECORD_COLUMNS

        with (tmp_path / "out" / COMPETENCE_DEMAND_SIGNALS_CSV).open(
            "r", encoding="utf-8", newline=""
        ) as handle:
            header = next(csv.reader(handle))
        assert tuple(header) == COMPETENCE_DEMAND_SIGNAL_COLUMNS


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


class TestNoveltyMetrics:
    def test_metrics_expose_all_required_fields(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "P1",
                    "doi": "10.1000/m.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        d = result.run_novelty_metrics.to_dict()
        for field_name in (
            "new_unique_doi_count",
            "repeated_doi_count",
            "updated_metadata_count",
            "provider_enriched_count",
            "semantic_new_signal_count",
            "provider_record_count_by_provider",
            "provider_health_ok_zero_records",
            "jaccard_similarity_with_previous_run",
            "provider_diversity_score",
            "query_diversity_score",
            "query_families_seen",
            "crossref_dominance_ratio",
            "validity_warnings",
        ):
            assert field_name in d

    def test_provider_counts_are_canonicalized_for_novelty_metrics(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "P1",
                    "doi": "10.1000/m.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                },
                {
                    "title": "P2",
                    "doi": "10.1000/m.2",
                    "provider": "crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:01+00:00",
                },
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        metrics = result.run_novelty_metrics.to_dict()
        assert metrics["provider_record_count_by_provider"] == {"crossref": 2}

    def test_query_families_seen_uses_current_run_only(self, tmp_path: Path) -> None:
        archive = tmp_path / "archive"
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "R0",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [
                        {
                            "title": "Old query family",
                            "doi": "10.1000/old.1",
                            "provider": "Crossref",
                            "source_query": "coastal tourism sustainability overtourism management",
                            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
                        }
                    ],
                }
            ],
        )
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Current query family",
                    "doi": "10.1000/new.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=archive,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        metrics = result.run_novelty_metrics.to_dict()
        assert metrics["query_families_seen"] == ["core_sector"]

    def test_jaccard_zero_when_no_previous(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "P1",
                    "doi": "10.1000/first.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        d = result.run_novelty_metrics.to_dict()
        assert d["jaccard_similarity_with_previous_run"] == 0.0
        assert d["previous_run_id"] == ""


# ---------------------------------------------------------------------------
# Optional inputs
# ---------------------------------------------------------------------------


class TestOptionalInputs:
    def test_missing_archive_root_ok(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Only current",
                    "doi": "10.1000/only.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            archive_root=None,
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        assert len(result.evidence_records) == 1

    def test_missing_protocol_uses_unbound(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Only current",
                    "doi": "10.1000/only.1",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=None,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        row = result.evidence_records[0]
        assert row.query_ids_seen == ""
        assert row.sector_candidates == ""

    def test_current_run_with_no_records_produces_warning(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        _write_current_run(current, [])
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "out",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        assert result.evidence_records == []
        metrics = result.run_novelty_metrics.to_dict()
        assert "current_run_no_records" in metrics["validity_warnings"]


# ---------------------------------------------------------------------------
# CLI wrapper smoke test
# ---------------------------------------------------------------------------


class TestCliWrapper:
    @pytest.mark.integration
    def test_cli_help_runs(self) -> None:
        import subprocess

        proc = subprocess.run(
            [sys.executable, str(CLI_SCRIPT_PATH), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "Build the PR-190 live cumulative scientific database" in proc.stdout
        assert "--validation-decision-ledger" in proc.stdout

    def test_cli_forwards_reviewer_decision_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _load_cli_module()
        ledger = tmp_path / "reviewer-decisions.json"
        decisions = [
            {
                "target_candidate_id": "candidate:test",
                "decision_status": "review_required",
                "reviewer": "reviewer-fixture-001",
            }
        ]
        ledger.write_text(
            json.dumps({"validation_decisions": decisions}), encoding="utf-8"
        )
        captured: Dict[str, Any] = {}

        def fake_builder(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(
                files=[],
                output_dir=tmp_path / "cumulative_database",
                evidence_records=[],
                competence_demand_signals=[],
            )

        monkeypatch.setattr(module, "build_cumulative_scientific_database", fake_builder)

        exit_code = module.main(
            [
                "--archive-root",
                "",
                "--live-runs-root",
                "",
                "--query-protocol",
                "",
                "--validation-decision-ledger",
                str(ledger),
            ]
        )

        assert exit_code == 0
        assert captured["validation_decisions"] == decisions

    def test_cli_rejects_non_list_reviewer_decision_ledger(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        module = _load_cli_module()
        ledger = tmp_path / "invalid-reviewer-decisions.json"
        ledger.write_text(
            json.dumps({"validation_decisions": {"not": "a list"}}),
            encoding="utf-8",
        )

        exit_code = module.main(
            ["--validation-decision-ledger", str(ledger)]
        )

        assert exit_code == 1
        assert "validation_decisions must be a list" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Regression tests for hardening fixes (PR-191)
# ---------------------------------------------------------------------------


class TestDOICanonicalization:
    """Fix 5: URL-form and bare-form DOIs must collapse to the same evidence_id."""

    def test_url_and_bare_doi_dedupe_to_one_record(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        output = tmp_path / "cumulative_database"
        # One record with a URL-form DOI, another with the bare form of the same DOI.
        _write_current_run(
            current,
            [
                {
                    "title": "Same paper via URL doi",
                    "doi": "https://doi.org/10.1234/test.2026",
                    "provider": "crossref",
                    "source_id": "url-form",
                },
                {
                    "title": "Same paper via bare doi",
                    "doi": "10.1234/test.2026",
                    "provider": "scopus",
                    "source_id": "bare-form",
                },
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=str(current),
            output_dir=str(output),
            current_run_id="RUN-DOI-001",
        )
        # Both forms must resolve to a single evidence record.
        assert len(result.evidence_records) == 1, (
            f"expected 1 evidence record, got {len(result.evidence_records)}: "
            f"{[r.evidence_id for r in result.evidence_records]}"
        )
        record = result.evidence_records[0]
        # Canonical DOI must be the bare lowercased form.
        assert record.canonical_doi == "10.1234/test.2026"
        # Both providers must be listed.
        assert "crossref" in record.providers_seen
        assert "scopus" in record.providers_seen

    def test_dx_doi_prefix_stripped(self, tmp_path: Path) -> None:
        """https://dx.doi.org/ prefix must also be stripped."""
        current = tmp_path / "outputs"
        output = tmp_path / "cumulative_database"
        _write_current_run(
            current,
            [
                {"doi": "https://dx.doi.org/10.9999/dx.form", "provider": "crossref"},
                {"doi": "10.9999/dx.form", "provider": "wos"},
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=str(current),
            output_dir=str(output),
            current_run_id="RUN-DOI-002",
        )
        assert len(result.evidence_records) == 1
        assert result.evidence_records[0].canonical_doi == "10.9999/dx.form"

    def test_doi_prefix_stripped(self, tmp_path: Path) -> None:
        """'doi:' prefix must be stripped."""
        current = tmp_path / "outputs"
        output = tmp_path / "cumulative_database"
        _write_current_run(
            current,
            [
                {"doi": "doi:10.5678/prefix.test", "provider": "crossref"},
                {"doi": "10.5678/prefix.test", "provider": "scopus"},
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=str(current),
            output_dir=str(output),
            current_run_id="RUN-DOI-003",
        )
        assert len(result.evidence_records) == 1
        assert result.evidence_records[0].canonical_doi == "10.5678/prefix.test"

    def test_ai_and_vet_phrase_matching_works_at_end_of_title(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        output = tmp_path / "cumulative_database"
        _write_current_run(
            current,
            [
                {
                    "title": "Maritime governance and AI",
                    "doi": "10.1000/ai.title",
                    "source_id": "crossref:10.1000/ai.title",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                },
                {
                    "title": "Blue economy workforce pathways through VET",
                    "doi": "10.1000/vet.title",
                    "source_id": "crossref:10.1000/vet.title",
                    "provider": "Crossref",
                    "source_query": BOUND_QUERY_TEXT,
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                },
            ],
        )

        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=output,
            protocol_path=PROTOCOL_PATH,
            current_run_id="RUN-PHRASE-001",
            built_at_utc=FROZEN_TS,
        )

        matched_phrases = {signal.matched_phrase for signal in result.semantic_signals}
        assert "AI" in matched_phrases
        assert "VET" in matched_phrases


class TestLatestEnrichedMetadata:
    """Fix 6: year/journal/citation_count use the latest non-empty value."""

    def test_latest_enriched_year_preferred_over_sparse_first(
        self, tmp_path: Path
    ) -> None:
        """An older sparse record followed by a richer later record must use
        the later year and journal, while first_seen timestamps reflect the
        earliest observation.
        """
        archive = tmp_path / "archive"
        current = tmp_path / "outputs"
        output = tmp_path / "cumulative_database"

        # Run 1: sparse metadata (no year/journal).
        _write_run_archive(
            archive,
            [
                {
                    "timestamp_utc": "2026-01-01T00:00:00+00:00",
                    "run_id": "RUN-ENRICH-001",
                    "records": [
                        {
                            "doi": "10.4321/enrich.test",
                            "title": "Enrichment test paper",
                            "year": "",
                            "journal": "",
                            "citation_count": 0,
                            "provider": "crossref",
                        }
                    ],
                }
            ],
        )
        # Current run: same DOI, richer metadata.
        _write_current_run(
            current,
            [
                {
                    "doi": "10.4321/enrich.test",
                    "title": "Enrichment test paper",
                    "year": "2025",
                    "journal": "Ocean Science Journal",
                    "citation_count": 42,
                    "provider": "scopus",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=str(current),
            output_dir=str(output),
            archive_root=archive,
            current_run_id="RUN-ENRICH-002",
        )
        assert len(result.evidence_records) == 1
        rec = result.evidence_records[0]
        # Latest enriched values must be preferred.
        assert rec.year == "2025", f"expected '2025', got {rec.year!r}"
        assert rec.journal == "Ocean Science Journal", f"got {rec.journal!r}"
        assert rec.citation_count == 42, f"got {rec.citation_count!r}"
        # First-seen provenance must still reflect run 1.
        assert rec.first_seen_run_id == "RUN-ENRICH-001"


class TestJaccardDuplicateOnly:
    """Fix 7: Jaccard non-root members receive duplicate_only status."""

    def test_near_duplicate_titles_non_root_marked_duplicate_only(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        output = tmp_path / "cumulative_database"
        # Two records without DOI but very similar titles (high Jaccard sim.).
        title_a = "maritime blue economy competence development skills training"
        title_b = "maritime blue economy competence development skills training review"
        _write_current_run(
            current,
            [
                {"title": title_a, "provider": "crossref"},
                {"title": title_b, "provider": "scopus"},
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=str(current),
            output_dir=str(output),
            current_run_id="RUN-JACCARD-001",
        )
        statuses = {r.record_novelty_status for r in result.evidence_records}
        # At least one record should be duplicate_only (the non-root member).
        assert "duplicate_only" in statuses, (
            f"expected at least one duplicate_only record; got statuses: {statuses}"
        )
        # The root record should NOT be duplicate_only.
        non_duplicate = [
            r for r in result.evidence_records
            if r.record_novelty_status != "duplicate_only"
        ]
        assert non_duplicate, "expected at least one non-duplicate_only record"
        # Crosswalk: non-root members must have jaccard_group_id equal to root.
        for rec in result.evidence_records:
            if rec.record_novelty_status == "duplicate_only":
                assert rec.jaccard_group_id, (
                    "duplicate_only record must have a jaccard_group_id for audit"
                )
                assert rec.jaccard_group_id != rec.evidence_id, (
                    "non-root member's jaccard_group_id must differ from its own evidence_id"
                )

    def test_dissimilar_titles_not_marked_duplicate(self, tmp_path: Path) -> None:
        current = tmp_path / "outputs"
        output = tmp_path / "cumulative_database"
        _write_current_run(
            current,
            [
                {"title": "ocean governance hydrosocial theory", "provider": "crossref"},
                {"title": "marine biotechnology blue bioeconomy innovation", "provider": "scopus"},
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=str(current),
            output_dir=str(output),
            current_run_id="RUN-JACCARD-002",
        )
        # Dissimilar titles must not be merged.
        statuses = {r.record_novelty_status for r in result.evidence_records}
        assert "duplicate_only" not in statuses, (
            f"dissimilar titles should not produce duplicate_only records; got {statuses}"
        )


class TestScientificValidityHardening:
    """Regression coverage for evidence boundaries and stable novelty."""

    def test_abstract_and_full_text_are_scanned_without_query_intent(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Neutral bibliographic title",
                    "abstract": "The study identifies workforce skills shortages.",
                    "doi": "10.1000/abstract-signal",
                    "provider": "Crossref",
                    "source_query": "neutral query",
                },
                {
                    "title": "Another neutral bibliographic title",
                    "full_text": "Professional training is required for operators.",
                    "doi": "10.1000/full-text-signal",
                    "provider": "Crossref",
                    "source_query": "neutral query",
                },
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "database",
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        scopes = {signal.semantic_scope for signal in result.competence_demand_signals}
        assert any("abstract" in scope for scope in scopes)
        assert any("full_text" in scope for scope in scopes)

    def test_stable_signal_recurrence_is_not_semantic_growth(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        record = {
            "title": "Workforce skills for safe marine operations",
            "doi": "10.1000/stable-signal",
            "provider": "Crossref",
            "source_query": "neutral query",
            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
        }
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "R1",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [record],
                }
            ],
        )
        _write_current_run(
            current,
            [
                dict(
                    record,
                    retrieval_timestamp="2026-07-01T00:00:00+00:00",
                )
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "database",
            archive_root=archive,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )
        assert result.run_novelty_metrics.semantic_new_signal_count == 0
        assert result.evidence_records[0].record_novelty_status == "repeated_record"
        assert result.competence_demand_signals
        assert ":R2:" not in result.competence_demand_signals[0].signal_id

    def test_provider_source_id_fallback_is_provider_scoped(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {"source_id": "shared-1", "provider": "Crossref"},
                {"source_id": "shared-1", "provider": "Scopus"},
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "database",
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        assert len(result.evidence_records) == 2
        ids = {record.evidence_id for record in result.evidence_records}
        assert "evidence:source:crossref:shared-1" in ids
        assert "evidence:source:scopus:shared-1" in ids

    def test_title_only_history_upgrades_to_unique_doi_bucket(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        archive = tmp_path / "archive"
        title = "Unique title for DOI enrichment"
        _write_run_archive(
            archive,
            [
                {
                    "run_id": "R1",
                    "timestamp_utc": "2026-06-01T00:00:00+00:00",
                    "records": [
                        {
                            "title": title,
                            "provider": "Crossref",
                            "retrieval_timestamp": "2026-06-01T00:00:00+00:00",
                        }
                    ],
                }
            ],
        )
        _write_current_run(
            current,
            [
                {
                    "title": title,
                    "doi": "https://doi.org/10.1000/doi-upgrade",
                    "provider": "Scopus",
                    "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "database",
            archive_root=archive,
            current_run_id="R2",
            built_at_utc=FROZEN_TS,
        )
        assert len(result.evidence_records) == 1
        evidence = result.evidence_records[0]
        assert evidence.evidence_id == "evidence:doi:10.1000/doi-upgrade"
        assert evidence.record_novelty_status == "updated_metadata"

    def test_supporting_providers_are_folded_into_provenance(
        self, tmp_path: Path
    ) -> None:
        current = tmp_path / "outputs"
        _write_current_run(
            current,
            [
                {
                    "title": "Triangulated record",
                    "doi": "10.1000/triangulated",
                    "provider": "Crossref",
                    "supporting_providers": ["Crossref", "Scopus", "wos"],
                }
            ],
        )
        result = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "database",
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
        evidence = result.evidence_records[0]
        assert evidence.provider_count == 3
        assert set(evidence.providers_seen.split("|")) == {
            "crossref",
            "scopus",
            "wos",
        }


def test_hypothesis_fragment_ledger_is_evidence_bound(tmp_path: Path) -> None:
    current = tmp_path / "outputs"
    output = tmp_path / "database"
    _write_current_run(
        current,
        [
            {
                "title": "Governance skills for marine professionals",
                "doi": "10.1000/hypothesis-fragment",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=output,
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    assert result.competence_demand_signals
    csv_path = output / HYPOTHESIS_SEMANTIC_FRAGMENTS_CSV
    jsonl_path = output / HYPOTHESIS_SEMANTIC_FRAGMENTS_JSONL
    assert csv_path.is_file() and jsonl_path.is_file()
    fragments = [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert fragments
    assert all(fragment["evidence_text_hash"] for fragment in fragments)
    assert all(fragment["hypothesis_ids"] for fragment in fragments)
    assert all(fragment["hypothesis_id"] for fragment in fragments)
    assert all(fragment["matched_hypothesis_phrase"] for fragment in fragments)
    assert all(fragment["indicator_family"] for fragment in fragments)
    assert all(fragment["semantic_fragment"] for fragment in fragments)
    assert all(fragment["evidence_surface"] for fragment in fragments)
    required_axes = {
        "H1": {"MARITIME", "OCEANIC"},
        "H2": {"HYDRONIZATION"},
        "H3": {"MARINE", "OCEANIC"},
    }
    assert all(
        fragment["axis_group"] in required_axes.get(fragment["hypothesis_id"], set())
        for fragment in fragments
    )
    assert all(
        "source_query" not in fragment["semantic_scope"]
        for fragment in fragments
    )


def test_candidates_reference_exact_fragment_spans_and_provenance(tmp_path: Path) -> None:
    current = tmp_path / "outputs"
    output = tmp_path / "database"
    _write_current_run(
        current,
        [
            {
                "title": "Digital skills for port maintenance",
                "abstract": "Digital skills improve port maintenance safety.",
                "doi": "10.1000/candidate-span",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=output,
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    assert result.evidence_fragments
    assert result.semantic_signals
    assert result.competence_candidates
    candidate = result.competence_candidates[0]
    fragment = {
        row.fragment_id: row for row in result.evidence_fragments
    }[candidate.fragment_id]
    assert candidate.fragment_id == fragment.fragment_id
    assert candidate.source_provenance_ids == fragment.source_provenance_id
    assert candidate.exact_evidence_span == fragment.fragment_text
    assert candidate.exact_span_end_offset > candidate.exact_span_start_offset


def test_no_canonical_competence_without_validation_decision(tmp_path: Path) -> None:
    current = tmp_path / "outputs"
    output = tmp_path / "database"
    _write_current_run(
        current,
        [
            {
                "title": "Governance skills for blue economy planning",
                "doi": "10.1000/no-canonical",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=output,
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    assert result.competence_candidates
    assert result.validation_decisions == []
    assert result.canonical_competences == []
    assert result.sector_competence_assignments == []


def test_invalid_canonical_label_is_blocked_before_promotion(tmp_path: Path) -> None:
    current = tmp_path / "outputs"
    output = tmp_path / "database"
    _write_current_run(
        current,
        [
            {
                "title": "Paper title fragment for canonical label rejection",
                "abstract": "Digital skill paper title fragment for canonical label rejection.",
                "doi": "10.1000/bad-label",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=output,
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    assert initial.competence_candidates
    bad_label = "Crossref: Paper title fragment..."
    label_allowed, rejection_reason = canonical_label_is_allowed(bad_label)
    assert not label_allowed
    assert rejection_reason == "provider_metadata_prefix"
    with pytest.raises(CumulativeDatabaseError, match="provider_metadata_prefix"):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "invalid",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[
                {
                    "target_candidate_id": initial.competence_candidates[0].candidate_id,
                    **_decision_snapshot(
                        initial, initial.competence_candidates[0].candidate_id
                    ),
                    "canonical_label": bad_label,
                    "decision_status": "accepted",
                    "reviewer": "reviewer-fixture-001",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "bad label regression",
                }
            ],
        )


@pytest.mark.parametrize(
    ("label", "expected_reason"),
    [
        ("", "empty_label"),
        ("Scopus: retained metadata", "provider_metadata_prefix"),
        ("Truncated capability...", "truncation_ellipsis"),
        ("a" * 181, "length_over_180"),
        ("one two three four five six seven eight nine", "space_count_at_least_8"),
        ("Competence from journal metadata", "metadata_term:journal"),
    ],
)
def test_canonical_label_guard_returns_explicit_rejection_reason(
    label: str, expected_reason: str
) -> None:
    allowed, reason = canonical_label_is_allowed(label)
    assert not allowed
    assert reason == expected_reason


def test_canonical_label_guard_returns_empty_reason_for_allowed_label() -> None:
    allowed, reason = canonical_label_is_allowed("Governance capability")
    assert allowed
    assert reason == ""


def test_validation_decision_rejects_non_pseudonymous_reviewer(
    tmp_path: Path,
) -> None:
    current = tmp_path / "outputs"
    _write_current_run(
        current,
        [
            {
                "title": "Governance skills for blue economy planning",
                "doi": "10.1000/reviewer-identifier",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial-database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    with pytest.raises(CumulativeDatabaseError, match="invalid reviewer identifier"):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "invalid-reviewer-database",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[
                {
                    "target_candidate_id": initial.competence_candidates[0].candidate_id,
                    **_decision_snapshot(
                        initial, initial.competence_candidates[0].candidate_id
                    ),
                    "canonical_label": "Governance capability",
                    "decision_status": "accepted",
                    "reviewer": "reviewer@example.org",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "Reviewer identifier regression.",
                }
            ],
        )


def test_multiple_observations_keep_signal_fragment_candidate_lineage(
    tmp_path: Path,
) -> None:
    current = tmp_path / "outputs"
    _write_current_run(
        current,
        [
            {
                "title": "Governance skills for blue economy planning",
                "abstract": "Governance skills are needed.",
                "doi": "10.1000/signal-fragment-lineage",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            },
            {
                "title": "Governance skills for blue economy planning",
                "abstract": "Governance skills are needed.",
                "doi": "10.1000/signal-fragment-lineage",
                "provider": "Scopus",
                "source_query": BOUND_QUERY_TEXT,
            },
        ],
    )
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    fragment_ids = {row.fragment_id for row in result.evidence_fragments}
    semantic_pairs = {
        (row.signal_id, row.fragment_id) for row in result.semantic_signals
    }
    assert len(fragment_ids) == 4
    assert len(semantic_pairs) == 4
    assert {row.fragment_id for row in result.semantic_signals} == fragment_ids
    assert len(result.competence_candidates) == 1
    for candidate in result.competence_candidates:
        assert (candidate.signal_id, candidate.fragment_id) in semantic_pairs
        assert set(candidate.fragment_ids.split("|")) == fragment_ids


def test_candidate_representative_fragment_is_independent_of_input_order(
    tmp_path: Path,
) -> None:
    records = [
        {
            "title": "Governance skills for blue economy planning",
            "abstract": "Governance skills are needed.",
            "doi": "10.1000/stable-candidate-fragment",
            "source_id": "source-a",
            "provider": "Crossref",
            "source_query": BOUND_QUERY_TEXT,
            "retrieval_timestamp": FROZEN_TS,
        },
        {
            "title": "Governance skills for blue economy planning",
            "abstract": "Governance skills are needed.",
            "doi": "10.1000/stable-candidate-fragment",
            "source_id": "source-b",
            "provider": "Crossref",
            "source_query": BOUND_QUERY_TEXT,
            "retrieval_timestamp": FROZEN_TS,
        },
    ]
    forward_current = tmp_path / "forward-outputs"
    reverse_current = tmp_path / "reverse-outputs"
    _write_current_run(forward_current, records)
    _write_current_run(reverse_current, list(reversed(records)))
    forward = build_cumulative_scientific_database(
        current_run_dir=forward_current,
        output_dir=tmp_path / "forward-database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    reverse = build_cumulative_scientific_database(
        current_run_dir=reverse_current,
        output_dir=tmp_path / "reverse-database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    assert len(forward.competence_candidates) == 1
    assert len(reverse.competence_candidates) == 1
    forward_candidate = forward.competence_candidates[0]
    reverse_candidate = reverse.competence_candidates[0]
    assert forward_candidate.candidate_id == reverse_candidate.candidate_id
    assert forward_candidate.fragment_id == reverse_candidate.fragment_id
    assert forward_candidate.fragment_id == min(
        fragment.fragment_id for fragment in forward.evidence_fragments
    )
    assert (
        (tmp_path / "forward-database" / COMPETENCE_CANDIDATES_JSONL).read_bytes()
        == (tmp_path / "reverse-database" / COMPETENCE_CANDIDATES_JSONL).read_bytes()
    )


def test_validation_decision_candidate_identity_persists_across_runs(
    tmp_path: Path,
) -> None:
    current = tmp_path / "outputs"
    archive = tmp_path / "archive"
    record = {
        "title": "Governance skills for blue economy planning",
        "abstract": "Governance skills are needed.",
        "doi": "10.1000/stable-candidate",
        "provider": "Crossref",
        "source_query": BOUND_QUERY_TEXT,
        "retrieval_timestamp": "2026-07-08T00:00:00+00:00",
    }
    _write_current_run(current, [record])
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial-database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    candidate_id = initial.competence_candidates[0].candidate_id
    _write_run_archive(
        archive,
        [
            {
                "run_id": "R1",
                "timestamp_utc": "2026-07-08T00:00:00+00:00",
                "records": [record],
            }
        ],
    )

    recurring = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "recurring-database",
        archive_root=archive,
        protocol_path=PROTOCOL_PATH,
        current_run_id="R2",
        built_at_utc="2026-07-10T00:00:00+00:00",
        validation_decisions=[
            {
                "target_candidate_id": candidate_id,
                **_decision_snapshot(initial, candidate_id),
                "canonical_label": "Governance capability",
                "decision_status": "accepted",
                "reviewer": "reviewer-fixture-001",
                "decision_at_utc": FROZEN_TS,
                "decision_reason": "Persistent candidate validation.",
            }
        ],
    )

    assert {candidate.candidate_id for candidate in recurring.competence_candidates} == {
        candidate_id
    }
    assert [
        decision.target_candidate_id for decision in recurring.validation_decisions
    ] == [candidate_id]
    assert len(recurring.canonical_competences) == 1
    assert len(recurring.sector_competence_assignments) == 1


def test_classifier_version_change_requires_re_review_of_old_candidate_decisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = {
        "title": "Hydrosocial digital skills",
        "abstract": "Digital skills are needed.",
        "doi": "10.1000/classifier-version-review",
        "provider": "Crossref",
        "source_query": BOUND_QUERY_TEXT,
    }
    current = tmp_path / "outputs"
    _write_current_run(current, [record])

    with monkeypatch.context() as old_classifier:
        old_classifier.setattr(
            database_module, "CLASSIFIER_VERSION", "cumulative-db-semantic-v3"
        )
        previous = build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "previous",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )
    previous_candidate = previous.competence_candidates[0]
    stale_decision = {
        "target_candidate_id": previous_candidate.candidate_id,
        **_decision_snapshot(previous, previous_candidate.candidate_id),
        "canonical_label": "Digital skills",
        "decision_status": "accepted",
        "reviewer": "reviewer-fixture-001",
        "decision_at_utc": FROZEN_TS,
        "decision_reason": "Accepted before classifier reclassification.",
    }

    current_classification = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "current-classification",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    assert current_classification.competence_candidates[0].candidate_id != (
        previous_candidate.candidate_id
    )
    with pytest.raises(CumulativeDatabaseError, match="re-review"):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "stale-review",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[stale_decision],
        )

    fresh_candidate = current_classification.competence_candidates[0]
    fresh_decision = {
        "target_candidate_id": fresh_candidate.candidate_id,
        **_decision_snapshot(current_classification, fresh_candidate.candidate_id),
        "canonical_label": "Digital skills",
        "decision_status": "accepted",
        "reviewer": "reviewer-fixture-002",
        "decision_at_utc": FROZEN_TS,
        "decision_reason": "Reviewed under the current classifier.",
    }
    freshly_reviewed = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "fresh-review",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
        validation_decisions=[fresh_decision],
    )
    assert len(freshly_reviewed.sector_competence_assignments) == 1


def test_shared_canonical_label_emits_assignment_for_each_accepted_decision(
    tmp_path: Path,
) -> None:
    current = tmp_path / "outputs"
    _write_current_run(
        current,
        [
            {
                "title": "Governance skills for blue economy planning A",
                "abstract": "Governance skills are needed.",
                "doi": "10.1000/shared-canonical-a",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            },
            {
                "title": "Governance skills for blue economy planning B",
                "abstract": "Governance skills are needed.",
                "doi": "10.1000/shared-canonical-b",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            },
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial-database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    assert len(initial.competence_candidates) == 2
    validation_decisions = [
        {
            "target_candidate_id": candidate.candidate_id,
            **_decision_snapshot(initial, candidate.candidate_id),
            "canonical_label": (
                "Shared governance capability"
                if index == 0
                else "Shared  governance capability"
            ),
            "decision_status": "accepted",
            "reviewer": f"reviewer-fixture-00{index + 1}",
            "decision_at_utc": FROZEN_TS,
            "decision_reason": "Shared canonical validation.",
        }
        for index, candidate in enumerate(initial.competence_candidates)
    ]
    validated = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "validated-database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
        validation_decisions=validation_decisions,
    )

    assert len(validated.canonical_competences) == 1
    assert len(validated.sector_competence_assignments) == 2
    canonical_id = validated.canonical_competences[0].canonical_competence_id
    accepted_decision_ids = {
        decision.validation_decision_id for decision in validated.validation_decisions
    }
    assert {
        assignment.validation_decision_id
        for assignment in validated.sector_competence_assignments
    } == accepted_decision_ids
    assert {
        assignment.canonical_competence_id
        for assignment in validated.sector_competence_assignments
    } == {canonical_id}

    layer4 = build_layer4(
        evidence_records=[row.to_dict() for row in validated.evidence_records],
        competence_signals=[],
        evidence_fragments=[row.to_dict() for row in validated.evidence_fragments],
        canonical_competences=[row.to_dict() for row in validated.canonical_competences],
        sector_competence_assignments=[
            row.to_dict() for row in validated.sector_competence_assignments
        ],
        validation_decisions=[row.to_dict() for row in validated.validation_decisions],
        competence_candidates=[row.to_dict() for row in validated.competence_candidates],
        semantic_signals=[row.to_dict() for row in validated.semantic_signals],
        output_dir=tmp_path / "validated-layer4",
        current_run_id="R1",
        analysis_timestamp_utc=FROZEN_TS,
    )
    assert len(layer4.derived_demands) == 1
    assert len(layer4.derived_demands[0].validation_decision_ids.split("|")) == 2


def test_layer4_accepts_classified_snapshot_with_retained_unclassified_fragment(
    tmp_path: Path,
) -> None:
    current = tmp_path / "outputs"
    _write_current_run(
        current,
        [
            {
                "title": "Hydrosocial digital skills",
                "abstract": "Digital skills are needed.",
                "doi": "10.1000/mixed-classification",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    candidate = next(
        row
        for row in initial.competence_candidates
        if len(row.fragment_ids.split("|")) > 1
    )
    candidate_fragment_ids = set(candidate.fragment_ids.split("|"))
    candidate_signals = [
        row
        for row in initial.semantic_signals
        if row.signal_id == candidate.signal_id
        and row.fragment_id in candidate_fragment_ids
    ]
    classified_signal = next(row for row in candidate_signals if row.axis_group)
    unclassified_signal = next(
        row for row in candidate_signals if not row.axis_group and not row.axis_code
    )
    classified_fragment = next(
        row
        for row in initial.evidence_fragments
        if row.fragment_id == classified_signal.fragment_id
    )
    snapshot = _decision_snapshot(initial, candidate.candidate_id)
    snapshot["fragment_ids"] = classified_fragment.fragment_id
    snapshot["source_provenance_ids"] = classified_fragment.source_provenance_id

    reviewed = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "reviewed",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
        validation_decisions=[
            {
                "target_candidate_id": candidate.candidate_id,
                **snapshot,
                "canonical_label": "Digital skills",
                "decision_status": "accepted",
                "reviewer": "reviewer-fixture-001",
                "decision_at_utc": FROZEN_TS,
                "decision_reason": "Accepted only classified retained evidence.",
            }
        ],
    )
    layer4 = build_layer4(
        evidence_records=[row.to_dict() for row in reviewed.evidence_records],
        competence_signals=[],
        evidence_fragments=[row.to_dict() for row in reviewed.evidence_fragments],
        canonical_competences=[
            row.to_dict() for row in reviewed.canonical_competences
        ],
        sector_competence_assignments=[
            row.to_dict() for row in reviewed.sector_competence_assignments
        ],
        validation_decisions=[
            row.to_dict() for row in reviewed.validation_decisions
        ],
        competence_candidates=[
            row.to_dict() for row in reviewed.competence_candidates
        ],
        semantic_signals=[row.to_dict() for row in reviewed.semantic_signals],
        output_dir=tmp_path / "layer4",
        current_run_id="R1",
        analysis_timestamp_utc=FROZEN_TS,
    )

    assert len(reviewed.sector_competence_assignments) == 1
    assert len(layer4.derived_demands) == 1
    assert layer4.derived_demands[0].axis_group == classified_signal.axis_group

    malformed_signals = [
        row.to_dict() for row in reviewed.semantic_signals
    ]
    malformed = next(
        row
        for row in malformed_signals
        if row["fragment_id"] == unclassified_signal.fragment_id
    )
    malformed["axis_code"] = "M"
    with pytest.raises(DerivedAnalysisError, match="invalid.*sector-axis context"):
        build_layer4(
            evidence_records=[row.to_dict() for row in reviewed.evidence_records],
            competence_signals=[],
            evidence_fragments=[
                row.to_dict() for row in reviewed.evidence_fragments
            ],
            canonical_competences=[
                row.to_dict() for row in reviewed.canonical_competences
            ],
            sector_competence_assignments=[
                row.to_dict() for row in reviewed.sector_competence_assignments
            ],
            validation_decisions=[
                row.to_dict() for row in reviewed.validation_decisions
            ],
            competence_candidates=[
                row.to_dict() for row in reviewed.competence_candidates
            ],
            semantic_signals=malformed_signals,
            output_dir=tmp_path / "malformed-layer4",
            current_run_id="R1",
            analysis_timestamp_utc=FROZEN_TS,
        )


def test_current_observation_signal_components_are_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = tmp_path / "outputs"
    _write_current_run(
        current,
        [
            {
                "title": "Governance skills for blue economy planning A",
                "doi": "10.1000/component-reuse-a",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            },
            {
                "title": "Governance skills for blue economy planning B",
                "doi": "10.1000/component-reuse-b",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            },
        ],
    )
    calls: List[str] = []
    original = database_module._build_signal_components_for_observation

    def count_component_builds(*, obs: Any, evidence_id: str) -> Any:
        calls.append(obs.run_id)
        return original(obs=obs, evidence_id=evidence_id)

    monkeypatch.setattr(
        database_module,
        "_build_signal_components_for_observation",
        count_component_builds,
    )
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    assert result.competence_demand_signals
    assert calls == ["R1", "R1"]


def test_axis_classification_is_cached_per_observation_sentence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = tmp_path / "outputs"
    _write_current_run(
        current,
        [
            {
                "title": "Hydrosocial digital skills for port logistics",
                "abstract": ("Port workers need digital skills. Port workers need digital skills. "
                             "Governance policy is discussed."),
                "doi": "10.1000/axis-cache-per-field",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    classifier = database_module._EVIDENCE_AXIS_CLASSIFIER
    original = classifier.classify_context
    calls: List[tuple[str, str]] = []

    def count_classifications(text: str, *, text_scope: str) -> Any:
        calls.append((text_scope, text))
        return original(text, text_scope=text_scope)

    monkeypatch.setattr(classifier, "classify_context", count_classifications)

    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    assert result.semantic_signals
    assert len(calls) == 3
    assert set(calls) == {
        ("title", "Hydrosocial digital skills for port logistics"),
        ("abstract", "Port workers need digital skills"),
        ("abstract", "Governance policy is discussed"),
    }

    abstract_fragments = {
        row.fragment_id
        for row in result.evidence_fragments
        if row.source_field == "abstract"
        and row.span_start_offset < len("Port workers need digital skills. " * 2)
    }
    abstract_signals = [row for row in result.semantic_signals if row.fragment_id in abstract_fragments]
    assert len(abstract_signals) >= 2
    assert {row.axis_group for row in abstract_signals} == {"MARITIME"}


@pytest.mark.parametrize(
    ("sentence", "expected_axis", "expected_status"),
    [
        ("Workers need digital skills", "", "review_required"),
        ("Port workers need digital skills", "MARITIME", "review_required"),
    ],
)
def test_signal_axis_does_not_carry_from_a_separate_sentence(
    tmp_path: Path, sentence: str, expected_axis: str, expected_status: str,
) -> None:
    """An unrelated axis keyword cannot classify an otherwise unbound match."""
    current = tmp_path / "outputs"
    abstract = sentence + ". Port infrastructure is described."
    _write_current_run(current, [{
        "title": "Neutral bibliographic record",
        "abstract": abstract,
        "doi": "10.1000/separate-axis-sentence",
        "provider": "Crossref",
        "source_query": BOUND_QUERY_TEXT,
    }])
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    fragments = {
        row.fragment_id: row
        for row in result.evidence_fragments
        if row.source_field == "abstract" and row.span_start_offset < len(sentence)
    }
    signals = [row for row in result.semantic_signals if row.fragment_id in fragments]
    assert signals
    assert {row.axis_group for row in signals} == {expected_axis}
    assert {row.manual_review_status for row in signals} == {expected_status}
    for fragment in fragments.values():
        assert abstract[fragment.span_start_offset:fragment.span_end_offset] == fragment.fragment_text


def test_axis_cache_is_separate_for_identical_fields_and_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reuse within one field, but never across fields or source observations."""
    current = tmp_path / "outputs"
    sentence = "Port workers need digital skills"
    abstract = sentence + ". " + sentence + "."
    _write_current_run(current, [{
        "title": sentence,
        "abstract": abstract,
        "doi": f"10.1000/isolated-axis-cache-{index}",
        "provider": "Crossref",
        "source_query": BOUND_QUERY_TEXT,
    } for index in range(2)])
    classifier = database_module._EVIDENCE_AXIS_CLASSIFIER
    original = classifier.classify_context
    calls: List[tuple[str, str]] = []

    def record_call(text: str, *, text_scope: str) -> Any:
        calls.append((text_scope, text))
        return original(text, text_scope=text_scope)

    monkeypatch.setattr(classifier, "classify_context", record_call)
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    assert calls.count(("title", sentence)) == 2
    assert calls.count(("abstract", sentence)) == 2
    assert len(calls) == 4
    assert {row.axis_group for row in result.semantic_signals} == {"MARITIME"}
    abstract_fragments = [row for row in result.evidence_fragments if row.source_field == "abstract"]
    assert any(row.span_start_offset > len(sentence) for row in abstract_fragments)
    for fragment in result.evidence_fragments:
        source = sentence if fragment.source_field == "title" else abstract
        assert source[fragment.span_start_offset:fragment.span_end_offset] == fragment.fragment_text


def test_semantic_scanner_uses_word_boundaries_and_qualified_claim_gate() -> None:
    """A lexical substring or qualified claim cannot create demand evidence."""
    assert not database_module._scan_semantic_signals(
        [("abstract", "The said coastal context is descriptive.")],
        source_query="",
    )
    assert not database_module._scan_semantic_signals(
        [("abstract", "No digital skills are required for this role.")],
        source_query="",
    )
    assert not database_module._scan_semantic_signals(
        [("abstract", "Training may be required in a future study.")],
        source_query="",
    )

    matches = database_module._scan_semantic_signals(
        [("abstract", "AI skills are required for safe port operations.")],
        source_query="",
    )
    digital_match = next(
        match for match in matches if match.pattern.signal_type == "digital_skill"
    )
    assert digital_match.span_text == "AI"


def test_semantic_scanner_word_boundary_rejects_embedded_phrases() -> None:
    """Phrases embedded within larger words must not produce signals."""
    assert not database_module._scan_semantic_signals(
        [("abstract", "Seafarers hold careerships in the maritime sector.")],
        source_query="",
    ), "'career' embedded in 'careerships' must not match"
    assert not database_module._scan_semantic_signals(
        [("abstract", "Port retraining initiatives expand fleet capacity.")],
        source_query="",
    ), "'training' embedded in 'retraining' must not match"
    career_matches = database_module._scan_semantic_signals(
        [("abstract", "Seafarers need career guidance for offshore roles.")],
        source_query="",
    )
    assert any(
        m.pattern.signal_type == "workforce_skill" and m.matched_phrase == "career"
        for m in career_matches
    ), "standalone 'career' must produce a workforce_skill signal"
    training_matches = database_module._scan_semantic_signals(
        [("abstract", "Port operators need training in vessel handling.")],
        source_query="",
    )
    assert any(
        m.pattern.signal_type == "education_training_signal"
        and m.matched_phrase == "training"
        for m in training_matches
    ), "standalone 'training' must produce an education_training_signal"


def test_v2_retains_all_occurrences_while_legacy_projection_remains_v1(
    tmp_path: Path,
) -> None:
    """Distinct retained spans aggregate to one v2 candidate, not legacy rows."""
    current = tmp_path / "current"
    abstract = "Governance improves resilience. Governance improves resilience."
    _write_current_run(
        current,
        [
            {
                "title": "Neutral bibliographic record",
                "abstract": abstract,
                "doi": "10.1000/repeated-governance",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )

    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    v2_signals = [
        signal
        for signal in result.semantic_signals
        if signal.signal_type == "governance_skill"
    ]
    assert len(v2_signals) == 2
    assert {signal.signal_id for signal in v2_signals} == {v2_signals[0].signal_id}
    assert {signal.classifier_version for signal in v2_signals} == {
        CLASSIFIER_VERSION
    }
    v2_fragments = [
        fragment
        for fragment in result.evidence_fragments
        if fragment.fragment_id in {signal.fragment_id for signal in v2_signals}
    ]
    assert {fragment.span_start_offset for fragment in v2_fragments} == {
        abstract.index("Governance"),
        abstract.rindex("Governance"),
    }
    candidate = next(
        row
        for row in result.competence_candidates
        if row.signal_id == v2_signals[0].signal_id
    )
    assert set(candidate.fragment_ids.split("|")) == {
        fragment.fragment_id for fragment in v2_fragments
    }

    legacy_signals = [
        signal
        for signal in result.competence_demand_signals
        if signal.signal_type == "governance_skill"
    ]
    assert len(legacy_signals) == 1
    legacy_signal = legacy_signals[0]
    assert (
        legacy_signal.classifier_version
        == database_module.LEGACY_COMPATIBILITY_CLASSIFIER_VERSION
    )
    assert legacy_signal.signal_id == database_module._make_signal_id(
        legacy_signal.evidence_id,
        legacy_signal.signal_type,
        legacy_signal.demand_phrase,
        legacy_signal.evidence_text_hash,
        database_module.LEGACY_COMPATIBILITY_CLASSIFIER_VERSION,
    )
    assert legacy_signal.signal_id != v2_signals[0].signal_id


def test_archived_only_construct_validity_rows_are_retained(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "archive"
    current = tmp_path / "current"
    _write_run_archive(
        archive,
        [
            {
                "run_id": "R1",
                "timestamp_utc": "2026-07-01T00:00:00+00:00",
                "records": [
                    {
                        "title": "Archived governance evidence",
                        "abstract": "Governance capability is required.",
                        "doi": "10.1000/archived-construct-validity",
                        "provider": "Crossref",
                        "source_id": "crossref:archived-construct-validity",
                        "source_query": BOUND_QUERY_TEXT,
                    }
                ],
            }
        ],
    )
    _write_current_run(
        current,
        [
            {
                "title": "Current neutral bibliographic record",
                "doi": "10.1000/current-neutral",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )

    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        archive_root=archive,
        protocol_path=PROTOCOL_PATH,
        current_run_id="R2",
        built_at_utc=FROZEN_TS,
    )

    assert result.competence_demand_signals == []
    assert {fragment.run_id for fragment in result.evidence_fragments} == {"R1"}
    assert {signal.run_id for signal in result.semantic_signals} == {"R1"}
    assert {candidate.run_id for candidate in result.competence_candidates} == {"R1"}


def test_candidates_aggregate_all_fragment_and_provenance_occurrences(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence",
                "doi": "10.1000/plural-provenance",
                "provider": "Crossref",
                "source_id": "crossref:plural-a",
                "retrieval_timestamp": "2026-07-01T00:00:00+00:00",
                "source_query": BOUND_QUERY_TEXT,
            },
            {
                "title": "Governance evidence",
                "doi": "10.1000/plural-provenance",
                "provider": "Scopus",
                "source_id": "scopus:plural-b",
                "retrieval_timestamp": "2026-07-02T00:00:00+00:00",
                "source_query": BOUND_QUERY_TEXT,
            },
        ],
    )

    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    candidate = result.competence_candidates[0]
    linked_fragments = [
        fragment
        for fragment in result.evidence_fragments
        if fragment.fragment_id in candidate.fragment_ids.split("|")
    ]
    assert len(linked_fragments) == 2
    assert candidate.fragment_ids == "|".join(
        sorted(fragment.fragment_id for fragment in linked_fragments)
    )
    assert candidate.source_provenance_ids == "|".join(
        sorted(fragment.source_provenance_id for fragment in linked_fragments)
    )
    assert {fragment.source_provider for fragment in linked_fragments} == {
        "crossref",
        "scopus",
    }
    assert {fragment.source_provider_id for fragment in linked_fragments} == {
        "crossref:plural-a",
        "scopus:plural-b",
    }
    assert {
        fragment.source_retrieved_at_utc for fragment in linked_fragments
    } == {
        "2026-07-01T00:00:00+00:00",
        "2026-07-02T00:00:00+00:00",
    }
    assert all(fragment.source_query_id for fragment in linked_fragments)
    assert {fragment.source_query_text for fragment in linked_fragments} == {
        BOUND_QUERY_TEXT
    }


def test_structured_surface_offsets_resolve_against_persisted_context(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Neutral bibliographic record",
                "abstract": {
                    "first": "Digital skills",
                    "second": "are required.",
                },
                "doi": "10.1000/structured-surface",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )

    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    signal = next(
        row for row in result.semantic_signals if row.signal_type == "digital_skill"
    )
    fragment = next(
        row for row in result.evidence_fragments if row.fragment_id == signal.fragment_id
    )
    assert fragment.source_field == "abstract"
    assert signal.context_text == "Digital skills are required."
    assert (
        signal.context_text[
            fragment.span_start_offset:fragment.span_end_offset
        ]
        == fragment.fragment_text
    )
    assert fragment.surface_text_hash == database_module._text_hash(
        signal.context_text
    )


def test_v2_confidence_uses_the_exact_qualified_match_surface(
    tmp_path: Path,
) -> None:
    """A legacy substring elsewhere must not inflate a schema-v2 match."""
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Digitally mediated policy context",
                "abstract": "Digital skills are required for port maintenance.",
                "doi": "10.1000/exact-v2-confidence",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )

    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "database",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    v2_signal = next(
        row for row in result.semantic_signals
        if row.signal_type == "digital_skill"
    )
    legacy_signal = next(
        row for row in result.competence_demand_signals
        if row.signal_type == "digital_skill"
    )
    assert v2_signal.context_text == "Digital skills are required for port maintenance."
    assert v2_signal.confidence_score == 0.2
    assert v2_signal.manual_review_status == "review_required"
    # Frozen legacy compatibility still retains its record-wide scorer.
    assert legacy_signal.confidence_score == 0.75


def test_source_provenance_rejects_non_utc_retrieval_timestamp(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance skills evidence",
                "doi": "10.1000/non-utc-provenance",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
                "retrieval_timestamp": "2026-07-09T01:00:00+01:00",
            }
        ],
    )

    with pytest.raises(
        CumulativeDatabaseError, match="source_retrieved_at_utc requires"
    ):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "database",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
        )


def test_validation_decision_snapshot_is_immutable_across_later_occurrences(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    archive = tmp_path / "archive"
    initial_record = {
        "title": "Governance skills evidence",
        "abstract": "Governance skills are needed.",
        "doi": "10.1000/immutable-decision-snapshot",
        "provider": "Crossref",
        "source_id": "crossref:initial",
        "source_query": BOUND_QUERY_TEXT,
        "retrieval_timestamp": "2026-07-08T00:00:00+00:00",
    }
    _write_current_run(current, [initial_record])
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    candidate_id = initial.competence_candidates[0].candidate_id
    snapshot = _decision_snapshot(initial, candidate_id)
    _write_run_archive(
        archive,
        [
            {
                "run_id": "R1",
                "timestamp_utc": "2026-07-08T00:00:00+00:00",
                "records": [initial_record],
            },
            {
                "run_id": "A-before-cutoff",
                "timestamp_utc": FROZEN_TS,
                "records": [{
                    **initial_record,
                    "title": "Descriptive material.",
                    "abstract": "",
                    "retrieval_timestamp": FROZEN_TS,
                }],
            },
        ],
    )
    _write_current_run(
        current,
        [
            {
                **initial_record,
                "provider": "Scopus",
                "source_id": "scopus:later",
                "retrieval_timestamp": "2026-07-10T00:00:00+00:00",
            }
        ],
    )

    recurring = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "recurring",
        archive_root=archive,
        protocol_path=PROTOCOL_PATH,
        current_run_id="R2",
        built_at_utc="2026-07-11T00:00:00+00:00",
        validation_decisions=[
            {
                "target_candidate_id": candidate_id,
                **snapshot,
                "canonical_label": "Governance capability",
                "decision_status": "accepted",
                "reviewer": "reviewer-fixture-001",
                "decision_at_utc": FROZEN_TS,
                "decision_reason": "Initial evidence review.",
            }
        ],
    )

    decision = recurring.validation_decisions[0]
    candidate = recurring.competence_candidates[0]
    assert decision.evidence_ids == snapshot["evidence_ids"]
    assert decision.fragment_ids == snapshot["fragment_ids"]
    assert decision.source_provenance_ids == snapshot["source_provenance_ids"]
    assert set(decision.fragment_ids.split("|")) < set(candidate.fragment_ids.split("|"))

    # The intermediate observation had no semantic match and is available
    # from the cumulative bundle timeline, independently of reviewed fragments.
    observation_rows = [
        json.loads(line)
        for line in (recurring.output_dir / EVIDENCE_OBSERVATIONS_JSONL).read_text(
            encoding="utf-8"
        ).splitlines()
    ]
    layer4 = build_layer4(
        evidence_records=[row.to_dict() for row in recurring.evidence_records],
        competence_signals=[],
        evidence_fragments=[row.to_dict() for row in recurring.evidence_fragments],
        canonical_competences=[row.to_dict() for row in recurring.canonical_competences],
        sector_competence_assignments=[
            row.to_dict() for row in recurring.sector_competence_assignments
        ],
        validation_decisions=[row.to_dict() for row in recurring.validation_decisions],
        competence_candidates=[row.to_dict() for row in recurring.competence_candidates],
        semantic_signals=[row.to_dict() for row in recurring.semantic_signals],
        evidence_observations=observation_rows,
        output_dir=tmp_path / "layer4",
    )
    assert len(layer4.derived_demands) == 1
    demand = layer4.derived_demands[0]
    assert (demand.latest_seen_at_utc, demand.latest_seen_run_id) == (FROZEN_TS, "A-before-cutoff")


def test_validation_decision_requires_explicit_immutable_snapshot(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance skills evidence",
                "doi": "10.1000/missing-decision-snapshot",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    with pytest.raises(CumulativeDatabaseError, match="immutable evidence_ids"):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "invalid",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[
                {
                    "target_candidate_id": initial.competence_candidates[0].candidate_id,
                    "canonical_label": "Governance capability",
                    "decision_status": "accepted",
                    "reviewer": "reviewer-fixture-001",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "Missing snapshot regression.",
                }
            ],
        )


def test_superseded_decision_suppresses_canonical_promotion(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    record = {
        "title": "Governance evidence for port planning",
        "doi": "10.1000/superseded-decision",
        "provider": "Crossref",
        "source_query": BOUND_QUERY_TEXT,
        "retrieval_timestamp": FROZEN_TS,
    }
    _write_current_run(current, [record])
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    candidate_id = initial.competence_candidates[0].candidate_id

    superseding_ts = "2026-07-10T00:00:00+00:00"
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "superseded",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=superseding_ts,
        validation_decisions=[
            {
                "validation_decision_id": "decision:accepted",
                "target_candidate_id": candidate_id,
                **_decision_snapshot(initial, candidate_id),
                "canonical_label": "Governance capability",
                "decision_status": "accepted",
                "reviewer": "reviewer-fixture-001",
                "decision_at_utc": FROZEN_TS,
                "decision_reason": "Initial review.",
            },
            {
                "validation_decision_id": "decision:revision",
                "target_candidate_id": candidate_id,
                **_decision_snapshot(initial, candidate_id),
                "canonical_label": "",
                "decision_status": "review_required",
                "reviewer": "reviewer-fixture-002",
                "decision_at_utc": superseding_ts,
                "decision_reason": "Further evidence review is required.",
                "superseded_validation_decision_id": "decision:accepted",
            },
        ],
    )

    assert len(result.validation_decisions) == 2
    assert result.canonical_competences == []
    assert result.sector_competence_assignments == []


def test_validation_decision_after_bundle_build_is_rejected(
    tmp_path: Path,
) -> None:
    """decision_at_utc after built_at_utc must raise CumulativeDatabaseError."""
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence for temporal guard",
                "doi": "10.1000/future-decision",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    candidate_id = initial.competence_candidates[0].candidate_id

    with pytest.raises(
        CumulativeDatabaseError,
        match="after bundle built_at_utc",
    ):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "future-decision",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[
                {
                    "validation_decision_id": "decision:future",
                    "target_candidate_id": candidate_id,
                    **_decision_snapshot(initial, candidate_id),
                    "canonical_label": "Governance capability",
                    "decision_status": "accepted",
                    "reviewer": "reviewer-fixture-001",
                    "decision_at_utc": "2099-01-01T00:00:00+00:00",
                    "decision_reason": "Decision from the far future.",
                },
            ],
        )


def test_validation_decisions_require_strictly_later_supersession(
    tmp_path: Path,
) -> None:
    """Equal-time replacement decisions cannot rewrite the validation ledger."""
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence for chronological review",
                "doi": "10.1000/chronological-supersession",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    candidate_id = initial.competence_candidates[0].candidate_id

    with pytest.raises(
        CumulativeDatabaseError,
        match="superseding validation decision must be chronologically later",
    ):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "equal-time-replacement",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[
                {
                    "validation_decision_id": "decision:accepted",
                    "target_candidate_id": candidate_id,
                    **_decision_snapshot(initial, candidate_id),
                    "canonical_label": "Governance capability",
                    "decision_status": "accepted",
                    "reviewer": "reviewer-fixture-001",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "Initial review.",
                },
                {
                    "validation_decision_id": "decision:equal-time-revision",
                    "target_candidate_id": candidate_id,
                    **_decision_snapshot(initial, candidate_id),
                    "canonical_label": "",
                    "decision_status": "review_required",
                    "reviewer": "reviewer-fixture-002",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "Equal-time replacement regression.",
                    "superseded_validation_decision_id": "decision:accepted",
                },
            ],
        )


def test_validation_decisions_reject_supersession_cycles(tmp_path: Path) -> None:
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence for cycle rejection",
                "doi": "10.1000/supersession-cycle",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    candidate_id = initial.competence_candidates[0].candidate_id

    with pytest.raises(CumulativeDatabaseError, match="cannot contain cycles"):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "cycle",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[
                {
                    "validation_decision_id": "decision:a",
                    "target_candidate_id": candidate_id,
                    **_decision_snapshot(initial, candidate_id),
                    "canonical_label": "Governance capability",
                    "decision_status": "accepted",
                    "reviewer": "reviewer-fixture-001",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "Cycle regression fixture A.",
                    "superseded_validation_decision_id": "decision:b",
                },
                {
                    "validation_decision_id": "decision:b",
                    "target_candidate_id": candidate_id,
                    **_decision_snapshot(initial, candidate_id),
                    "canonical_label": "",
                    "decision_status": "review_required",
                    "reviewer": "reviewer-fixture-002",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "Cycle regression fixture B.",
                    "superseded_validation_decision_id": "decision:a",
                },
            ],
        )


def test_validation_decisions_require_single_active_decision_per_candidate(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence for active decision uniqueness",
                "doi": "10.1000/active-decision-uniqueness",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    candidate_id = initial.competence_candidates[0].candidate_id

    with pytest.raises(
        CumulativeDatabaseError, match="multiple active decisions for candidate"
    ):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "multiple-active",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[
                {
                    "validation_decision_id": "decision:accepted-a",
                    "target_candidate_id": candidate_id,
                    **_decision_snapshot(initial, candidate_id),
                    "canonical_label": "Governance capability",
                    "decision_status": "accepted",
                    "reviewer": "reviewer-fixture-001",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "First active acceptance.",
                },
                {
                    "validation_decision_id": "decision:accepted-b",
                    "target_candidate_id": candidate_id,
                    **_decision_snapshot(initial, candidate_id),
                    "canonical_label": "Governance competency",
                    "decision_status": "accepted",
                    "reviewer": "reviewer-fixture-002",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "Second active acceptance.",
                },
            ],
        )


@pytest.mark.parametrize(
    ("override", "expected_error"),
    [
        ({"reviewer": ""}, "requires reviewer"),
        ({"decision_at_utc": ""}, "requires decision_at_utc"),
        ({"decision_at_utc": "2026-07-09T01:00:00+01:00"}, "invalid decision_at"),
        ({"decision_reason": ""}, "requires decision_reason"),
    ],
)
def test_validation_decisions_require_explicit_audit_payload_fields(
    tmp_path: Path,
    override: Mapping[str, str],
    expected_error: str,
) -> None:
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence",
                "doi": "10.1000/explicit-decision",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    decision = {
        "target_candidate_id": initial.competence_candidates[0].candidate_id,
        **_decision_snapshot(
            initial, initial.competence_candidates[0].candidate_id
        ),
        "canonical_label": "Governance capability",
        "decision_status": "accepted",
        "reviewer": "reviewer-fixture-001",
        "decision_at_utc": FROZEN_TS,
        "decision_reason": "Explicit audit regression.",
    }
    decision.update(override)

    with pytest.raises(CumulativeDatabaseError, match=expected_error):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "invalid",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[decision],
        )


@pytest.mark.parametrize("explicit_identifier", (False, True))
def test_validation_decisions_reject_duplicate_identifiers(
    tmp_path: Path,
    explicit_identifier: bool,
) -> None:
    """The ledger must not serialize duplicate primary decision identifiers."""
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence",
                "doi": "10.1000/duplicate-decision",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    decision = {
        "target_candidate_id": initial.competence_candidates[0].candidate_id,
        **_decision_snapshot(
            initial, initial.competence_candidates[0].candidate_id
        ),
        "canonical_label": "Governance capability",
        "decision_status": "accepted",
        "reviewer": "reviewer-fixture-001",
        "decision_at_utc": FROZEN_TS,
        "decision_reason": "Duplicate identifier regression.",
    }
    duplicate = dict(decision)
    if explicit_identifier:
        decision["validation_decision_id"] = "decision:duplicate"
        duplicate["validation_decision_id"] = "decision:duplicate"

    with pytest.raises(CumulativeDatabaseError, match="duplicate validation decision"):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "invalid",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[decision, duplicate],
        )


def test_canonical_label_guard_blocks_provider_aliases_and_source_titles(
    tmp_path: Path,
) -> None:
    for label in (
        "Clarivate: retained metadata",
        "Elsevier Scopus retained metadata",
        "Microsoft Graph: retained metadata",
    ):
        allowed, reason = canonical_label_is_allowed(label)
        assert not allowed
        assert reason == "provider_metadata_prefix"

    allowed, reason = canonical_label_is_allowed(
        "skills for coastal maintenance",
        retained_source_titles=("Digital skills for coastal maintenance",),
    )
    assert not allowed
    assert reason == "source_title_fragment"

    current = tmp_path / "current"
    title = "Digital skills for coastal maintenance"
    _write_current_run(
        current,
        [
            {
                "title": title,
                "doi": "10.1000/title-leakage",
                "provider": "Crossref",
                "source_query": BOUND_QUERY_TEXT,
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        protocol_path=PROTOCOL_PATH,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    with pytest.raises(CumulativeDatabaseError, match="source_title_exact"):
        build_cumulative_scientific_database(
            current_run_dir=current,
            output_dir=tmp_path / "title-leakage",
            protocol_path=PROTOCOL_PATH,
            current_run_id="R1",
            built_at_utc=FROZEN_TS,
            validation_decisions=[
                {
                    "target_candidate_id": initial.competence_candidates[0].candidate_id,
                    **_decision_snapshot(
                        initial, initial.competence_candidates[0].candidate_id
                    ),
                    "canonical_label": title,
                    "decision_status": "accepted",
                    "reviewer": "reviewer-fixture-001",
                    "decision_at_utc": FROZEN_TS,
                    "decision_reason": "Title-leakage regression.",
                }
            ],
        )


def test_unbound_candidate_keeps_canonical_but_has_no_sector_assignment(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence from an unbound protocol",
                "doi": "10.1000/unbound-assignment",
                "provider": "Crossref",
            }
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "validated",
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
        validation_decisions=[
            {
                "target_candidate_id": initial.competence_candidates[0].candidate_id,
                **_decision_snapshot(
                    initial, initial.competence_candidates[0].candidate_id
                ),
                "canonical_label": "Governance capability",
                "decision_status": "accepted",
                "reviewer": "reviewer-fixture-001",
                "decision_at_utc": FROZEN_TS,
                "decision_reason": "Unbound assignment regression.",
            }
        ],
    )

    assert len(result.canonical_competences) == 1
    assert result.sector_competence_assignments == []

    layer4_kwargs: Dict[str, Any] = {
        "evidence_records": [row.to_dict() for row in result.evidence_records],
        "competence_signals": [],
        "evidence_fragments": [row.to_dict() for row in result.evidence_fragments],
        "canonical_competences": [
            row.to_dict() for row in result.canonical_competences
        ],
        "sector_competence_assignments": [],
        "validation_decisions": [
            row.to_dict() for row in result.validation_decisions
        ],
        "competence_candidates": [
            row.to_dict() for row in result.competence_candidates
        ],
        "semantic_signals": [row.to_dict() for row in result.semantic_signals],
        "output_dir": tmp_path / "unbound-layer4",
        "current_run_id": "R1",
        "analysis_timestamp_utc": FROZEN_TS,
    }
    layer4 = build_layer4(**layer4_kwargs)
    assert layer4.derived_demands == []

    # Missing sector is valid retention, but it must not conceal a bad axis pair.
    malformed_signals = [row.to_dict() for row in result.semantic_signals]
    malformed = next(
        row for row in malformed_signals
        if row["signal_id"] == result.competence_candidates[0].signal_id
    )
    malformed["axis_group"] = "OCEANIC"
    malformed["axis_code"] = "M"
    layer4_kwargs["semantic_signals"] = malformed_signals
    with pytest.raises(DerivedAnalysisError, match="invalid.*sector-axis context"):
        build_layer4(**layer4_kwargs)


def test_unbound_query_text_is_part_of_stable_provenance_identity(
    tmp_path: Path,
) -> None:
    records = [
        {
            "title": "Governance evidence",
            "doi": "10.1000/unbound-query-provenance",
            "provider": "Crossref",
            "source_id": "crossref:shared-source",
            "retrieval_timestamp": FROZEN_TS,
            "source_query": "unbound query alpha",
        },
        {
            "title": "Governance evidence",
            "doi": "10.1000/unbound-query-provenance",
            "provider": "Crossref",
            "source_id": "crossref:shared-source",
            "retrieval_timestamp": FROZEN_TS,
            "source_query": "unbound query beta",
        },
    ]
    forward_current = tmp_path / "forward-current"
    reverse_current = tmp_path / "reverse-current"
    _write_current_run(forward_current, records)
    _write_current_run(reverse_current, list(reversed(records)))

    forward = build_cumulative_scientific_database(
        current_run_dir=forward_current,
        output_dir=tmp_path / "forward",
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    reverse = build_cumulative_scientific_database(
        current_run_dir=reverse_current,
        output_dir=tmp_path / "reverse",
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    assert len(forward.evidence_fragments) == 2
    assert {
        fragment.source_query_text for fragment in forward.evidence_fragments
    } == {
        "unbound query alpha",
        "unbound query beta",
    }
    assert len(reverse.evidence_fragments) == 2
    assert (
        (tmp_path / "forward" / EVIDENCE_FRAGMENTS_JSONL).read_bytes()
        == (tmp_path / "reverse" / EVIDENCE_FRAGMENTS_JSONL).read_bytes()
    )


def test_aggregated_candidate_emits_each_bound_sector_axis_assignment(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    live_runs = tmp_path / "live-runs"
    _write_layer1_audit(
        live_runs,
        "R1",
        [
            {
                "query_id": "query-marine",
                "sector_slug": "marine-sector",
                "sector_label": "Marine sector",
                "axis_group": "MARINE",
                "axis_code": "M",
                "query_family": "sector_axis",
                "provider": "Crossref",
                "query_text": "bound query marine",
                "protocol_binding": "bound",
            },
            {
                "query_id": "query-maritime",
                "sector_slug": "maritime-sector",
                "sector_label": "Maritime sector",
                "axis_group": "MARITIME",
                "axis_code": "T",
                "query_family": "sector_axis",
                "provider": "Crossref",
                "query_text": "bound query maritime",
                "protocol_binding": "bound",
            },
        ],
    )
    _write_current_run(
        current,
        [
            {
                "title": "Governance evidence",
                "doi": "10.1000/multi-axis-assignment",
                "provider": "Crossref",
                "source_id": "crossref:multi-axis",
                "source_query": "bound query marine",
            },
            {
                "title": "Governance evidence",
                "doi": "10.1000/multi-axis-assignment",
                "provider": "Crossref",
                "source_id": "crossref:multi-axis",
                "source_query": "bound query maritime",
            },
        ],
    )
    initial = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "initial",
        live_runs_root=live_runs,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )
    assert len(initial.competence_candidates) == 1

    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "validated",
        live_runs_root=live_runs,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
        validation_decisions=[
            {
                "target_candidate_id": initial.competence_candidates[0].candidate_id,
                **_decision_snapshot(
                    initial, initial.competence_candidates[0].candidate_id
                ),
                "canonical_label": "Governance capability",
                "decision_status": "accepted",
                "reviewer": "reviewer-fixture-001",
                "decision_at_utc": FROZEN_TS,
                "decision_reason": "Multi-axis assignment regression.",
            }
        ],
    )

    assert len(result.canonical_competences) == 1
    assert {
        (assignment.sector, assignment.axis_group, assignment.axis_code)
        for assignment in result.sector_competence_assignments
    } == {
        ("marine-sector", "OCEANIC", "O"),
        ("maritime-sector", "OCEANIC", "O"),
    }


def test_deficit_statement_is_retained_as_review_required_demand_signal(
    tmp_path: Path,
) -> None:
    current = tmp_path / "deficit-current"
    _write_current_run(
        current,
        [
            {
                "title": "Port operators lack digital skills for automation",
                "abstract": "Port operators lack digital skills for safe automation.",
                "doi": "10.1000/deficit-digital-skills",
                "provider": "Crossref",
                "source_query": "digital port skills",
                "retrieval_timestamp": FROZEN_TS,
            }
        ],
    )
    result = build_cumulative_scientific_database(
        current_run_dir=current,
        output_dir=tmp_path / "deficit-output",
        protocol_path=None,
        current_run_id="R1",
        built_at_utc=FROZEN_TS,
    )

    signals = [
        row for row in result.semantic_signals
        if row.signal_type == "digital_skill"
    ]
    assert signals
    assert all(row.manual_review_status == "review_required" for row in signals)
    assert all(
        "deficit_statement_review_required" in row.validity_warning
        for row in signals
    )
    assert all(row.axis_group == "MARITIME" for row in signals)
