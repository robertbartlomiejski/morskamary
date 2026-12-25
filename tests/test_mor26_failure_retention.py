"""Failure evidence survives the runner without publishing restricted payloads."""
from __future__ import annotations

import io
import json
import shutil
import sqlite3
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

from scripts import retain_failed_acquisition as retention


@pytest.fixture(scope="module")
def recipient(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("OpenSSL is required for the real encryption roundtrip")
    base = tmp_path_factory.mktemp("retention-recipient")
    cert, key = base / "certificate.pem", base / "private.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=MOR26-offline-fixture", "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    return cert, key


@pytest.fixture
def failed_run(tmp_path, monkeypatch, recipient):
    cert, key = recipient
    monkeypatch.setenv(retention.CERT_ENV, cert.read_text())
    sources = tmp_path / "sources"
    partial = sources / "partial_acquisition_failed" / "run-A-1"
    partial.mkdir(parents=True)
    (partial / "PUBLICATION_BLOCKED").write_text("physical attempt budget stop\n")
    (partial / "run_manifest.json").write_text(json.dumps({
        "schema_version": "partial_acquisition/1", "run_id": "run-A-1",
        "status": "physical_attempt_budget_stop", "publication_allowed": False,
    }))
    (partial / "completed_records.jsonl").write_text('{"title":"retained title"}\n')
    (partial / "provenance.jsonl").write_text('{"query_id":"Q1"}\n')
    (partial / "provider_payload_index.jsonl").write_text('{"provider":"scopus"}\n')
    raw = partial / "raw_api_payloads"
    raw.mkdir()
    (raw / "scopus_payload.json").write_text('{"restricted":"private payload marker"}\n')
    trace = sources / "retrieval-run-A-1.sqlite3"
    with sqlite3.connect(trace) as db:
        db.execute("CREATE TABLE retained(title TEXT)")
        db.execute("INSERT INTO retained VALUES ('page one')")
    older = sources / "partial_acquisition_failed" / "run-before"
    older.mkdir()
    (older / "must-not-be-included").write_text("older run")
    return sources, partial, tmp_path / "encrypted" / "run-A-1", cert, key


def test_real_encryption_roundtrip_retains_all_current_run_bytes(failed_run):
    sources, partial, output, cert, key = failed_run
    retention.preflight()
    before = {p.relative_to(sources).as_posix(): p.read_bytes()
              for p in partial.rglob("*") if p.is_file()}
    trace = sources / "retrieval-run-A-1.sqlite3"
    before[trace.name] = trace.read_bytes()
    manifest = retention.package(sources, "run-A-1", output)
    assert manifest["publication_status"] == "PUBLICATION_BLOCKED"
    assert manifest["retrieval_trace_retained"] is True
    ciphertext = output / str(manifest["ciphertext_file"])
    decrypted = subprocess.run([
        "openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
        "-in", str(ciphertext), "-recip", str(cert), "-inkey", str(key),
    ], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(decrypted), mode="r:gz") as archive:
        restored = {member.name: archive.extractfile(member).read()
                    for member in archive.getmembers()}
    assert restored == before
    assert manifest["retained_file_count"] == len(before)
    assert {p.name for p in output.iterdir()} == {
        "blocked-evidence.tar.gz.cms", "retention_manifest.json",
    }
    for path in output.iterdir():
        assert b"private payload marker" not in path.read_bytes()
        assert b"BEGIN PRIVATE KEY" not in path.read_bytes()


def test_rerun_cannot_replace_encrypted_history(failed_run):
    sources, _, output, _, _ = failed_run
    retention.package(sources, "run-A-1", output)
    before = {p.name: p.read_bytes() for p in output.iterdir()}
    with pytest.raises(retention.RetentionError, match="already exists"):
        retention.package(sources, "run-A-1", output)
    assert {p.name: p.read_bytes() for p in output.iterdir()} == before


@pytest.mark.parametrize("value", ["", "not a certificate", "-----BEGIN PRIVATE KEY-----secret"])
def test_unconfigured_encryption_fails_preflight_without_logging_key(monkeypatch, capsys, value):
    monkeypatch.setenv(retention.CERT_ENV, value)
    assert retention.main(["preflight"]) == 1
    assert "secret" not in capsys.readouterr().out


def test_failed_encryption_keeps_source_and_no_uploadable_ciphertext(failed_run, monkeypatch):
    sources, partial, output, _, _ = failed_run
    expected = (partial / "completed_records.jsonl").read_bytes()
    monkeypatch.delenv(retention.CERT_ENV)
    with pytest.raises(retention.RetentionError):
        retention.package(sources, "run-A-1", output)
    assert not output.exists()
    assert (partial / "completed_records.jsonl").read_bytes() == expected


def test_incomplete_recovery_preserves_available_files_and_trace(failed_run):
    sources, partial, output, _, _ = failed_run
    (partial / "run_manifest.json").unlink()
    (partial / "RECOVERY_INCOMPLETE.json").write_text(json.dumps({
        "schema_version": "partial_acquisition_recovery/1", "run_id": "run-A-1",
        "status": "incomplete", "publication_allowed": False,
        "reason": "recovery_write_failed", "original_budget_stop_code": "global_ceiling_exhausted",
    }))
    manifest = retention.package(sources, "run-A-1", output)
    assert manifest["recovery_incomplete"] is True
    assert manifest["retrieval_trace_retained"] is True
    assert manifest["publication_status"] == "PUBLICATION_BLOCKED"


@pytest.mark.parametrize("run_id", ["../run-before", "..", "/tmp/private", "D:private", "run-A-1/../run-before"])
def test_run_identity_cannot_select_another_directory(failed_run, run_id):
    sources, _, output, _, _ = failed_run
    with pytest.raises(retention.RetentionError, match="identity"):
        retention.package(sources, run_id, output)
    assert not output.exists()


def test_unmarked_or_wrong_run_evidence_is_never_uploaded(failed_run):
    sources, partial, output, _, _ = failed_run
    declaration = partial / "run_manifest.json"
    declaration.write_text('{"run_id":"previous","publication_allowed":false}')
    with pytest.raises(retention.RetentionError, match="identity"):
        retention.package(sources, "run-A-1", output)
    (partial / "PUBLICATION_BLOCKED").unlink()
    with pytest.raises(retention.RetentionError, match="block"):
        retention.package(sources, "run-A-1", output)


def test_symlink_cannot_add_external_files_to_failure_evidence(failed_run, tmp_path):
    sources, partial, output, _, _ = failed_run
    external = tmp_path / "external.txt"
    external.write_text("never collect this")
    (partial / "unsafe").symlink_to(external)
    with pytest.raises(retention.RetentionError, match="unsafe link"):
        retention.package(sources, "run-A-1", output)
    assert not output.exists()


@pytest.mark.parametrize("position", ["sources", "source_parent", "output_parent"])
def test_linked_source_or_output_ancestors_are_rejected(failed_run, tmp_path, position):
    sources, _, output, _, _ = failed_run
    alias = tmp_path / "alias"
    if position == "sources":
        alias.symlink_to(sources, target_is_directory=True)
        sources = alias
    elif position == "source_parent":
        alias.symlink_to(sources.parent, target_is_directory=True)
        sources = alias / sources.name
    else:
        alias.symlink_to(tmp_path, target_is_directory=True)
        output = alias / "retained-output"
    with pytest.raises(retention.RetentionError, match="unsafe link"):
        retention.package(sources, "run-A-1", output)


def _steps(workflow, job):
    return yaml.safe_load(Path(workflow).read_text())["jobs"][job]["steps"]


def test_failed_export_retention_does_not_depend_on_successful_budget_audit():
    steps = _steps(".github/workflows/full-live-analysis.yml", "live-analysis")
    encrypt = next(s for s in steps if s.get("id") == "retain_blocked_evidence")
    assert "steps.export_live_records.outcome == 'failure'" in encrypt["if"]
    assert "!cancelled()" in encrypt["if"]
    assert "write_attempt_audit" not in encrypt["if"]
    assert '"$CURRENT_RUN_ID"' in encrypt["run"]
    upload = next(s for s in steps if s.get("name") == "Retain encrypted publication-blocked evidence")
    assert "steps.retain_blocked_evidence.outcome == 'success'" in upload["if"]
    assert "!cancelled()" in upload["if"]
    assert "success()" not in upload["if"]
    paths = upload["with"]["path"].splitlines()
    assert len(paths) == 2
    assert all("${{ github.run_id }}-${{ github.run_attempt }}" in p for p in paths)
    assert paths[0].endswith(".cms") and paths[1].endswith("retention_manifest.json")
    assert all("raw_api_payloads" not in p for p in paths)


def test_missing_restricted_retention_configuration_blocks_before_provider_calls():
    steps = _steps(".github/workflows/full-live-analysis.yml", "live-analysis")
    names = [s.get("name") for s in steps]
    gate = names.index("Validate restricted failure-evidence retention before provider calls")
    assert gate < names.index("Provider health preflight") < names.index("Export live research records")
    assert steps[gate]["run"].endswith("retain_failed_acquisition.py preflight")
    assert "continue-on-error" not in steps[gate]
    assert "BLOCKED_EVIDENCE_ARCHIVE_CERT" in steps[gate]["env"]
    assert "Enforce MOR-25 G2 shared-ledger freeze" in names


def test_route_audit_failure_still_uploads_the_written_report():
    steps = _steps(".github/workflows/mor26-route-audit.yml", "route-audit")
    upload = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact"))
    assert upload["if"] == "${{ !cancelled() }}"
    assert upload["with"]["path"] == "mor26-route-audit.json"
    validation = next(s for s in steps if "run" in s)
    assert 'if errors:' in validation["run"]
    assert 'raise SystemExit' in validation["run"]


def test_debug_upload_cannot_accidentally_publish_partial_raw_evidence():
    steps = _steps(".github/workflows/full-live-analysis.yml", "live-analysis")
    debug = next(s for s in steps if s.get("name") == "Upload short-retention debug files")
    assert "!outputs/research_sources/partial_acquisition_failed/**" in debug["with"]["path"]
