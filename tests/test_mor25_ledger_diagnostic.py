import io
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, call, patch

from scripts.mor25_ledger_diagnostic import (
    DIGEST, OPTIONS, diagnose, diagnose_budget, diagnose_manifest_from_env,
)
from src.scientific_sources.attempt_budget import parse_budget


class LedgerDiagnosticTest(unittest.TestCase):
    def setUp(self):
        self.driver = MagicMock()
        self.conn = self.driver.connect.return_value
        self.ceilings = dict.fromkeys(
            ("crossref", "google_drive", "microsoft_graph", "scival", "scopus", "wos"), 0
        )
        self.ceilings["openalex"] = 7
        self.set_authorization(("physical_attempt_ledger/2", DIGEST, 7, self.ceilings))

    def set_authorization(self, row):
        self.conn.execute.return_value.fetchone.side_effect = [
            (True, True, True, True), row
        ]

    def run_check(self):
        output = io.StringIO()
        with redirect_stdout(output):
            status = diagnose(self.driver, "private-test-value")
        self.assertNotIn("private-test-value", output.getvalue())
        return status, output.getvalue()

    def test_production_options(self):
        self.assertEqual(self.run_check(), (0, "pilot_read_ok\n"))
        self.driver.connect.assert_called_once_with("private-test-value", connect_timeout=5, options=OPTIONS)
        self.assertEqual(self.conn.execute.call_args_list[0], call("SET TRANSACTION READ ONLY"))

    def test_control_success_keeps_original_failure(self):
        self.driver.connect.side_effect = [ValueError("private-test-value"), self.conn]
        status, output = self.run_check()
        self.assertEqual(status, 1)
        self.assertIn("control_read_ok", output)
        self.assertEqual(self.driver.connect.call_args, call("private-test-value", connect_timeout=5))

    def test_connection_errors_emit_only_an_allowlisted_reason(self):
        for message, reason in (
            ('root certificate file "private-test-value" does not exist', "tls_root_certificate"),
            ("certificate verify failed", "tls_verification"),
            ("password authentication failed", "authentication"),
            ("(EAUTHQUERY) connection to upstream database failed", "pooler_auth_query"),
            ("(ENOTFOUND) tenant or user not found", "pooler_tenant_or_role"),
            ("could not translate host name", "dns"),
            ("connection timeout expired", "network"),
            ("Connection refused", "network"),
            ("unsupported startup parameter: options", "startup_parameter"),
            ("unexpected driver error", "unknown"),
        ):
            with self.subTest(reason=reason):
                error = ValueError(f"{message} private-test-value")
                self.driver.connect.side_effect = [error, error]
                status, output = self.run_check()
                self.assertEqual(status, 1)
                self.assertEqual(output.splitlines(), [
                    f"stage={stage} error=ValueError sqlstate=unknown reason={reason}"
                    for stage in ("pilot_connect", "control_connect")
                ])

    def test_parse_error_stops_before_connect(self):
        self.driver.conninfo.conninfo_to_dict.side_effect = ValueError("private-test-value")
        self.assertIn("stage=parse", self.run_check()[1])
        self.driver.connect.assert_not_called()

    def test_wrong_budget_fails(self):
        self.set_authorization(("physical_attempt_ledger/2", "other", 7, self.ceilings))
        self.assert_authorization_failure()

    def test_wrong_schema_fails_with_matching_budget(self):
        self.set_authorization(("physical_attempt_ledger/1", DIGEST, 7, self.ceilings))
        self.assert_authorization_failure()

    def test_provider_map_must_match_exactly(self):
        for ceilings in (
            {**self.ceilings, "extra_provider": 0},
            {**self.ceilings, "crossref": 1},
            {key: value for key, value in self.ceilings.items() if key != "wos"},
        ):
            with self.subTest(ceilings=ceilings):
                self.set_authorization(("physical_attempt_ledger/2", DIGEST, 7, ceilings))
                self.assert_authorization_failure()

    def test_limits_require_integers(self):
        for control in (False, True):
            for maximum, provider, value in (
                (7, "wos", False),
                (7, "wos", 0.0),
                (7, "openalex", 7.0),
                (7.0, "openalex", 7),
            ):
                with self.subTest(control=control, maximum=maximum, provider=provider, value=value):
                    if control:
                        self.driver.connect.side_effect = [ValueError(), self.conn]
                    self.set_authorization(("physical_attempt_ledger/2", DIGEST, maximum, {**self.ceilings, provider: value}))
                    self.assert_authorization_failure()

    def test_control_rejects_mismatched_authorization(self):
        self.driver.connect.side_effect = [ValueError("private-test-value"), self.conn]
        self.set_authorization(("physical_attempt_ledger/2", DIGEST, 7, {**self.ceilings, "scopus": 1}))
        self.assert_authorization_failure()

    def assert_authorization_failure(self):
        status, output = self.run_check()
        self.assertEqual(status, 1)
        self.assertIn("stage=verify_authorization", output)
        self.assertNotIn("read_ok", output)


class ApprovedBudgetDiagnosticTest(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "schema_version": "physical_attempt_budget/2",
            "acquisition_id": "new-acquisition",
            "budget_id": "new-budget",
            "plan_sha256": "a" * 64,
            "maximum_total_physical_attempts": 7,
            "provider_ceilings": {"openalex": 7},
        }
        self.budget = parse_budget(self.payload)
        self.driver = MagicMock()
        self.conn = self.driver.connect.return_value
        self.conn.__enter__.return_value = self.conn
        self.session = (True, True, True, True, True, True)
        self.authorization = (
            "physical_attempt_ledger/2", self.budget.sha256(), 7, {"openalex": 7}
        )
        self.visibility = (True,)
        self.counts = (0, 0)

    def run_check(self, *, payload=None, budget_sha=None, plan_sha=None, role="expected-role"):
        self.conn.execute.return_value.fetchone.side_effect = [
            self.session, self.authorization, self.visibility, self.counts
        ]
        output = io.StringIO()
        with patch(
            "src.scientific_sources.attempt_postgres_ledger.importlib.import_module",
            return_value=self.driver,
        ), redirect_stdout(output):
            status = diagnose_budget(
                "private-test-value",
                json.dumps(self.payload if payload is None else payload),
                self.budget.sha256() if budget_sha is None else budget_sha,
                self.payload["plan_sha256"] if plan_sha is None else plan_sha,
                role,
            )
        self.assertNotIn("private-test-value", output.getvalue())
        self.assertNotIn("expected-role", output.getvalue())
        return status, output.getvalue()

    def test_uses_runtime_connection_and_read_only_snapshot(self):
        self.assertEqual(self.run_check()[0], 0)
        self.driver.connect.assert_called_once_with(
            "private-test-value", connect_timeout=5, options=OPTIONS
        )
        statements = self.conn.execute.call_args_list
        self.assertEqual(statements[0], call("SET LOCAL statement_timeout = '10s'"))
        self.assertEqual(statements[1], call("SET LOCAL lock_timeout = '5s'"))
        self.assertIn("LOCK TABLE", statements[2].args[0])
        self.assertEqual(
            statements[3], call("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        self.assertEqual(statements[-1].args[1], ("new-acquisition", "new-budget") * 2)

    def test_invalid_budget_is_rejected_before_connection(self):
        for value in (True, 7.0):
            with self.subTest(value=value):
                self.assertEqual(
                    self.run_check(payload={**self.payload, "maximum_total_physical_attempts": value})[0], 1
                )
        self.assertEqual(self.run_check(budget_sha="b" * 64)[0], 1)
        self.assertEqual(self.run_check(plan_sha="b" * 64)[0], 1)
        self.driver.connect.assert_not_called()

    def test_session_identity_login_and_expiry_fail_closed(self):
        for index in range(6):
            with self.subTest(index=index):
                session = list((True,) * 6)
                session[index] = False
                self.session = tuple(session)
                self.assertIn("stage=session", self.run_check()[1])

    def test_authorization_requires_exact_schema_digest_and_integer_types(self):
        original = self.authorization
        for row in (
            None,
            ("physical_attempt_ledger/1", original[1], 7, {"openalex": 7}),
            (original[0], "b" * 64, 7, {"openalex": 7}),
            (original[0], original[1], 7.0, {"openalex": 7}),
            (original[0], original[1], 7, {"openalex": 7.0}),
            (original[0], original[1], 7, {"openalex": True}),
        ):
            with self.subTest(row=row):
                self.authorization = row
                self.assertIn("stage=authorization", self.run_check()[1])

    def test_any_attempt_or_refusal_is_rejected(self):
        for counts in ((1, 0), (0, 1), (False, 0), None):
            with self.subTest(counts=counts):
                self.counts = counts
                self.assertIn("stage=counters", self.run_check()[1])

    def test_unverified_visibility_is_rejected(self):
        for visibility in ((False,), (1,), None):
            with self.subTest(visibility=visibility):
                self.visibility = visibility
                self.assertIn("stage=visibility", self.run_check()[1])

    def test_driver_error_is_redacted_and_no_fallback_is_attempted(self):
        self.driver.connect.side_effect = ValueError("private-test-value")
        status, output = self.run_check()
        self.assertEqual(status, 1)
        self.assertIn("stage=connection", output)
        self.driver.connect.assert_called_once()

    def test_downloaded_budget_is_checked_before_ledger_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / ".mor25-reviewed-budget"
            artifact.mkdir()
            raw = json.dumps(self.payload).encode()
            budget_file = artifact / "budget.json"
            budget_file.write_bytes(raw)
            env = {
                "MOR25_BUDGET_PATH": ".mor25-reviewed-budget/budget.json",
                "MOR25_BUDGET_FILE_SHA256": hashlib.sha256(raw).hexdigest(),
                "MOR25_EXPECTED_BUDGET_SHA256": self.budget.sha256(),
                "MOR25_EXPECTED_PLAN_SHA256": self.payload["plan_sha256"],
                "MOR25_EXPECTED_SESSION_ROLE": "expected-role",
                "ATTEMPT_LEDGER_DSN": "private-test-value",
            }
            self.conn.execute.return_value.fetchone.side_effect = [
                self.session, self.authorization, self.visibility, self.counts
            ]
            with patch("scripts.mor25_ledger_diagnostic.Path.cwd", return_value=root), \
                 patch.dict(os.environ, env, clear=True), \
                 patch("src.scientific_sources.attempt_postgres_ledger.importlib.import_module",
                       return_value=self.driver), redirect_stdout(io.StringIO()):
                self.assertEqual(diagnose_manifest_from_env(), 0)
                self.assertEqual(self.driver.connect.call_count, 1)
                budget_file.write_bytes(raw + b" ")
                self.assertEqual(diagnose_manifest_from_env(), 1)
                budget_file.unlink()
                self.assertEqual(diagnose_manifest_from_env(), 1)
                self.assertEqual(self.driver.connect.call_count, 1)

    def test_manifest_is_hash_pinned_and_rejects_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = json.dumps(self.payload).encode()
            (root / "budget.json").write_bytes(raw)
            (root / "link.json").symlink_to(root / "budget.json")
            env = {
                "MOR25_BUDGET_PATH": "budget.json",
                "MOR25_BUDGET_FILE_SHA256": hashlib.sha256(raw).hexdigest(),
                "MOR25_EXPECTED_BUDGET_SHA256": self.budget.sha256(),
                "MOR25_EXPECTED_PLAN_SHA256": self.payload["plan_sha256"],
                "MOR25_EXPECTED_SESSION_ROLE": "expected-role",
                "ATTEMPT_LEDGER_DSN": "private-test-value",
            }
            with patch("scripts.mor25_ledger_diagnostic.Path.cwd", return_value=root), \
                 patch.dict(os.environ, env, clear=True), \
                 patch("scripts.mor25_ledger_diagnostic.diagnose_budget", return_value=0) as check, \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(diagnose_manifest_from_env(), 0)
                check.assert_called_once()
                for bad_path in ("../budget.json", "/budget.json", "link.json"):
                    os.environ["MOR25_BUDGET_PATH"] = bad_path
                    self.assertEqual(diagnose_manifest_from_env(), 1)
                os.environ["MOR25_BUDGET_PATH"] = "budget.json"
                os.environ["MOR25_BUDGET_FILE_SHA256"] = "b" * 64
                self.assertEqual(diagnose_manifest_from_env(), 1)
                check.assert_called_once()
