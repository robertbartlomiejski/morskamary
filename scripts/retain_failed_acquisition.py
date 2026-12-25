#!/usr/bin/env python3
"""Retain current-run blocked evidence encrypted to a custodian's public key.

Only ciphertext and its operational manifest leave the runner. The private key
is never required by this script or by GitHub Actions. This is retention, not a
publication or a way to turn a failed acquisition into a successful run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Sequence

CERT_ENV = "BLOCKED_EVIDENCE_ARCHIVE_CERT"
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class RetentionError(ValueError):
    """A bounded failure message safe for workflow logs."""


def _openssl(args: Sequence[str], *, data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["openssl", *args], input=data, capture_output=True, timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise RetentionError("restricted evidence encryption is unavailable") from None
    if result.returncode:
        raise RetentionError("restricted evidence encryption failed") from None
    return result.stdout


def _certificate(directory: Path) -> tuple[Path, str]:
    value = os.environ.get(CERT_ENV, "").strip()
    if (
        not value.startswith("-----BEGIN CERTIFICATE-----")
        or not value.endswith("-----END CERTIFICATE-----")
        or value.count("-----BEGIN CERTIFICATE-----") != 1
        or "PRIVATE KEY" in value
    ):
        raise RetentionError("restricted evidence public certificate is not configured")
    cert = directory / "recipient.pem"
    cert.write_text(value + "\n", encoding="ascii")
    der = _openssl(["x509", "-in", str(cert), "-outform", "DER"])
    _openssl(["x509", "-in", str(cert), "-checkend", "0", "-noout"])
    # Prove this certificate supports the exact encryption used after a stop.
    _openssl([
        "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
        str(cert),
    ], data=b"morskamary blocked-evidence retention preflight\n")
    return cert, hashlib.sha256(der).hexdigest()


def preflight() -> None:
    """Fail before any provider dispatch when restricted retention is unavailable."""
    with tempfile.TemporaryDirectory(prefix="mor26-retention-check-") as temp:
        _certificate(Path(temp))


def _digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def _reject_linked_ancestors(path: Path) -> None:
    absolute = path.absolute()
    if any(part.is_symlink() for part in (absolute, *absolute.parents)):
        raise RetentionError("evidence location contains an unsafe link")


def _read_declaration(path: Path) -> dict[str, object]:
    try:
        if not path.is_file() or path.is_symlink():
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _inputs(sources: Path, run_id: str) -> list[tuple[Path, str]]:
    _reject_linked_ancestors(sources)
    if _RUN_ID.fullmatch(run_id) is None or run_id in {".", ".."}:
        raise RetentionError("invalid current-run identity")
    partial_root = sources / "partial_acquisition_failed"
    partial = partial_root / run_id
    if partial_root.is_symlink() or partial.is_symlink() or not partial.is_dir():
        raise RetentionError("current-run blocked evidence is missing")
    marker = partial / "PUBLICATION_BLOCKED"
    if not marker.is_file() or marker.is_symlink():
        raise RetentionError("current-run publication block is missing")
    declaration = _read_declaration(partial / "run_manifest.json")
    incomplete_path = partial / "RECOVERY_INCOMPLETE.json"
    incomplete = _read_declaration(incomplete_path)
    recovery_valid = (
        incomplete.get("schema_version") == "partial_acquisition_recovery/1"
        and incomplete.get("run_id") == run_id
        and incomplete.get("publication_allowed") is False
        and incomplete.get("status") == "incomplete"
    )
    if incomplete_path.exists() and not recovery_valid:
        raise RetentionError("incomplete recovery run identity is invalid")
    manifest_valid = (
        declaration.get("schema_version") == "partial_acquisition/1"
        and declaration.get("run_id") == run_id
        and declaration.get("publication_allowed") is False
        and declaration.get("status") == "physical_attempt_budget_stop"
    )
    if not manifest_valid and not recovery_valid:
        raise RetentionError("blocked evidence run identity is invalid")
    entries: list[tuple[Path, str]] = []
    for path in sorted(partial.rglob("*")):
        if path.is_symlink():
            raise RetentionError("blocked evidence contains an unsafe link")
        if path.is_file():
            entries.append((path, path.relative_to(sources).as_posix()))
        elif not path.is_dir():
            raise RetentionError("blocked evidence contains an unsupported file")
    trace = sources / f"retrieval-{run_id}.sqlite3"
    if trace.is_symlink():
        raise RetentionError("retrieval trace contains an unsafe link")
    if trace.is_file():
        entries.append((trace, trace.name))
        # Preserve any SQLite sidecars as well; do not silently omit committed
        # WAL data if a future trace implementation changes journaling mode.
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = trace.with_name(trace.name + suffix)
            if sidecar.is_symlink():
                raise RetentionError("retrieval trace contains an unsafe link")
            if sidecar.is_file():
                entries.append((sidecar, sidecar.name))
    return entries


def package(sources: Path, run_id: str, output: Path) -> dict[str, object]:
    """Create an immutable ciphertext bundle containing only this failed run."""
    entries = _inputs(sources, run_id)
    _reject_linked_ancestors(output)
    if output.exists() or output.is_symlink():
        raise RetentionError("restricted retention destination already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    # An exclusively created output prevents reruns from overwriting an earlier
    # ciphertext. Temporary plaintext stays outside every workflow upload glob.
    output.mkdir()
    try:
        with tempfile.TemporaryDirectory(prefix="mor26-retention-") as temp:
            temporary = Path(temp)
            cert, fingerprint = _certificate(temporary)
            archive = temporary / "blocked-evidence.tar.gz"
            with tarfile.open(archive, "w:gz") as bundle:
                for path, name in entries:
                    bundle.add(path, arcname=name, recursive=False)
            ciphertext = output / "blocked-evidence.tar.gz.cms"
            _openssl([
                "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
                "-in", str(archive), "-out", str(ciphertext), str(cert),
            ])
            manifest: dict[str, object] = {
                "schema_version": "blocked_acquisition_retention/1",
                "current_run_id": run_id,
                "publication_status": "PUBLICATION_BLOCKED",
                "encryption": "CMS AuthEnvelopedData AES-256-GCM",
                "recipient_certificate_sha256": fingerprint,
                "ciphertext_file": ciphertext.name,
                "ciphertext_sha256": _digest(ciphertext),
                "retained_file_count": len(entries),
                "retrieval_trace_retained": any(
                    name == f"retrieval-{run_id}.sqlite3" for _, name in entries
                ),
                "recovery_incomplete": any(
                    name.endswith("/RECOVERY_INCOMPLETE.json") for _, name in entries
                ),
                "evidence_boundary": "Incomplete acquisition; no scientific inference or publication approval.",
            }
            (output / "retention_manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
    except BaseException:
        # Never leave a partial ciphertext where a success-only upload could
        # mistake it for complete evidence. Original acquisition files survive.
        for name in ("blocked-evidence.tar.gz.cms", "retention_manifest.json"):
            (output / name).unlink(missing_ok=True)
        output.rmdir()
        raise
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight")
    pack = sub.add_parser("package")
    pack.add_argument("--sources-dir", required=True, type=Path)
    pack.add_argument("--run-id", required=True)
    pack.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            preflight()
        else:
            package(args.sources_dir, args.run_id, args.output_dir)
    except (RetentionError, OSError, UnicodeError, tarfile.TarError):
        print("[ERROR] Restricted blocked-evidence retention failed; publication remains blocked.")
        return 1
    print("[OK] Restricted blocked-evidence retention validated; publication status unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
