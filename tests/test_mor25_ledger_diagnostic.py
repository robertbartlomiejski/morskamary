import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, call

from scripts.mor25_ledger_diagnostic import DIGEST, OPTIONS, diagnose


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
