"""Discriminating negative controls for the read-only environment policy gate."""
import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from scripts import verify_mor26_environment_policy as policy_audit


ROOT = Path(__file__).resolve().parents[1]
PREFIX = "/repos/robertbartlomiejski/morskamary"
ENVIRONMENT_PATH = PREFIX + "/environments/mor26-acceptance"
POLICIES_PATH = ENVIRONMENT_PATH + "/deployment-branch-policies"


def configured_policy():
    policy = policy_audit.read_policy(ROOT / "config/mor26_environment_policy.json")
    policy["environment"]["id"] = 123
    return policy


def compliant_snapshot(policy):
    return {
        "environment": {
            "id": 123,
            "name": "mor26-acceptance",
            "can_admins_bypass": False,
            "protection_rules": [{
                "type": "required_reviewers",
                "prevent_self_review": False,
                "reviewers": [{
                    "type": "User",
                    "reviewer": {"id": 222437107, "login": "robertbartlomiejski"},
                }],
            }],
            "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
        },
        "branch_policies": [{"id": 1, "type": "branch", "name": "main"}],
        "main_branch": {
            "name": "main", "protected": True,
            "protection": {
                "enabled": True,
                "required_status_checks": {"contexts": copy.deepcopy(policy["main_branch"]["required_status_checks"])},
            },
        },
    }


def check(report, name):
    return next(row for row in report["checks"] if row["name"] == name)


def test_complete_configuration_pass_is_not_a_postgres_or_gate_test():
    policy = configured_policy()
    report = policy_audit.evaluate_policy(policy, compliant_snapshot(policy), observed_at="2026-12-15T12:00:00+00:00")
    assert report["status"] == "PASS"
    assert report["observed_environment"] == {"id": 123, "name": "mor26-acceptance"}
    assert len(report["policy_sha256"]) == len(report["configuration_digest"]) == 64
    assert report["observed_at"] == "2026-12-15T12:00:00+00:00"
    assert report["shared_postgres_acceptance"] == {"status": "UNKNOWN", "reason": "not_executed"}
    assert report["credential_scope_inventory"]["status"] == "UNKNOWN"
    assert any("native approval gate" in item for item in report["limitations"])


@pytest.mark.parametrize("value", [None, 0, "false"])
def test_non_boolean_admin_bypass_is_unknown(value):
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    snapshot["environment"]["can_admins_bypass"] = value
    report = policy_audit.evaluate_policy(policy, snapshot)
    assert report["status"] == "UNKNOWN"
    assert check(report, "environment.can_admins_bypass")["status"] == "UNKNOWN"


def test_absent_bypass_is_not_false_even_with_a_manual_claim():
    policy = configured_policy()
    policy["ui_bypass_attestation"] = {"verified": True, "can_admins_bypass": False}
    snapshot = compliant_snapshot(policy)
    del snapshot["environment"]["can_admins_bypass"]
    report = policy_audit.evaluate_policy(policy, snapshot)
    assert report["status"] == "UNKNOWN"
    assert report["configuration"]["environment.can_admins_bypass_present"] is False


@pytest.mark.parametrize("mutation", ["bypass", "reviewer", "self_review", "environment_id"])
def test_actual_security_drift_fails(mutation):
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    if mutation == "bypass":
        snapshot["environment"]["can_admins_bypass"] = True
    elif mutation == "reviewer":
        snapshot["environment"]["protection_rules"][0]["reviewers"] = []
    elif mutation == "self_review":
        snapshot["environment"]["protection_rules"][0]["prevent_self_review"] = True
    else:
        snapshot["environment"]["id"] = 456
    assert policy_audit.evaluate_policy(policy, snapshot)["status"] == "FAIL"


def test_unknown_expected_environment_id_requires_enrollment():
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    policy["environment"]["id"] = None
    report = policy_audit.evaluate_policy(policy, snapshot)
    assert report["status"] == "UNKNOWN"
    assert check(report, "environment.id")["reason"] == "environment_id_enrollment_required"
    assert report["observed_environment"]["id"] == 123
    assert policy["environment"]["id"] is None


def test_proven_failure_does_not_hide_unknown_fields():
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    del snapshot["environment"]["can_admins_bypass"]
    snapshot["branch_policies"].append({"id": 2, "type": "tag", "name": "main"})
    report = policy_audit.evaluate_policy(policy, snapshot)
    assert report["status"] == "FAIL"
    assert check(report, "environment.can_admins_bypass")["status"] == "UNKNOWN"
    assert check(report, "environment.allowed_refs")["status"] == "FAIL"


@pytest.mark.parametrize("part", ["environment", "branch_policies", "main_branch"])
def test_wrong_endpoint_shapes_are_unknown(part):
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    snapshot[part] = "not an endpoint object"
    assert policy_audit.evaluate_policy(policy, snapshot)["status"] == "UNKNOWN"


def test_a_boolean_reviewer_id_is_not_an_integer_identity():
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    snapshot["environment"]["protection_rules"][0]["reviewers"][0]["reviewer"]["id"] = True
    report = policy_audit.evaluate_policy(policy, snapshot)
    assert report["status"] == "UNKNOWN"
    assert check(report, "environment.reviewers")["reason"] == "missing_or_invalid_reviewers"


@pytest.mark.parametrize("part", ["reviewer", "ref"])
def test_nested_type_objects_are_unknown_instead_of_crashing(part):
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    if part == "reviewer":
        snapshot["environment"]["protection_rules"][0]["reviewers"][0]["type"] = {"invalid": "User"}
    else:
        snapshot["branch_policies"][0]["type"] = ["branch"]
    assert policy_audit.evaluate_policy(policy, snapshot)["status"] == "UNKNOWN"


def test_protected_branch_without_required_checks_does_not_pass():
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    snapshot["main_branch"]["protection"]["required_status_checks"]["contexts"] = []
    assert policy_audit.evaluate_policy(policy, snapshot)["status"] == "FAIL"
    del snapshot["main_branch"]["protection"]["required_status_checks"]["contexts"]
    assert policy_audit.evaluate_policy(policy, snapshot)["status"] == "UNKNOWN"


def paged_client(monkeypatch, *, second_page_error=False, next_origin=policy_audit.API_ORIGIN):
    policy = configured_policy()
    snapshot = compliant_snapshot(policy)
    client = policy_audit.GitHubClient("unused-fixture-token")
    requested = []

    def read(path):
        requested.append(path)
        if path == ENVIRONMENT_PATH:
            return snapshot["environment"], ""
        if path == PREFIX + "/branches/main":
            return snapshot["main_branch"], ""
        if path == POLICIES_PATH + "?per_page=100&page=1":
            link = f'<{next_origin}{POLICIES_PATH}?per_page=100&page=2>; rel="next"'
            return {"total_count": 2, "branch_policies": snapshot["branch_policies"]}, link
        assert path == POLICIES_PATH + "?per_page=100&page=2"
        if second_page_error:
            raise policy_audit.GitHubReadError("http_403")
        return {"total_count": 2, "branch_policies": [{"id": 2, "type": "tag", "name": "main"}]}, ""

    monkeypatch.setattr(client, "_read_json", read)
    return policy, client, requested


def test_an_additional_ref_on_the_second_page_is_not_missed(monkeypatch):
    policy, client, requested = paged_client(monkeypatch)
    report = policy_audit.audit(policy, client)
    assert report["status"] == "FAIL"
    assert check(report, "environment.allowed_refs")["status"] == "FAIL"
    assert any(path.endswith("page=2") for path in requested)
    assert not any("secrets" in path for path in requested)


def test_failed_second_page_is_unknown_and_cannot_use_partial_list(monkeypatch):
    policy, client, _ = paged_client(monkeypatch, second_page_error=True)
    report = policy_audit.audit(policy, client)
    assert report["status"] == "UNKNOWN"
    assert check(report, "environment.allowed_refs")["reason"] == "http_403"


def test_pagination_cannot_forward_a_token_to_another_origin(monkeypatch):
    policy, client, requested = paged_client(monkeypatch, next_origin="https://untrusted.invalid")
    report = policy_audit.audit(policy, client)
    assert report["status"] == "UNKNOWN"
    assert check(report, "environment.allowed_refs")["reason"] == "invalid_pagination"
    assert not any(path.endswith("page=2") for path in requested)


@pytest.mark.parametrize("count", [True, 2])
def test_missing_pagination_or_invalid_count_cannot_produce_a_complete_read(monkeypatch, count):
    client = policy_audit.GitHubClient("")
    monkeypatch.setattr(client, "_read_json", lambda path: (
        {"total_count": count, "branch_policies": [{"id": 1, "type": "branch", "name": "main"}]}, ""))
    with pytest.raises(policy_audit.GitHubReadError):
        client.paginate(POLICIES_PATH, "branch_policies")


def test_http_denial_is_sanitized_and_does_not_reveal_body_or_token():
    client = policy_audit.GitHubClient("do-not-print-token")

    def denied(request, timeout):
        assert request.get_method() == "GET"
        raise HTTPError(request.full_url, 403, "do-not-print-reason", {}, io.BytesIO(b"do-not-print-body"))

    client._opener = SimpleNamespace(open=denied)
    with pytest.raises(policy_audit.GitHubReadError) as error:
        client.get(ENVIRONMENT_PATH)
    assert str(error.value) == "http_403"
    with pytest.raises(policy_audit.GitHubReadError, match="invalid_path"):
        client.get("https://untrusted.invalid/")


def test_cli_archives_unknown_without_using_or_printing_database_credentials(monkeypatch, tmp_path, capsys):
    class DeniedClient:
        def __init__(self, token):
            pass

        def get(self, path):
            raise policy_audit.GitHubReadError("http_403")

        def paginate(self, path, key):
            raise policy_audit.GitHubReadError("http_403")

    monkeypatch.setattr(policy_audit, "GitHubClient", DeniedClient)
    monkeypatch.setenv("MOR26_ACCEPTANCE_RUNTIME_DSN", "do-not-print-dsn")
    monkeypatch.setenv("GH_TOKEN", "do-not-print-token")
    output = tmp_path / "audit.json"
    exit_code = policy_audit.main([
        "--policy", str(ROOT / "config/mor26_environment_policy.json"), "--output", str(output),
    ])
    report = json.loads(output.read_text())
    assert exit_code == 2 and report["status"] == "UNKNOWN"
    assert all(row["reason"] == "http_403" for row in report["checks"])
    assert "do-not-print" not in output.read_text() + capsys.readouterr().out


def test_invalid_policy_still_writes_a_failed_report(tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text('{"schema_version":1,"schema_version":2}')
    output = tmp_path / "audit.json"
    assert policy_audit.main(["--policy", str(policy), "--output", str(output)]) == 1
    assert json.loads(output.read_text())["status"] == "FAIL"
