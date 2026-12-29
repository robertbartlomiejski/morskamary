"""Create and verify a SHA-bound handoff between protected live jobs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, Sequence

SCHEMA_VERSION = "live_preflight_manifest/2"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def _request_sha256(args: argparse.Namespace) -> str:
    request = {
        "execution_mode": args.execution_mode,
        "acquisition_id": args.acquisition_id,
        "budget_id": args.budget_id,
        "providers": args.providers,
        "logical_pages": args.logical_pages,
        "rows_per_page": args.rows_per_page,
        "require_valid_credentials": args.require_valid_credentials,
    }
    return hashlib.sha256(_canonical_json(request)).hexdigest()


def _validate_identity(args: argparse.Namespace) -> None:
    if not _COMMIT_SHA.fullmatch(args.commit_sha):
        raise ValueError("invalid commit identity")
    if (
        not args.run_id.isdigit()
        or int(args.run_id) < 1
        or not args.run_attempt.isdigit()
        or int(args.run_attempt) < 1
        or not _SAFE_ID.fullmatch(args.acquisition_id)
        or not _SAFE_ID.fullmatch(args.budget_id)
        or args.require_valid_credentials not in ("true", "false")
        or args.execution_mode
        not in ("exploratory_live", "controlled_replication", "publication_candidate")
    ):
        raise ValueError("invalid request identity")


def _relative_bundle_path(root: Path, relative_path: Path, *, for_output: bool = False) -> Path:
    """Resolve a bundle path without allowing traversal or symlink components."""
    raw = os.fspath(relative_path)
    posix = PurePosixPath(raw)
    windows = PureWindowsPath(raw)
    if (
        not raw
        or "\\" in raw
        or posix.is_absolute()
        or windows.is_absolute()
        or ".." in posix.parts
        or ".." in windows.parts
        or not posix.parts
        or any(part in ("", ".") for part in posix.parts)
    ):
        raise ValueError("bundle paths must be clean relative paths")

    if root.is_symlink():
        raise ValueError("bundle root cannot be a symlink")
    root_resolved = root.resolve(strict=True)
    current = root_resolved
    for index, part in enumerate(posix.parts):
        current = current / part
        if current.is_symlink():
            raise ValueError("bundle path cannot contain symlinks")
        is_last = index == len(posix.parts) - 1
        if not is_last and current.exists() and not current.is_dir():
            raise ValueError("bundle path parent is not a directory")
    if for_output:
        current.parent.mkdir(parents=True, exist_ok=True)
        if current.exists() and not current.is_file():
            raise ValueError("bundle output must be a regular file")
        resolved_parent = current.parent.resolve(strict=True)
        if not resolved_parent.is_relative_to(root_resolved):
            raise ValueError("bundle output escapes its root")
        return resolved_parent / current.name

    resolved = current.resolve(strict=True)
    if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
        raise ValueError("bundle input must be a regular file within its root")
    return resolved


def create_manifest(
    plan_path: Path, manifest_path: Path, args: argparse.Namespace, bundle_root: Path
) -> str:
    """Write deterministic metadata binding the reviewed request to its plan."""
    _validate_identity(args)
    plan_file = _relative_bundle_path(bundle_root, plan_path)
    manifest_file = _relative_bundle_path(bundle_root, manifest_path, for_output=True)
    if manifest_file.exists() and manifest_file.samefile(plan_file):
        raise ValueError("manifest must not overwrite plan")
    plan_bytes = plan_file.read_bytes()
    plan = json.loads(plan_bytes.decode("utf-8"))
    if not isinstance(plan, dict):
        raise ValueError("plan must be an object")
    manifest: Dict[str, str] = {
        "schema_version": SCHEMA_VERSION,
        "commit_sha": args.commit_sha,
        "workflow_run_id": args.run_id,
        "workflow_run_attempt": args.run_attempt,
        "execution_mode": args.execution_mode,
        "plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
        "request_sha256": _request_sha256(args),
    }
    encoded = _canonical_json(manifest) + b"\n"
    manifest_file.write_bytes(encoded)
    return hashlib.sha256(encoded).hexdigest()


def verify_manifest(
    plan_path: Path,
    manifest_path: Path,
    args: argparse.Namespace,
    expected_manifest_sha256: str,
    bundle_root: Path,
) -> None:
    """Fail closed unless the artifact matches this run, request, SHA, and plan."""
    _validate_identity(args)
    if not _SHA256.fullmatch(expected_manifest_sha256):
        raise ValueError("invalid expected manifest digest")
    plan_file = _relative_bundle_path(bundle_root, plan_path)
    manifest_file = _relative_bundle_path(bundle_root, manifest_path)
    encoded = manifest_file.read_bytes()
    if hashlib.sha256(encoded).hexdigest() != expected_manifest_sha256:
        raise ValueError("manifest digest mismatch")
    manifest = json.loads(encoded)
    if not isinstance(manifest, dict) or set(manifest) != {
        "schema_version",
        "commit_sha",
        "workflow_run_id",
        "workflow_run_attempt",
        "execution_mode",
        "plan_sha256",
        "request_sha256",
    }:
        raise ValueError("invalid manifest schema")
    if (
        manifest.get("schema_version") != SCHEMA_VERSION
        or type(manifest.get("schema_version")) is not str
        or any(type(value) is not str for value in manifest.values())
        or not _COMMIT_SHA.fullmatch(manifest.get("commit_sha", ""))
        or not _SHA256.fullmatch(manifest.get("plan_sha256", ""))
        or not _SHA256.fullmatch(manifest.get("request_sha256", ""))
    ):
        raise ValueError("invalid manifest field types or schema version")
    plan_bytes = plan_file.read_bytes()
    plan = json.loads(plan_bytes.decode("utf-8"))
    if not isinstance(plan, dict):
        raise ValueError("plan must be an object")
    expected = {
        "schema_version": SCHEMA_VERSION,
        "commit_sha": args.commit_sha,
        "workflow_run_id": args.run_id,
        "workflow_run_attempt": args.run_attempt,
        "execution_mode": args.execution_mode,
        "plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
        "request_sha256": _request_sha256(args),
    }
    if any(not isinstance(value, str) for value in manifest.values()) or manifest != expected:
        raise ValueError("manifest does not match current run")


def _arguments() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("create", "verify"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--execution-plan", type=Path)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--commit-sha", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", required=True)
    parser.add_argument("--execution-mode", required=True)
    parser.add_argument("--acquisition-id", required=True)
    parser.add_argument("--budget-id", required=True)
    parser.add_argument("--providers", required=True)
    parser.add_argument("--logical-pages", required=True)
    parser.add_argument("--rows-per-page", required=True)
    parser.add_argument("--require-valid-credentials", required=True)
    parser.add_argument("--expected-manifest-sha256")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments().parse_args(argv)
    stage = "create" if args.operation == "create" else "bundle"
    try:
        if args.operation == "create":
            digest = create_manifest(args.plan, args.manifest, args, args.root)
            print(f"[OK] preflight manifest created sha256={digest}")
        else:
            if args.expected_manifest_sha256 is None:
                raise ValueError("expected digest is required")
            verify_manifest(
                args.plan,
                args.manifest,
                args,
                args.expected_manifest_sha256,
                args.root,
            )
            if args.execution_plan is not None:
                stage = "execution_plan"
                verify_manifest(
                    args.execution_plan,
                    args.manifest,
                    args,
                    args.expected_manifest_sha256,
                    args.root,
                )
            print("[OK] preflight artifact is bound to this run, request, and plan")
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        print(f"[ERROR] preflight manifest invalid stage={stage}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
