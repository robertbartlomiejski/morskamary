"""Regression tests for non-outdated PR #215 review thread fixes.

Each test demonstrates the previous failure mode and verifies the correction.
"""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── helpers ──────────────────────────────────────────────────────────────────


def _load_script(name: str):
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


# ── 1. parse_args forwards CLI arguments ─────────────────────────────────────


class TestStabilityParseArgs:
    """Thread: 'Forward workflow arguments to the stability CLI'."""

    def test_parse_args_honours_sys_argv(self) -> None:
        """parse_args(None) must read sys.argv, not discard it."""
        mod = _load_script("build_run_stability_report")
        with patch.object(
            sys,
            "argv",
            ["prog", "--output-path", "/tmp/custom.json", "--jaccard-threshold", "0.99"],
        ):
            args = mod.parse_args(None)
        assert args.output_path == "/tmp/custom.json"
        assert args.jaccard_threshold == 0.99

    def test_parse_args_explicit_list_still_works(self) -> None:
        mod = _load_script("build_run_stability_report")
        args = mod.parse_args(["--archive-root", "/tmp/ar"])
        assert args.archive_root == "/tmp/ar"


# ── 2. query_id_hash in fingerprint ──────────────────────────────────────────


class TestFingerprintQueryIdHash:
    """Thread: 'Populate every comparability fingerprint dimension'."""

    def test_different_query_universes_produce_different_fingerprints(self) -> None:
        mod = _load_script("build_run_stability_report")
        fp_a, payload_a = mod.build_comparability_fingerprint(
            providers_used=["crossref"],
            query_protocol_version="1.0.0",
            time_windows=[],
            sampling_strategies=[],
            query_id_hash="abc123",
        )
        fp_b, payload_b = mod.build_comparability_fingerprint(
            providers_used=["crossref"],
            query_protocol_version="1.0.0",
            time_windows=[],
            sampling_strategies=[],
            query_id_hash="def456",
        )
        assert fp_a != fp_b
        assert payload_a["query_id_hash"] == "abc123"
        assert payload_b["query_id_hash"] == "def456"

    def test_normalize_query_constraints_extracts_query_id_hash(self) -> None:
        mod = _load_script("build_run_stability_report")
        constraints = {
            "protocol_version": "1.0.0",
            "queries": [
                {"query_id": "Q001", "time_window": {}, "sampling_strategy": {}},
                {"query_id": "Q002", "time_window": {}, "sampling_strategy": {}},
            ],
        }
        result = mod._normalise_query_constraints(constraints)
        expected_hash = hashlib.sha256(
            json.dumps(
                ["Q001", "Q002"],
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        assert result["query_id_hash"] == expected_hash

    def test_runs_without_query_ids_are_skipped_not_compared(
        self, tmp_path: Path
    ) -> None:
        mod = _load_script("build_run_stability_report")
        archive_root = tmp_path / "archive"
        references = []
        for index, run_id in enumerate(("unknown-a", "unknown-b"), start=1):
            run_dir = archive_root / "runs" / run_id
            _write_json(run_dir / "manifest.json", {"run_id": run_id})
            _write_json(run_dir / mod.CONSTRAINTS_REL, {"queries": []})
            references.append(
                {
                    "run_id": run_id,
                    "run_path": f"runs/{run_id}",
                    "timestamp_utc": f"2026-01-0{index}T00:00:00+00:00",
                }
            )

        index_path = archive_root / mod.RUNS_INDEX_REL
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_text(
            "".join(json.dumps(row) + "\n" for row in references),
            encoding="utf-8",
        )
        report = mod.build_run_stability_report(
            archive_root=archive_root,
            output_path=tmp_path / "stability.json",
            jaccard_threshold=0.9,
            new_doi_threshold=0.05,
            axis_stability_threshold=0.95,
            provisional_transitions=2,
        )

        assert report["runs_analyzed"] == 0
        assert report["run_pairs"] == []
        assert [row["reason"] for row in report["runs_skipped"]] == [
            "query_identity_missing",
            "query_identity_missing",
        ]


# ── 3. static-recovery runs excluded ─────────────────────────────────────────


class TestStaticRecoveryExclusion:
    """Thread: 'Exclude static-recovery runs from saturation'."""

    def test_static_recovery_run_is_excluded(self, tmp_path: Path) -> None:
        mod = _load_script("build_run_stability_report")
        archive_root = tmp_path / "archive"
        run_dir = archive_root / "runs" / "static-run"
        run_dir.mkdir(parents=True)
        _write_json(
            run_dir / "manifest.json",
            {"run_id": "static-run", "is_static_recovery_mode": True},
        )
        ref = mod.RunReference(
            run_id="static-run",
            run_path="runs/static-run",
            timestamp_utc="2026-01-01T00:00:00+00:00",
            archived_at="2026-01-01T00:00:00+00:00",
        )
        from src.axis_classifier import AxisClassifier

        result = mod.load_run_snapshot(archive_root, ref, AxisClassifier())
        assert result is None


# ── 4. validation_evidence_ids required ───────────────────────────────────────


class TestValidationEvidenceRequired:
    """Thread: 'Require explicit validation evidence before including supply'."""

    def test_validated_without_evidence_is_rejected(self, tmp_path: Path) -> None:
        mod = _load_script("build_validated_credential_supply_map")
        reg_path = tmp_path / "registry.csv"
        demands_path = tmp_path / "derived_demands.csv"
        with reg_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=mod.REGISTRY_FIELDS)
            writer.writeheader()
            writer.writerow(
                {
                    "credential_supply_id": "SUP-1",
                    "programme_title": "Test Credential",
                    "awarding_institution": "Test Institution",
                    "country": "EU",
                    "programme_url": "https://example.edu/programme",
                    "source_type": "programme_catalogue",
                    "source_access_date": "2026-07-25",
                    "eqf_level": "7",
                    "qualification_framework": "EQF",
                    "competence_demand_id": "cd:hydro:1",
                    "mapping_basis": "manual review",
                    "mapping_evidence": "published outcome",
                    "mapping_confidence": "high",
                    "validation_status": "validated",
                    "validated_by": "reviewer",
                    "validation_date": "2026-07-25",
                    "validation_evidence_ids": "",
                }
            )
        with demands_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=["competence_demand_id", "sector"]
            )
            writer.writeheader()
            writer.writerow(
                {"competence_demand_id": "cd:hydro:1", "sector": "desalination"}
            )

        with pytest.raises(ValueError, match="validation_evidence_id"):
            mod.build_validated_supply_map(
                registry_path=reg_path,
                derived_demands_path=demands_path,
                output_path=tmp_path / "map.json",
                audit_output_path=tmp_path / "audit.json",
            )


# ── 5. OpenAlex probe requires API key ────────────────────────────────────────


class TestOpenAlexProbeRequiresKey:
    """Thread: 'Fail preflight when the OpenAlex key is absent'."""

    def test_probe_returns_missing_when_key_absent(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import check_research_api_health

        with patch.dict(os.environ, {}, clear=True):
            result = check_research_api_health.probe_openalex()
        assert result.status == "missing"
        assert "OPENALEX_API_KEY" in result.detail


# ── 6. abstract_inverted_index stripped ───────────────────────────────────────


class TestOpenAlexAbstractStripped:
    """Thread: 'Strip OpenAlex abstracts before retaining raw pages'."""

    def test_safe_payload_envelope_omits_inverted_index(self) -> None:
        from src.scientific_sources.openalex import OpenAlexProvider

        payload = {
            "results": [
                {"id": "W1", "title": "Test", "abstract_inverted_index": {"the": [0, 5]}},
                {"id": "W2", "title": "Test2"},
            ],
            "meta": {"count": 2},
        }
        cleaned = OpenAlexProvider._safe_payload_envelope(payload)
        assert "abstract_inverted_index" not in cleaned["results"][0]
        assert cleaned["results"][0]["title"] == "Test"
        assert cleaned["results"][1]["title"] == "Test2"
        assert cleaned["results"][0]["abstract_available"] is True
        assert cleaned["meta"]["count"] == 2


# ── 7. redact out-of-repo paths ──────────────────────────────────────────────


class TestPathRedaction:
    """Thread: 'Redact absolute input paths from credential artifacts'."""

    def test_out_of_repo_path_is_redacted(self) -> None:
        mod = _load_script("build_validated_credential_supply_map")
        result = mod._to_repo_relative_posix(Path("/tmp/external/registry.csv"))
        assert not result.startswith("/tmp")
        assert result == mod._REDACTED_OUT_OF_TREE_PATH

    def test_in_repo_path_is_relative(self) -> None:
        mod = _load_script("build_validated_credential_supply_map")
        result = mod._to_repo_relative_posix(
            REPO_ROOT / "data" / "validated" / "credential_supply_registry.csv"
        )
        assert result == "data/validated/credential_supply_registry.csv"


# ── 8. validate_complete_authoritative_protocol_projection ────────────────────


class TestProtocolProjectionValidation:
    """Thread: 'Compare every acquisition-defining field'."""

    def test_stale_time_window_is_rejected(self) -> None:
        from src.scientific_sources.live_query_protocol import (
            LiveQueryProtocolError,
            load_live_query_protocol,
            validate_complete_authoritative_protocol_projection,
        )

        protocol = load_live_query_protocol(
            REPO_ROOT / "config" / "live_query_protocol.yml"
        )
        correct_constraints = {
            "protocol_version": protocol.protocol_version,
            "queries": protocol.to_query_constraints(),
        }
        # Valid constraints should pass
        validate_complete_authoritative_protocol_projection(protocol, correct_constraints)

        # Mutated time_window should fail
        bad_constraints = json.loads(json.dumps(correct_constraints))
        bad_constraints["queries"][0]["time_window"] = {"from_year": 1900, "to_year": 1901}
        with pytest.raises(LiveQueryProtocolError, match="time_window.*mismatch"):
            validate_complete_authoritative_protocol_projection(protocol, bad_constraints)

    def test_stale_evidence_intent_is_rejected(self) -> None:
        from src.scientific_sources.live_query_protocol import (
            LiveQueryProtocolError,
            load_live_query_protocol,
            validate_complete_authoritative_protocol_projection,
        )

        protocol = load_live_query_protocol(
            REPO_ROOT / "config" / "live_query_protocol.yml"
        )
        bad_constraints = {
            "protocol_version": protocol.protocol_version,
            "queries": json.loads(json.dumps(protocol.to_query_constraints())),
        }
        bad_constraints["queries"][0]["evidence_intent"] = "WRONG_INTENT"
        with pytest.raises(LiveQueryProtocolError, match="evidence_intent.*mismatch"):
            validate_complete_authoritative_protocol_projection(protocol, bad_constraints)

    def test_stale_protocol_version_is_rejected(self) -> None:
        from src.scientific_sources.live_query_protocol import (
            LiveQueryProtocolError,
            load_live_query_protocol,
            validate_complete_authoritative_protocol_projection,
        )

        protocol = load_live_query_protocol(
            REPO_ROOT / "config" / "live_query_protocol.yml"
        )
        bad_constraints = {
            "protocol_version": "0.0.0-stale",
            "queries": protocol.to_query_constraints(),
        }
        with pytest.raises(LiveQueryProtocolError, match="protocol-version mismatch"):
            validate_complete_authoritative_protocol_projection(protocol, bad_constraints)


# ── 8b. acquisition path invokes the validator before any provider search ────


class TestAcquisitionAbortsOnStaleConstraints:
    """Thread: 'Invoke the validator before acquisition' (CodeRabbit follow-up).

    `validate_complete_authoritative_protocol_projection` previously had no
    production call site: `scripts/export_live_research_records.py` consumed
    `query_protocol_constraints.json` without checking it against the
    authoritative protocol, so a stale/modified artifact could reach provider
    searches. This integration test proves a tampered constraints artifact
    causes ``main()`` to abort before any ``SourceRegistry.search*`` call.
    """

    def test_stale_constraints_abort_before_provider_search(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import yaml  # type: ignore[import-untyped]

        from src.scientific_sources.live_query_protocol import load_live_query_protocol

        protocol = load_live_query_protocol(
            REPO_ROOT / "config" / "live_query_protocol.yml"
        )

        run_dir = tmp_path / "outputs" / "research_sources"
        run_dir.mkdir(parents=True)

        query_file = run_dir / "research_queries_from_protocol.yml"
        query_file.write_text(
            yaml.safe_dump(protocol.to_legacy_query_groups(), sort_keys=False),
            encoding="utf-8",
        )

        constraints = protocol.to_query_constraints()
        # Tamper with one acquisition-defining field to simulate a stale or
        # modified constraints artifact reaching the acquisition script.
        constraints[0] = dict(constraints[0])
        constraints[0]["time_window"] = {"from_year": 1900, "to_year": 1901}
        constraints_file = run_dir / "query_protocol_constraints.json"
        constraints_file.write_text(
            json.dumps(
                {
                    "protocol_version": protocol.protocol_version,
                    "query_count": len(constraints),
                    "queries": constraints,
                }
            ),
            encoding="utf-8",
        )

        output_dir = tmp_path / "out"
        search_called = False

        def _fail_if_called(*_args: object, **_kwargs: object) -> None:
            nonlocal search_called
            search_called = True
            raise AssertionError("provider search must not be called")

        with patch(
            "scripts.export_live_research_records.SourceRegistry"
        ) as MockRegistry:
            mock_instance = MagicMock()
            mock_instance.search.side_effect = _fail_if_called
            mock_instance.search_paginated.side_effect = _fail_if_called
            cap = MagicMock()
            cap.name = "crossref"
            mock_instance.list_capabilities.return_value = [cap]
            MockRegistry.return_value = mock_instance

            monkeypatch.setattr(
                sys,
                "argv",
                [
                    "export_live_research_records.py",
                    "--query-file",
                    str(query_file),
                    "--query-constraints-file",
                    str(constraints_file),
                    "--protocol-path",
                    str(REPO_ROOT / "config" / "live_query_protocol.yml"),
                    "--output-dir",
                    str(output_dir),
                    "--offline",
                    "false",
                    "--providers",
                    "crossref",
                ],
            )

            from scripts.export_live_research_records import main

            result = main()

        assert result == 1
        assert not search_called


# ── 9. workflow YAML structure ────────────────────────────────────────────────


class TestWorkflowStructure:
    """Threads: 'Feed validated map into Layer 5', 'Archive before stability'."""

    def test_workflow_has_rebuild_layer5_step(self) -> None:
        import yaml  # type: ignore[import-untyped]

        wf_path = REPO_ROOT / ".github" / "workflows" / "full-live-analysis.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        steps = wf["jobs"]["live-analysis"]["steps"]
        step_names = [s.get("name", "") for s in steps]
        assert "Build and conditionally consume validated H2 supply map" in step_names
        h2_step = next(
            step
            for step in steps
            if step.get("name") == "Build and conditionally consume validated H2 supply map"
        )
        assert "--validated-supply-map" in h2_step["run"]
        assert "validated_credential_supply_map.json" in h2_step["run"]

    def test_archive_precedes_stability_in_workflow(self) -> None:
        import yaml  # type: ignore[import-untyped]

        wf_path = REPO_ROOT / ".github" / "workflows" / "full-live-analysis.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        steps = wf["jobs"]["live-analysis"]["steps"]
        step_names = [s.get("name", "") for s in steps]
        archive_idx = step_names.index("Archive immutable current-run outputs")
        stability_idx = step_names.index("Build cross-run stability outside immutable archives")
        assert archive_idx < stability_idx, (
            "Archive must precede stability report in workflow"
        )
