from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.live_preflight_manifest import create_manifest, main, verify_manifest
from scripts.manage_physical_attempt_budget import _cmd_init
from src.scientific_sources.attempt_budget import load_budget


class LivePreflightManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.plan = Path("plan.json")
        self.manifest = Path("manifest.json")
        (self.root / self.plan).write_text(json.dumps({"providers": ["openalex"], "pages": 3}))
        self.args = argparse.Namespace(
            commit_sha="a" * 40,
            run_id="12345",
            run_attempt="1",
            execution_mode="controlled_replication",
            acquisition_id="approved-acquisition",
            budget_id="approved-budget",
            providers="openalex",
            logical_pages="3",
            rows_per_page="50",
            require_valid_credentials="true",
        )
        self.digest = create_manifest(self.plan, self.manifest, self.args, self.root)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def verify(self, **changes: str) -> None:
        values = vars(self.args).copy()
        values.update(changes)
        verify_manifest(
            self.plan, self.manifest, argparse.Namespace(**values), self.digest, self.root
        )

    def test_manifest_binds_run_request_and_plan(self) -> None:
        self.verify()
        manifest = json.loads((self.root / self.manifest).read_text())
        self.assertEqual(manifest["commit_sha"], self.args.commit_sha)
        self.assertEqual(manifest["workflow_run_id"], self.args.run_id)
        self.assertEqual(manifest["workflow_run_attempt"], self.args.run_attempt)
        self.assertEqual(manifest["plan_sha256"], hashlib.sha256((self.root / self.plan).read_bytes()).hexdigest())

    def test_rejects_reformatted_plan_with_same_json(self) -> None:
        original = (self.root / self.plan).read_bytes()
        (self.root / self.plan).write_bytes(original + b"\n")
        with self.assertRaisesRegex(ValueError, "manifest does not match"):
            self.verify()

    def test_create_rejects_manifest_aliases_without_changing_plan(self) -> None:
        original = (self.root / self.plan).read_bytes()
        alias = Path("plan-hardlink.json")
        os.link(self.root / self.plan, self.root / alias)
        for manifest in (self.plan, alias):
            with self.subTest(manifest=manifest):
                with self.assertRaises(ValueError):
                    create_manifest(self.plan, manifest, self.args, self.root)
                self.assertEqual((self.root / self.plan).read_bytes(), original)
        self.verify()

    def test_cli_rejects_same_input_and_output_without_changing_plan(self) -> None:
        original = (self.root / self.plan).read_bytes()
        output = io.StringIO()
        with redirect_stdout(output):
            result = main([
                "create", "--root", str(self.root), "--plan", str(self.plan),
                "--manifest", str(self.plan), "--commit-sha", self.args.commit_sha,
                "--run-id", self.args.run_id, "--run-attempt", self.args.run_attempt,
                "--execution-mode", self.args.execution_mode, "--acquisition-id", self.args.acquisition_id,
                "--budget-id", self.args.budget_id, "--providers", self.args.providers,
                "--logical-pages", self.args.logical_pages, "--rows-per-page", self.args.rows_per_page,
                "--require-valid-credentials", self.args.require_valid_credentials,
            ])
        self.assertEqual(result, 1)
        self.assertEqual(output.getvalue(), "[ERROR] preflight manifest invalid stage=create\n")
        self.assertEqual((self.root / self.plan).read_bytes(), original)

    def test_cli_redacts_errors_at_each_stage(self) -> None:
        argv = [
            "verify", "--root", str(self.root), "--plan", str(self.plan),
            "--execution-plan", "execution.json", "--manifest", str(self.manifest),
            "--expected-manifest-sha256", self.digest, "--commit-sha", self.args.commit_sha,
            "--run-id", self.args.run_id, "--run-attempt", self.args.run_attempt,
            "--execution-mode", self.args.execution_mode, "--acquisition-id", self.args.acquisition_id,
            "--budget-id", self.args.budget_id, "--providers", self.args.providers,
            "--logical-pages", self.args.logical_pages, "--rows-per-page", self.args.rows_per_page,
            "--require-valid-credentials", self.args.require_valid_credentials,
        ]
        for stage, failures in (
            ("bundle", [ValueError("private-test-value")]),
            ("execution_plan", [None, ValueError("private-test-value")]),
        ):
            output = io.StringIO()
            with self.subTest(stage=stage), patch(
                "scripts.live_preflight_manifest.verify_manifest", side_effect=failures
            ), redirect_stdout(output):
                self.assertEqual(main(argv), 1)
                self.assertEqual(output.getvalue(), f"[ERROR] preflight manifest invalid stage={stage}\n")

    def test_cli_redacts_json_recursion_error_without_traceback(self) -> None:
        output = io.StringIO()
        with patch(
            "scripts.live_preflight_manifest.json.loads", side_effect=RecursionError("private-test-value")
        ) as loads, redirect_stdout(output):
            result = main([
                "create", "--root", str(self.root), "--plan", str(self.plan),
                "--manifest", str(self.manifest), "--commit-sha", self.args.commit_sha,
                "--run-id", self.args.run_id, "--run-attempt", self.args.run_attempt,
                "--execution-mode", self.args.execution_mode, "--acquisition-id", self.args.acquisition_id,
                "--budget-id", self.args.budget_id, "--providers", self.args.providers,
                "--logical-pages", self.args.logical_pages, "--rows-per-page", self.args.rows_per_page,
                "--require-valid-credentials", self.args.require_valid_credentials,
            ])
        loads.assert_called_once()
        self.assertEqual(result, 1)
        self.assertEqual(output.getvalue(), "[ERROR] preflight manifest invalid stage=create\n")

    def test_manifest_plan_digest_matches_initialized_budget(self) -> None:
        (self.root / self.plan).write_text(json.dumps({
            "providers": ["openalex"], "queries": 1,
            "logical_pages": 1, "rows_per_page": 5,
        }, indent=2) + "\n")
        create_manifest(self.plan, self.manifest, self.args, self.root)
        args = argparse.Namespace(
            plan=str(self.root / self.plan), acquisition_id="acquisition", budget_id="budget",
            workflow_run_id="123", run_attempt=1, budget_output=str(self.root / "budget.json"),
            ledger=str(self.root / "ledger.sqlite"), github_env=None,
        )
        with patch("scripts.manage_physical_attempt_budget.find_ungoverned_network_routes", return_value=[]), \
             patch.dict("os.environ", {"ATTEMPT_LEDGER_BACKEND": "sqlite"}):
            self.assertEqual(_cmd_init(args), 0)
        manifest = json.loads((self.root / self.manifest).read_text())
        self.assertEqual(manifest["plan_sha256"], load_budget(self.root / "budget.json").plan_sha256)

    def test_rejects_other_sha_run_or_request(self) -> None:
        for change in (
            {"commit_sha": "b" * 40},
            {"run_id": "54321"},
            {"run_attempt": "2"},
            {"execution_mode": "exploratory_live"},
            {"acquisition_id": "another-acquisition"},
            {"budget_id": "another-budget"},
            {"providers": "scopus"},
            {"logical_pages": "2"},
            {"rows_per_page": "20"},
            {"require_valid_credentials": "false"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify(**change)

    def test_rejects_modified_plan_manifest_and_digest(self) -> None:
        (self.root / self.plan).write_text(json.dumps({"providers": ["scopus"], "pages": 3}))
        with self.assertRaises(ValueError):
            self.verify()
        (self.root / self.plan).write_text(json.dumps({"providers": ["openalex"], "pages": 3}))
        (self.root / self.manifest).write_text('{"schema_version":"wrong"}')
        with self.assertRaises(ValueError):
            self.verify()
        invalid = {
            "schema_version": "wrong",
            "commit_sha": self.args.commit_sha,
            "workflow_run_id": self.args.run_id,
            "workflow_run_attempt": self.args.run_attempt,
            "execution_mode": self.args.execution_mode,
            "plan_sha256": "0" * 64,
            "request_sha256": "0" * 64,
        }
        encoded = json.dumps(invalid, sort_keys=True, separators=(",", ":")) + "\n"
        (self.root / self.manifest).write_text(encoded)
        with self.assertRaises(ValueError):
            verify_manifest(
                self.plan,
                self.manifest,
                self.args,
                hashlib.sha256(encoded.encode()).hexdigest(),
                self.root,
            )

    def test_rejects_changed_manifest_bytes_with_valid_contents(self) -> None:
        manifest = self.root / self.manifest
        manifest.write_bytes(manifest.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "manifest digest mismatch"):
            self.verify()

    def test_rejects_unsafe_acquisition_and_budget_ids(self) -> None:
        for field in ("acquisition_id", "budget_id"):
            values = vars(self.args).copy()
            values[field] = "../untrusted"
            with self.subTest(field=field), self.assertRaises(ValueError):
                create_manifest(
                    self.plan, Path("invalid.json"), argparse.Namespace(**values), self.root
                )

    def test_rejects_bundle_path_traversal_absolute_paths_and_symlinks(self) -> None:
        for bad in (
            Path("../outside.json"),
            Path("subdir/../../outside.json"),
            Path("/tmp/outside.json"),
            Path(r"..\outside.json"),
        ):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                verify_manifest(self.plan, bad, self.args, self.digest, self.root)

        target = self.root / "real-manifest.json"
        target.write_bytes((self.root / self.manifest).read_bytes())
        (self.root / "linked-manifest.json").symlink_to(target)
        with self.assertRaises(ValueError):
            verify_manifest(
                self.plan, Path("linked-manifest.json"), self.args, self.digest, self.root
            )

        outside_temporary = tempfile.TemporaryDirectory()
        self.addCleanup(outside_temporary.cleanup)
        outside = Path(outside_temporary.name) / "outside-plan.json"
        outside.write_text(json.dumps({"providers": ["openalex"], "pages": 3}))
        (self.root / "linked-plan.json").symlink_to(outside)
        with self.assertRaises(ValueError):
            verify_manifest(
                Path("linked-plan.json"),
                self.manifest,
                self.args,
                self.digest,
                self.root,
            )

        (self.root / "linked-directory").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            verify_manifest(
                self.plan,
                Path("linked-directory/manifest.json"),
                self.args,
                self.digest,
                self.root,
            )

    def test_requires_exact_schema_version_even_with_matching_file_digest(self) -> None:
        invalid = json.loads((self.root / self.manifest).read_text())
        invalid["schema_version"] = "live_preflight_manifest/1"
        encoded = json.dumps(invalid, sort_keys=True, separators=(",", ":")) + "\n"
        (self.root / self.manifest).write_text(encoded)
        with self.assertRaisesRegex(ValueError, "schema version"):
            verify_manifest(
                self.plan,
                self.manifest,
                self.args,
                hashlib.sha256(encoded.encode()).hexdigest(),
                self.root,
            )

    def test_rejects_non_string_manifest_fields(self) -> None:
        valid = json.loads((self.root / self.manifest).read_text())
        for field in valid:
            invalid = dict(valid)
            invalid[field] = 1
            encoded = json.dumps(invalid, sort_keys=True, separators=(",", ":")) + "\n"
            (self.root / self.manifest).write_text(encoded)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "invalid manifest field types"):
                verify_manifest(
                    self.plan,
                    self.manifest,
                    self.args,
                    hashlib.sha256(encoded.encode()).hexdigest(),
                    self.root,
                )


if __name__ == "__main__":
    unittest.main()
