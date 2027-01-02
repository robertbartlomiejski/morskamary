"""Tests for the Layer 2-3 novelty gate evaluator (PR-190 Task C, Gates A-E)."""

from __future__ import annotations

import importlib.util
import hashlib
import json
from pathlib import Path
from typing import Any, Dict

REPO_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "compute_live_novelty_metrics",
    str(REPO_ROOT / "scripts" / "compute_live_novelty_metrics.py"),
)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
evaluate_gates = _MOD.evaluate_gates
main = _MOD.main


def _base_metrics(**overrides: Any) -> Dict[str, Any]:
    base = {
        "current_run_id": "RUN-2",
        "previous_run_id": "RUN-1",
        "new_unique_doi_count": 5,
        "semantic_new_signal_count": 3,
        "jaccard_similarity_with_previous_run": 0.5,
        "provider_record_count_by_provider": {"crossref": 10, "scopus": 4},
        "crossref_dominance_ratio": 0.7,
        "query_families_seen": ["ports", "energy"],
        "query_diversity_score": 0.8,
        "validity_warnings": [],
    }
    base.update(overrides)
    return base


def test_gate_a_pass_when_all_providers_return_records() -> None:
    r = evaluate_gates(
        metrics=_base_metrics(),
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "pass"


def test_gate_a_warn_when_ok_provider_returns_zero() -> None:
    m = _base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 0})
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "warn"
    assert "scopus" in gate_a["detail"]["providers_ok_zero_records"]


def test_gate_a_fails_in_strict_mode() -> None:
    m = _base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 0})
    r = evaluate_gates(
        metrics=m,
        provider_health={"scopus": {"status": "ok"}},
        strict=True,
    )
    assert r["overall_status"] == "fail"


def test_gate_a_reconciles_wos_alias_when_health_uses_long_label() -> None:
    """Gate A must canonicalise provider aliases so a healthy provider
    reported as ``Web of Science (Clarivate)`` in health, but as ``wos`` in
    contribution counts, is not falsely flagged as zero-contribution."""
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 10, "wos": 7},
    )
    r = evaluate_gates(
        metrics=m,
        provider_health={
            "crossref": {"status": "ok"},
            "Web of Science (Clarivate)": {"status": "ok"},
        },
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "pass"
    assert gate_a["detail"]["providers_ok_zero_records"] == []


def test_gate_a_reconciles_wos_alias_when_counts_use_long_label() -> None:
    """The inverse: contribution counts use ``Web of Science`` while health
    reports the short ``wos`` slug.  Both sides must canonicalise to the same
    slug so Gate A passes."""
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 10, "Web of Science": 4},
    )
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "wos": {"status": "ok"}},
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "pass"


def test_gate_a_flags_zero_wos_even_when_health_uses_alias() -> None:
    """Negative control: a healthy WoS provider that contributed zero
    records must still be flagged, regardless of the alias used in either
    the health report or the contribution counts."""
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 10, "wos": 0},
    )
    r = evaluate_gates(
        metrics=m,
        provider_health={
            "crossref": {"status": "ok"},
            "Web of Science (Clarivate)": {"status": "ok"},
        },
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "warn"
    assert "wos" in gate_a["detail"]["providers_ok_zero_records"]
    assert "wos" in gate_a["detail"]["providers_ok_zero_records_optional"]


def test_gate_a_keeps_optional_wos_non_blocking_in_strict_mode() -> None:
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 10, "scopus": 2, "wos": 0}
    )
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "wos": {"status": "ok"}},
        strict=True,
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "warn"
    assert gate_a["detail"]["providers_ok_zero_records_required"] == []
    assert gate_a["detail"]["providers_ok_zero_records_optional"] == ["wos"]
    assert r["overall_status"] == "pass"


def test_gate_a_accumulates_counts_across_alias_labels() -> None:
    """When the same canonical provider is reported under multiple raw
    labels (e.g. ``wos`` and ``Web of Science``), the counts must be summed
    for Gate A comparison so a healthy provider with any contribution
    passes."""
    m = _base_metrics(
        provider_record_count_by_provider={
            "crossref": 10,
            "wos": 3,
            "Web of Science": 2,
        },
    )
    r = evaluate_gates(
        metrics=m,
        provider_health={
            "crossref": {"status": "ok"},
            "Clarivate WoS": {"status": "ok"},
        },
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "pass"


def test_gate_a_reconciles_punctuation_variants_of_wos_aliases() -> None:
    m = _base_metrics(
        provider_record_count_by_provider={"web-of-science (clarivate)": 3},
    )
    r = evaluate_gates(
        metrics=m,
        provider_health={"Web_of_Science_Clarivate": {"status": "ok"}},
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "pass"


def test_gate_b_warn_on_zero_novelty() -> None:
    m = _base_metrics(new_unique_doi_count=0, semantic_new_signal_count=0)
    r = evaluate_gates(metrics=m)
    b = next(g for g in r["gates"] if g["gate_id"] == "B")
    assert b["status"] == "warn"


def test_gate_b_fails_first_zero_novelty_run_in_strict_mode() -> None:
    m = _base_metrics(new_unique_doi_count=0, semantic_new_signal_count=0)
    r = evaluate_gates(metrics=m, strict=True)
    b = next(g for g in r["gates"] if g["gate_id"] == "B")
    assert b["status"] == "fail"
    assert r["overall_status"] == "fail"


def test_gate_b_fail_after_two_consecutive_zero_runs() -> None:
    m = _base_metrics(new_unique_doi_count=0, semantic_new_signal_count=0)
    prev = {"new_unique_doi_count": 0, "semantic_new_signal_count": 0}
    r = evaluate_gates(metrics=m, previous_metrics=prev)
    b = next(g for g in r["gates"] if g["gate_id"] == "B")
    assert b["status"] == "fail"
    assert r["overall_status"] == "fail"


def test_gate_c_jaccard_thresholds() -> None:
    # 0.92 -> warn
    r = evaluate_gates(
        metrics=_base_metrics(jaccard_similarity_with_previous_run=0.92)
    )
    c = next(g for g in r["gates"] if g["gate_id"] == "C")
    assert c["status"] == "warn"
    # 0.99 + zero semantic -> warn (fail only strict)
    r_strict = evaluate_gates(
        metrics=_base_metrics(
            jaccard_similarity_with_previous_run=0.99,
            semantic_new_signal_count=0,
        ),
        strict=True,
    )
    c2 = next(g for g in r_strict["gates"] if g["gate_id"] == "C")
    assert c2["status"] == "fail"


def test_gate_d_static_baseline_leak_fails() -> None:
    r = evaluate_gates(
        metrics=_base_metrics(),
        static_baseline_field_in_live=True,
    )
    d = next(g for g in r["gates"] if g["gate_id"] == "D")
    assert d["status"] == "fail"
    assert r["overall_status"] == "fail"


def test_gate_e_warns_on_single_provider() -> None:
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 20, "scopus": 0},
        crossref_dominance_ratio=1.0,
    )
    r = evaluate_gates(metrics=m)
    e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert e["status"] == "warn"


def test_gate_e_fails_on_single_provider_in_strict_mode() -> None:
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 20, "scopus": 0},
        crossref_dominance_ratio=1.0,
    )
    r = evaluate_gates(metrics=m, strict=True)
    e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert e["status"] == "fail"
    assert "single_provider_contribution" in e["detail"]["concentration_reasons"]
    assert r["overall_status"] == "fail"


def test_gate_e_warns_on_single_query_family_even_with_query_id_diversity() -> None:
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 10, "scopus": 8},
        query_families_seen=["core_sector"],
        query_diversity_score=0.9,
    )
    r = evaluate_gates(metrics=m)
    e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert e["status"] == "warn"
    assert e["detail"]["active_families"] == ["core_sector"]


def test_gate_e_deduplicates_query_family_aliases() -> None:
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 10, "scopus": 5},
        query_families_seen=["core_sector", " core_sector ", "core_sector"],
    )
    r = evaluate_gates(metrics=m)
    e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert e["detail"]["active_families"] == ["core_sector"]


def test_gate_e_reports_missing_query_family_distribution() -> None:
    m = _base_metrics()
    m.pop("query_families_seen")
    r = evaluate_gates(metrics=m)
    e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert e["detail"]["query_family_distribution_available"] is False
    assert "query_family_distribution_unavailable" in e["detail"]["warnings"]


def test_gate_e_treats_empty_query_family_list_as_unavailable() -> None:
    r = evaluate_gates(metrics=_base_metrics(query_families_seen=[]))
    e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert e["detail"]["query_family_distribution_available"] is False
    assert e["detail"]["active_families"] == []
    assert "query_family_distribution_unavailable" in e["detail"]["warnings"]


def test_gate_e_canonicalizes_provider_aliases() -> None:
    m = _base_metrics(
        provider_record_count_by_provider={"Crossref": 10, "crossref": 4, "Scopus": 3},
    )
    r = evaluate_gates(metrics=m)
    e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert e["detail"]["active_providers"] == ["crossref", "scopus"]


def test_gate_a_uses_query_execution_contribution_outcomes() -> None:
    m = _base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 2})
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
        strict=True,
        query_execution_summary={
            "crossref": {"attempted_queries": 5, "contributed_records": 10, "queries_with_errors": 0},
            "scopus": {"attempted_queries": 5, "contributed_records": 0, "queries_with_errors": 5},
        },
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "fail"
    assert gate_a["detail"]["contribution_outcomes"]["scopus"]["contributed_records"] == 0


def test_gate_a_strict_fails_closed_when_execution_log_missing() -> None:
    """In strict mode, a missing execution log must fail Gate A rather than silently
    falling back to cumulative provider counts as contribution evidence."""
    m = _base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 5})
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
        strict=True,
        execution_log_available=False,
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "fail"
    assert r["overall_status"] == "fail"
    assert gate_a["detail"]["execution_log_available"] is False


def test_gate_a_non_strict_does_not_fail_closed_when_execution_log_missing() -> None:
    """Outside strict mode a missing execution log is not a Gate A failure."""
    m = _base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 5})
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
        strict=False,
        execution_log_available=False,
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "pass"


def test_gate_a_strict_passes_when_execution_log_available() -> None:
    """execution_log_available=True with no zero-contribution providers passes Gate A."""
    m = _base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 5})
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
        strict=True,
        execution_log_available=True,
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "pass"


def test_cli_strict_fails_gate_a_when_execution_log_absent(tmp_path: Path) -> None:
    """CLI in strict mode must fatally abort when the query execution log is absent."""
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps(_base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 5})),
        encoding="utf-8",
    )
    run_root = tmp_path / "outputs"
    run_root.mkdir(parents=True, exist_ok=True)
    # Do NOT create the execution log file.
    report_path = tmp_path / "report.json"

    import pytest
    with pytest.raises(FileNotFoundError, match="Strict full-live path failed"):
        main(
            [
                "--metrics",
                str(metrics_path),
                "--provider-health",
                str(tmp_path / "missing-provider-health.json"),
                "--current-run",
                str(run_root),
                "--output",
                str(report_path),
                "--strict",
            ]
        )


def test_cli_strict_fails_gate_a_when_execution_log_has_no_usable_outcomes(tmp_path: Path) -> None:
    """CLI in strict mode must fatally abort when the execution log yields no provider outcomes."""
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps(_base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 5})),
        encoding="utf-8",
    )
    run_root = tmp_path / "outputs"
    log_dir = run_root / "research_sources"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "query_execution_log.csv").write_text(
        "provider,execution_status,contributed_record_count\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"

    import pytest
    with pytest.raises(ValueError, match="empty, malformed, or contains no usable provider outcomes"):
        main(
            [
                "--metrics",
                str(metrics_path),
                "--provider-health",
                str(tmp_path / "missing-provider-health.json"),
                "--current-run",
                str(run_root),
                "--output",
                str(report_path),
                "--strict",
            ]
        )


def test_cli_gate_d_failure_exits_nonzero_without_strict(tmp_path: Path) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(json.dumps(_base_metrics()), encoding="utf-8")
    run_root = tmp_path / "outputs"
    live_records_path = run_root / "research_sources" / "live_records.json"
    live_records_path.parent.mkdir(parents=True, exist_ok=True)
    live_records_path.write_text(
        json.dumps([{"record_origin": "static_baseline"}]),
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"

    exit_code = main(
        [
            "--metrics",
            str(metrics_path),
            "--provider-health",
            str(tmp_path / "missing-provider-health.json"),
            "--current-run",
            str(run_root),
            "--output",
            str(report_path),
        ]
    )

    assert exit_code == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    gate_d = next(g for g in report["gates"] if g["gate_id"] == "D")
    assert gate_d["status"] == "fail"


def test_cli_refreshes_canonical_checksum_for_novelty_report(tmp_path: Path) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(json.dumps(_base_metrics()), encoding="utf-8")
    database_dir = tmp_path / "db"
    database_dir.mkdir()
    checksum_path = database_dir / "_checksums.sha256"
    checksum_path.write_text(
        "\n".join(
            [
                "a" * 64 + "  evidence_records.csv",
                "b" * 64 + "  novelty_gate_report.json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    report_path = database_dir / "novelty_gate_report.json"

    exit_code = main(
        [
            "--metrics",
            str(metrics_path),
            "--provider-health",
            str(tmp_path / "missing-provider-health.json"),
            "--current-run",
            str(tmp_path / "outputs"),
            "--output",
            str(report_path),
        ]
    )

    assert exit_code == 0
    entries = {}
    for line in checksum_path.read_text(encoding="utf-8").splitlines():
        digest, relpath = line.split("  ", 1)
        entries[relpath] = digest
    assert entries["evidence_records.csv"] == "a" * 64
    assert entries["novelty_gate_report.json"] == hashlib.sha256(
        report_path.read_bytes()
    ).hexdigest()


def test_cli_strict_gate_b_fails_first_zero_novelty_run(tmp_path: Path) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps(_base_metrics(new_unique_doi_count=0, semantic_new_signal_count=0)),
        encoding="utf-8",
    )
    run_root = tmp_path / "outputs"
    log_path = run_root / "research_sources" / "query_execution_log.csv"
    log_path.parent.mkdir(parents=True)
    log_path.write_text(
        "provider,execution_status,contributed_record_count,query_family\n"
        "crossref,ok,10,ports\n"
        "scopus,ok,10,energy\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"
    args = [
        "--metrics", str(metrics_path),
        "--provider-health", str(tmp_path / "missing-provider-health.json"),
        "--current-run", str(run_root),
        "--output", str(report_path),
    ]

    assert main(args) == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    gate_b = next(g for g in report["gates"] if g["gate_id"] == "B")
    assert gate_b["status"] == "warn"
    assert gate_b["detail"]["previous_zero_novelty"] is False
    assert report["overall_status"] == "pass"

    assert main([*args, "--strict"]) == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert next(g for g in report["gates"] if g["gate_id"] == "B")["status"] == "fail"
    assert report["overall_status"] == "fail"
    assert all(g["status"] != "fail" for g in report["gates"] if g["gate_id"] != "B")


def test_cli_gate_b_consecutive_zero_failure_exits_nonzero_without_strict(
    tmp_path: Path,
) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps(_base_metrics(new_unique_doi_count=0, semantic_new_signal_count=0)),
        encoding="utf-8",
    )
    previous_metrics_path = tmp_path / "previous_metrics.json"
    previous_metrics_path.write_text(
        json.dumps({"new_unique_doi_count": 0, "semantic_new_signal_count": 0}),
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"

    exit_code = main(
        [
            "--metrics",
            str(metrics_path),
            "--provider-health",
            str(tmp_path / "missing-provider-health.json"),
            "--previous-metrics",
            str(previous_metrics_path),
            "--current-run",
            str(tmp_path / "outputs"),
            "--output",
            str(report_path),
        ]
    )

    assert exit_code == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    gate_b = next(g for g in report["gates"] if g["gate_id"] == "B")
    assert gate_b["status"] == "fail"


# ---------------------------------------------------------------------------
# PR-A regression tests: controlled acquisition mode
# ---------------------------------------------------------------------------


def test_gate_a_strict_does_not_borrow_counts_for_partial_execution_log() -> None:
    """A provider missing from the strict run log must not borrow cumulative counts."""
    m = _base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 9})
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
        strict=True,
        execution_log_available=True,
        query_execution_summary={
            "crossref": {"attempted_queries": 5, "contributed_records": 10, "queries_with_errors": 0},
        },
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    scopus = gate_a["detail"]["contribution_outcomes"]["scopus"]
    assert gate_a["status"] == "fail"
    assert scopus["contributed_records"] == 0
    assert scopus["present_in_execution_log"] is False


def test_gate_a_controlled_minimum_contribution_downgrades_required_zero_to_warning() -> None:
    """With allow_minimum_provider_contribution, Gate A downgrades to warn if min providers met."""
    m = _base_metrics(provider_record_count_by_provider={"crossref": 10, "scopus": 9})
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
        strict=True,
        execution_log_available=True,
        allow_minimum_provider_contribution=True,
        minimum_required_contributing_providers=1,
        query_execution_summary={
            "crossref": {"attempted_queries": 5, "contributed_records": 10, "queries_with_errors": 0},
            "scopus": {"attempted_queries": 5, "contributed_records": 0, "queries_with_errors": 5},
        },
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    assert gate_a["status"] == "warn"
    assert gate_a["detail"]["minimum_provider_contribution_met"] is True


def test_gate_e_coherent_with_gate_a_controlled_mode() -> None:
    """Gate E must WARN (not FAIL) when allow_minimum_provider_contribution is active.

    This is the critical A/E coherence fix: concentration is a scientific diagnostic
    for provider concentration diagnostics, not a technical blocker for controlled
    acquisition.
    """
    m = _base_metrics(
        provider_record_count_by_provider={"crossref": 100, "scopus": 0},
        crossref_dominance_ratio=1.0,
    )
    r = evaluate_gates(
        metrics=m,
        provider_health={"crossref": {"status": "ok"}, "scopus": {"status": "ok"}},
        strict=True,
        execution_log_available=True,
        allow_minimum_provider_contribution=True,
        query_execution_summary={
            "crossref": {"attempted_queries": 10, "contributed_records": 100, "queries_with_errors": 0},
            "scopus": {"attempted_queries": 10, "contributed_records": 0, "queries_with_errors": 10},
        },
    )
    gate_a = next(g for g in r["gates"] if g["gate_id"] == "A")
    gate_e = next(g for g in r["gates"] if g["gate_id"] == "E")
    # Gate A should warn (controlled mode)
    assert gate_a["status"] == "warn"
    # Gate E should WARN, not FAIL — coherent with controlled mode
    assert gate_e["status"] == "warn"
    # Concentration IS reported as a scientific finding
    assert len(gate_e["detail"]["concentration_reasons"]) > 0
    # The overall run should NOT be blocked
    assert r["overall_status"] == "pass"


def test_gate_e_strict_uses_only_current_run_execution_log_counts() -> None:
    """Strict Gate E must ignore cumulative provider counts absent from the current run log."""
    r = evaluate_gates(
        metrics=_base_metrics(
            provider_record_count_by_provider={"crossref": 20, "scopus": 8},
            crossref_dominance_ratio=1.0,
        ),
        strict=True,
        execution_log_available=True,
        query_execution_summary={
            "crossref": {"attempted_queries": 4, "contributed_records": 20, "queries_with_errors": 0},
            "_query_family_counts": {"core_sector": 20},
        },
    )
    gate_e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert gate_e["status"] == "fail"
    assert gate_e["detail"]["active_providers"] == ["crossref"]
    assert gate_e["detail"]["provider_contributed_record_count_by_provider"] == {
        "crossref": 20,
    }
    assert gate_e["detail"]["provider_contribution_share_by_provider"] == {
        "crossref": 1.0,
    }
    assert "single_provider_contribution" in gate_e["detail"]["concentration_reasons"]


def test_gate_e_uses_execution_log_contribution_distributions() -> None:
    """Gate E computes quantitative shares from actual contributed_record_count."""
    r = evaluate_gates(
        metrics=_base_metrics(
            provider_record_count_by_provider={"crossref": 1, "scopus": 1},
            query_families_seen=[],
            crossref_dominance_ratio=0.0,
        ),
        query_execution_summary={
            "crossref": {"attempted_queries": 3, "contributed_records": 17, "queries_with_errors": 0},
            "scopus": {"attempted_queries": 3, "contributed_records": 3, "queries_with_errors": 0},
            "_query_family_counts": {
                "core_sector": 18,
                "hypothesis_verification": 2,
            },
        },
    )
    gate_e = next(g for g in r["gates"] if g["gate_id"] == "E")
    assert gate_e["status"] == "warn"
    assert gate_e["detail"]["provider_contribution_share_by_provider"] == {
        "crossref": 0.85,
        "scopus": 0.15,
    }
    assert gate_e["detail"]["query_family_contribution_share_by_family"] == {
        "core_sector": 0.9,
        "hypothesis_verification": 0.1,
    }
    assert "query_family_concentration_ratio>0.85" in gate_e["detail"]["concentration_reasons"]
