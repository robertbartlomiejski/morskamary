"""PR297 review regressions; simulated provider transport only."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import urllib.error

import yaml
from urllib.parse import parse_qs, urlsplit
from urllib.response import addinfourl

import pytest

from scripts import export_live_research_records as exporter
from src.scientific_sources import attempt_budget as physical
from src.scientific_sources.crossref import CrossrefProvider
from src.scientific_sources.elsevier_scopus import ElsevierScopusProvider
from src.scientific_sources.models import LiteratureRecord, ProviderResult
from src.scientific_sources.openalex import OpenAlexProvider
from src.scientific_sources.source_registry import ProviderBatchBudgetStop, SourceRegistry
from src.scientific_sources.web_of_science import WebOfScienceProvider


def _configure(tmp_path, monkeypatch, maximum, run_id="partial-run-1"):
    approval = physical.parse_budget({
        "schema_version": "physical_attempt_budget/2", "acquisition_id": "partial-review",
        "budget_id": "partial-quota", "plan_sha256": "a" * 64,
        "workflow_run_id": run_id, "run_attempt": 1,
        "maximum_total_physical_attempts": maximum, "provider_ceilings": {},
    })
    budget_file = tmp_path / "budget.json"
    budget_file.write_text(json.dumps(approval.to_dict()))
    ledger_path = tmp_path / "ledger.sqlite"
    physical.AttemptLedger(ledger_path, approval).initialize()
    monkeypatch.setenv(physical.ENV_BUDGET_FILE, str(budget_file))
    monkeypatch.setenv(physical.ENV_LEDGER_PATH, str(ledger_path))
    monkeypatch.setenv(physical.ENV_LEDGER_BACKEND, "sqlite")
    monkeypatch.setenv(physical.ENV_RUN_ID, run_id)
    physical.reset_governor_cache()


def _provider_transport(monkeypatch, provider_name):
    calls = []

    def dispatch(request, *, timeout):
        url = request.full_url if hasattr(request, "full_url") else request
        query = parse_qs(urlsplit(url).query)
        size = int(next(query[key][0] for key in ("count", "rows", "per_page", "limit") if key in query))
        number = len(calls) + 1
        calls.append(url)
        entries = []
        for index in range(size):
            title = f"Fixture page {number} record {index}"
            doi = f"10.1234/fixture-{number}-{index}"
            if provider_name == "scopus":
                entries.append({"dc:title": title, "prism:doi": doi, "prism:coverDate": "2026-01-01"})
            elif provider_name == "crossref":
                entries.append({"title": [title], "DOI": doi, "published": {"date-parts": [[2026]]}})
            elif provider_name == "openalex":
                entries.append({"title": title, "doi": doi, "publication_year": 2026})
            else:
                entries.append({"title": title, "doi": doi, "publishYear": 2026})
        payloads = {
            "scopus": {"search-results": {"entry": entries}},
            "crossref": {"message": {"items": entries, "next-cursor": f"next-{number}"}},
            "openalex": {"results": entries, "meta": {"next_cursor": f"next-{number}"}},
            "wos": {"hits": entries},
        }
        return addinfourl(io.BytesIO(json.dumps(payloads[provider_name]).encode()), {}, url, 200)

    monkeypatch.setattr(physical, "_dispatch_request", dispatch)
    monkeypatch.setattr("time.sleep", lambda _: None)
    return calls


@pytest.mark.parametrize("name,provider_type,rows,size", [
    ("scopus", ElsevierScopusProvider, 50, 25),
    ("crossref", CrossrefProvider, 2, 2),
    ("openalex", OpenAlexProvider, 2, 2),
    ("wos", WebOfScienceProvider, 100, 50),
])
@pytest.mark.parametrize("maximum", [0, 1, 2])
def test_registry_retains_interrupted_provider_pages(tmp_path, monkeypatch, name, provider_type, rows, size, maximum):
    _configure(tmp_path, monkeypatch, maximum)
    provider = provider_type()
    if name != "crossref":
        provider._api_key = "fixture-only"
    calls = _provider_transport(monkeypatch, name)
    registry = SourceRegistry()
    registry._providers = [provider]
    with pytest.raises(ProviderBatchBudgetStop) as caught:
        registry.search_paginated("port skills", pages=3, rows_per_page=rows)
    assert isinstance(caught.value.cause, physical.AttemptBudgetExhausted)
    assert len(calls) == maximum
    assert len(caught.value.completed) == 1
    retained_name, result = caught.value.completed[0]
    assert retained_name == name
    assert len(result.records) == len(result.provenance) == size * maximum
    assert result.physical_request_count == maximum
    assert "physical_attempt_budget_stop" in result.errors
    if maximum:
        assert result.raw_payload
        expected_dois = {f"10.1234/fixture-{page}-{index}" for page in range(1, maximum + 1) for index in range(size)}
        assert {record.doi for record in result.records} == expected_dois
    audit = physical.build_audit(physical.require_governor(), repo_root=exporter.REPO_ROOT)
    assert audit["counters"]["reserved_total"] == maximum
    assert audit["counters"]["refused_total"] == 1


def _result(value):
    return ProviderResult(
        records=[LiteratureRecord(value, "Fixture", "2026", "10.1234/test", "fixture", "Crossref")],
        raw_payload={"fixture": value}, physical_request_count=1,
    )


def test_partial_exports_isolate_run_payloads_and_reject_reuse(tmp_path, monkeypatch):
    for run_id, value in (("run-A-1", "first"), ("run-B-1", "second")):
        monkeypatch.setenv("CURRENT_RUN_ID", run_id)
        exporter._persist_completed_results_before_budget_stop(
            [("crossref", _result(value))], query="same query", query_id="Q1", output_dir=tmp_path,
        )
    partials = tmp_path / "partial_acquisition_failed"
    for run_id, value in (("run-A-1", "first"), ("run-B-1", "second")):
        folder = partials / run_id
        assert (folder / "PUBLICATION_BLOCKED").is_file()
        index = json.loads((folder / "provider_payload_index.jsonl").read_text())
        payload = json.loads(next((folder / "raw_api_payloads").glob("*.json")).read_text())
        assert payload["payload"] == {"fixture": value}
        digest = hashlib.sha256(json.dumps(payload["payload"], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        assert index["payload_sha256"] == digest
    before = {str(p.relative_to(partials)): p.read_bytes() for p in partials.rglob("*") if p.is_file()}
    monkeypatch.setenv("CURRENT_RUN_ID", "run-A-1")
    with pytest.raises(physical.BudgetConfigurationError, match="already exists"):
        exporter._persist_completed_results_before_budget_stop(
            [("crossref", _result("overwrite"))], query="same query", query_id="Q1", output_dir=tmp_path,
        )
    assert {str(p.relative_to(partials)): p.read_bytes() for p in partials.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("name,provider_type", [
    ("crossref", CrossrefProvider), ("openalex", OpenAlexProvider),
])
def test_budget_stop_during_retry_retains_earlier_page_and_attempt_count(tmp_path, monkeypatch, name, provider_type):
    _configure(tmp_path, monkeypatch, 2)
    provider = provider_type()
    if name == "openalex":
        provider._api_key = "fixture-only"
    calls = _provider_transport(monkeypatch, name)
    successful = physical._dispatch_request
    failures = []

    def dispatch(request, *, timeout):
        if calls:
            failures.append(1)
            raise urllib.error.HTTPError("https://fixture.invalid", 503, "fixture", {}, None)
        return successful(request, timeout=timeout)

    monkeypatch.setattr(physical, "_dispatch_request", dispatch)
    registry = SourceRegistry()
    registry._providers = [provider]
    with pytest.raises(ProviderBatchBudgetStop) as caught:
        registry.search_paginated("port skills", pages=3, rows_per_page=2)
    assert len(calls) == len(failures) == 1
    result = caught.value.completed[0][1]
    assert len(result.records) == len(result.provenance) == 2
    assert result.physical_request_count == 2
    assert result.raw_payload
    assert caught.value.cause.reason == physical.REFUSAL_GLOBAL


def test_exporter_retains_interrupted_scopus_chunk_and_rejects_reuse_before_http(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, 1)
    provider = ElsevierScopusProvider()
    provider._api_key = "fixture-only"
    calls = _provider_transport(monkeypatch, "scopus")
    registry = SourceRegistry()
    registry._providers = [provider]
    monkeypatch.setattr(exporter, "SourceRegistry", lambda: registry)
    query_file = tmp_path / "queries.yml"
    query_file.write_text(yaml.safe_dump({
        "query_groups": {"ports": {"queries": ["port skills"]}},
    }))
    constraints = tmp_path / "constraints.json"
    constraints.write_text(json.dumps({"queries": [{
        "query_id": "Q1", "query_text": "port skills", "sector_slug": "ports",
        "sampling_strategy": {"pages": 1, "rows_per_page": 50},
    }]}))
    output = tmp_path / "output"
    argv = [
        "exporter", "--providers", "scopus", "--offline", "false",
        "--query-file", str(query_file), "--query-constraints-file", str(constraints),
        "--output-dir", str(output), "--max-results-per-query", "50",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    assert exporter.main() == 1
    assert len(calls) == 1
    partial = output / "partial_acquisition_failed" / "partial-run-1"
    assert len((partial / "completed_records.jsonl").read_text().splitlines()) == 25
    assert len((partial / "provenance.jsonl").read_text().splitlines()) == 25
    assert (partial / "PUBLICATION_BLOCKED").is_file()
    assert json.loads((partial / "run_manifest.json").read_text())["publication_allowed"] is False
    assert not (output / "live_records.json").exists()
    before = {str(p.relative_to(partial)): p.read_bytes() for p in partial.rglob("*") if p.is_file()}
    audit_before = physical.build_audit(physical.require_governor(), repo_root=exporter.REPO_ROOT)
    assert exporter.main() == 1
    audit_after = physical.build_audit(physical.require_governor(), repo_root=exporter.REPO_ROOT)
    assert len(calls) == 1
    assert audit_after["counters"] == audit_before["counters"]
    assert {str(p.relative_to(partial)): p.read_bytes() for p in partial.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("run_id", ["../escape", "/absolute", "D:/private", "bad/run", "", ".."])
def test_partial_destination_rejects_unsafe_identity_before_writes(tmp_path, run_id):
    with pytest.raises(physical.BudgetConfigurationError):
        exporter._claim_partial_evidence_dir(tmp_path, run_id)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("across_sectors", [False, True])
@pytest.mark.parametrize("duplicate", ["port skills", "PORT SKILLS", " port skills "])
def test_duplicate_normalized_queries_fail_before_dispatch(tmp_path, monkeypatch, across_sectors, duplicate):
    _configure(tmp_path, monkeypatch, 2)
    calls = _provider_transport(monkeypatch, "crossref")
    groups = {"ports": {"queries": ["port skills"]}}
    if across_sectors:
        groups["other"] = {"queries": [duplicate]}
    else:
        groups["ports"]["queries"].append(duplicate)
    query_file = tmp_path / "queries.yml"
    query_file.write_text(yaml.safe_dump({"query_groups": groups}))
    monkeypatch.setattr(sys, "argv", [
        "exporter", "--providers", "crossref", "--offline", "false",
        "--query-file", str(query_file), "--output-dir", str(tmp_path / "output"),
    ])
    assert exporter.main() == 1
    assert calls == []
    audit = physical.build_audit(physical.require_governor(), repo_root=exporter.REPO_ROOT)
    assert audit["counters"]["reserved_total"] == audit["counters"]["refused_total"] == 0
    assert not (tmp_path / "output").exists()


def test_recovery_io_failure_preserves_fatal_cause_and_marks_incomplete(tmp_path, monkeypatch, capsys):
    _configure(tmp_path, monkeypatch, 1)
    provider = ElsevierScopusProvider()
    provider._api_key = "fixture-only"
    calls = _provider_transport(monkeypatch, "scopus")
    registry = SourceRegistry()
    registry._providers = [provider]
    monkeypatch.setattr(exporter, "SourceRegistry", lambda: registry)
    query_file = tmp_path / "queries.yml"
    query_file.write_text(yaml.safe_dump({"query_groups": {"ports": {"queries": ["port skills"]}}}))
    output = tmp_path / "output"
    monkeypatch.setattr(sys, "argv", [
        "exporter", "--providers", "scopus", "--offline", "false",
        "--query-file", str(query_file), "--output-dir", str(output),
        "--max-results-per-query", "50",
    ])

    def fail_recovery(*args, **kwargs):
        raise OSError("private fixture path must not enter diagnostics")

    monkeypatch.setattr(exporter, "_persist_completed_results_before_budget_stop", fail_recovery)
    assert exporter.main() == 1
    assert len(calls) == 1
    stderr = capsys.readouterr().err
    assert "attempt_budget_exhausted" in stderr
    assert "global_ceiling_exhausted" in stderr
    assert "partial evidence recovery failed: io_error" in stderr
    assert "private fixture path" not in stderr
    partial = output / "partial_acquisition_failed" / "partial-run-1"
    status = json.loads((partial / "RECOVERY_INCOMPLETE.json").read_text())
    assert status["status"] == "incomplete"
    assert status["publication_allowed"] is False
    assert status["reason"] == "io_error"
    assert (partial / "PUBLICATION_BLOCKED").is_file()
    assert not (output / "live_records.json").exists()
