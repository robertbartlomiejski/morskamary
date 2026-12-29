#!/usr/bin/env python3
"""Read-only, fail-closed MOR-26 environment configuration audit.

No database or provider credential is read. A policy is an expectation, not a
server receipt. Missing administrative data, including ``can_admins_bypass``,
never becomes a permissive default. UI evidence is deliberately not a gate
override. The main-branch read proves only the reported protection/checks;
enforcement, bypass exceptions and secret scope require separate receipts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, unquote
from urllib.request import HTTPRedirectHandler, Request, build_opener


API_ORIGIN = "https://api.github.com"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_PAGES = 100
EXIT_CODES = {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}
_MISSING = object()


class GitHubReadError(RuntimeError):
    """Only a fixed diagnostic code may leave the HTTP adapter."""

    def __init__(self, code: str):
        allowed = {
            "invalid_path", "network_unavailable", "invalid_json",
            "response_too_large", "unexpected_response", "invalid_pagination",
            "incomplete_pagination", "pagination_limit", "pagination_changed",
        }
        self.code = code if code in allowed or re.fullmatch(r"http_[0-9]{3}", code) else "unexpected_response"
        super().__init__(self.code)


class PolicyError(ValueError):
    """The desired policy is absent or not a supported policy document."""


class ReadClient(Protocol):
    def get(self, path: str) -> Any: ...

    def paginate(self, path: str, key: str) -> list[Any]: ...


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _invalid_constant(value: str) -> Any:
    raise ValueError("nonfinite_json_number")


def _parse_json(raw: bytes | str) -> Any:
    return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


def _relative_path(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise GitHubReadError("invalid_path")
    if len(path) > 4096 or any(ord(char) < 33 for char in path) or "\\" in path:
        raise GitHubReadError("invalid_path")
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment or ".." in unquote(parsed.path).split("/"):
        raise GitHubReadError("invalid_path")
    return path


class GitHubClient:
    """A bounded GET-only client; tokens never follow redirects or Link hosts."""

    def __init__(self, token: str):
        self._token = token
        self._opener = build_opener(_NoRedirect())

    def _read_json(self, path: str) -> tuple[Any, str]:
        path = _relative_path(path)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
            "User-Agent": "morskamary-mor26-policy-audit",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        request = Request(API_ORIGIN + path, headers=headers, method="GET")
        try:
            with self._opener.open(request, timeout=20) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise GitHubReadError("response_too_large")
                link = response.headers.get("Link", "")
        except HTTPError as exc:
            raise GitHubReadError(f"http_{exc.code}") from None
        except (URLError, OSError, TimeoutError, ValueError):
            raise GitHubReadError("network_unavailable") from None
        try:
            return _parse_json(raw), link
        except (ValueError, UnicodeError):
            raise GitHubReadError("invalid_json") from None

    def get(self, path: str) -> Any:
        return self._read_json(path)[0]

    def paginate(self, path: str, key: str) -> list[Any]:
        """Require every page, stable totals, and unique object IDs."""
        original = urlsplit(_relative_path(path))
        query = [(key_, value) for key_, value in parse_qsl(original.query, keep_blank_values=True)
                 if key_ not in {"page", "per_page"}]
        current = original.path + "?" + urlencode(query + [("per_page", "100"), ("page", "1")])
        seen_paths: set[str] = set()
        seen_ids: set[int] = set()
        items: list[Any] = []
        total: int | None = None
        for _ in range(MAX_PAGES):
            if current in seen_paths:
                raise GitHubReadError("invalid_pagination")
            seen_paths.add(current)
            page, link = self._read_json(current)
            if not isinstance(page, dict) or not isinstance(page.get(key), list):
                raise GitHubReadError("unexpected_response")
            count = page.get("total_count")
            if type(count) is not int or count < 0:
                raise GitHubReadError("unexpected_response")
            if total is not None and count != total:
                raise GitHubReadError("pagination_changed")
            total = count
            for item in page[key]:
                if not isinstance(item, dict) or not _positive_int(item.get("id")):
                    raise GitHubReadError("unexpected_response")
                if item["id"] in seen_ids:
                    raise GitHubReadError("invalid_pagination")
                seen_ids.add(item["id"])
                items.append(item)
            if len(items) > total:
                raise GitHubReadError("incomplete_pagination")
            next_paths = re.findall(r'<([^>]+)>;\s*rel="next"', link)
            if len(next_paths) > 1:
                raise GitHubReadError("invalid_pagination")
            if not next_paths:
                if len(items) != total:
                    raise GitHubReadError("incomplete_pagination")
                return items
            next_url = urlsplit(next_paths[0])
            if (next_url.scheme != "https" or next_url.netloc != "api.github.com"
                    or next_url.path != original.path or next_url.fragment):
                raise GitHubReadError("invalid_pagination")
            next_query = parse_qsl(next_url.query, keep_blank_values=True)
            stable_query = [(key_, value) for key_, value in next_query if key_ not in {"page", "per_page"}]
            if sorted(stable_query) != sorted(query):
                raise GitHubReadError("invalid_pagination")
            current = _relative_path(next_url.path + "?" + next_url.query)
        raise GitHubReadError("pagination_limit")


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _strings(value: Any) -> bool:
    return (isinstance(value, list) and bool(value)
            and all(isinstance(item, str) and item and len(item) <= 256 for item in value)
            and len(set(value)) == len(value))


def digest_json(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _validate_policy(policy: Any) -> None:
    if not isinstance(policy, dict) or type(policy.get("schema_version")) is not int or policy["schema_version"] != 1:
        raise PolicyError("invalid_policy")
    if (not isinstance(policy.get("repository"), str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", policy["repository"])):
        raise PolicyError("invalid_policy")
    environment = policy.get("environment")
    branch = policy.get("main_branch")
    controller = policy.get("controller")
    if not isinstance(environment, dict) or not isinstance(branch, dict) or not isinstance(controller, dict):
        raise PolicyError("invalid_policy")
    if environment.get("name") != "mor26-acceptance" or "id" not in environment:
        raise PolicyError("invalid_policy")
    if environment["id"] is not None and not _positive_int(environment["id"]):
        raise PolicyError("invalid_policy")
    if type(environment.get("prevent_self_review")) is not bool or environment.get("can_admins_bypass") is not False:
        raise PolicyError("invalid_policy")
    if environment.get("deployment_branch_policy") != {"protected_branches": False, "custom_branch_policies": True}:
        raise PolicyError("invalid_policy")
    for field in ("protected_branches", "custom_branch_policies"):
        if type(environment["deployment_branch_policy"][field]) is not bool:
            raise PolicyError("invalid_policy")
    if environment.get("allowed_refs") != [{"type": "branch", "name": "main"}]:
        raise PolicyError("invalid_policy")
    reviewers = environment.get("reviewers")
    if not isinstance(reviewers, list) or not reviewers:
        raise PolicyError("invalid_policy")
    identities: set[tuple[str, int]] = set()
    for reviewer in reviewers:
        if (not isinstance(reviewer, dict) or reviewer.get("type") != "User"
                or not _positive_int(reviewer.get("id")) or not isinstance(reviewer.get("login"), str)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", reviewer["login"])):
            raise PolicyError("invalid_policy")
        identity = (reviewer["type"], reviewer["id"])
        if identity in identities:
            raise PolicyError("invalid_policy")
        identities.add(identity)
    if branch.get("name") != "main" or not _strings(branch.get("required_status_checks")):
        raise PolicyError("invalid_policy")
    if (controller.get("ref") != "refs/heads/main" or type(controller.get("run_attempt")) is not int
            or controller["run_attempt"] != 1):
        raise PolicyError("invalid_policy")
    for field in ("allowed_actors", "allowed_pr_authors", "required_workflows"):
        if not _strings(controller.get(field)):
            raise PolicyError("invalid_policy")
    paths = [controller.get("workflow_path"), controller.get("canary_workflow_path"), *controller["required_workflows"]]
    if any(not isinstance(path, str) or not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_-]+\.ya?ml", path) for path in paths):
        raise PolicyError("invalid_policy")
    if controller["workflow_path"] in controller["required_workflows"]:
        raise PolicyError("invalid_policy")
    if policy.get("credential_names") != ["MOR26_ACCEPTANCE_AUTH_DSN", "MOR26_ACCEPTANCE_RUNTIME_DSN"]:
        raise PolicyError("invalid_policy")


def read_policy(path: str | Path) -> dict[str, Any]:
    try:
        policy = _parse_json(Path(path).read_text(encoding="utf-8"))
        _validate_policy(policy)
    except (OSError, ValueError, UnicodeError):
        raise PolicyError("invalid_policy") from None
    return dict(policy)


def _safe_text(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./*? ()-]{1,256}", value):
        return value
    return None


def evaluate_policy(policy: dict[str, Any], snapshot: dict[str, Any], *, observed_at: str | None = None) -> dict[str, Any]:
    """Evaluate collected metadata without network calls or permissive defaults."""
    checks: list[dict[str, str]] = []
    configuration: dict[str, Any] = {}

    def add(name: str, status: str, reason: str) -> None:
        checks.append({"name": name, "status": status, "reason": reason})

    def exact(name: str, actual: Any, expected: Any) -> None:
        configuration[name] = actual if type(actual) is type(expected) and not isinstance(actual, str) else _safe_text(actual)
        if actual is _MISSING or type(actual) is not type(expected):
            add(name, "UNKNOWN", "missing_or_invalid_field")
        else:
            add(name, "PASS" if actual == expected else "FAIL", "matches_policy" if actual == expected else "policy_drift")

    try:
        _validate_policy(policy)
    except PolicyError:
        add("policy", "FAIL", "invalid_policy")
        return _report(None, checks, configuration, observed_at)

    environment = snapshot.get("environment")
    expected_environment = policy["environment"]
    errors = snapshot.get("errors", {})

    def read_error(key: str) -> str:
        value = errors.get(key) if isinstance(errors, dict) else None
        return GitHubReadError(value).code if isinstance(value, str) else "missing_or_invalid_response"

    if not isinstance(environment, dict):
        add("environment.read", "UNKNOWN", read_error("environment"))
    else:
        actual_id = environment.get("id")
        configuration["environment.id"] = actual_id if _positive_int(actual_id) else None
        if expected_environment["id"] is None:
            add("environment.id", "UNKNOWN", "environment_id_enrollment_required")
        else:
            exact("environment.id", environment.get("id", _MISSING), expected_environment["id"])
        exact("environment.name", environment.get("name", _MISSING), expected_environment["name"])
        configuration["environment.can_admins_bypass_present"] = "can_admins_bypass" in environment
        exact("environment.can_admins_bypass", environment.get("can_admins_bypass", _MISSING),
              expected_environment["can_admins_bypass"])
        rules = environment.get("protection_rules")
        if not isinstance(rules, list) or not all(isinstance(rule, dict) and isinstance(rule.get("type"), str) for rule in rules):
            add("environment.reviewers", "UNKNOWN", "missing_or_invalid_protection_rules")
        else:
            required = [rule for rule in rules if rule["type"] == "required_reviewers"]
            if len(required) != 1:
                add("environment.reviewers", "FAIL", "required_reviewers_rule_absent_or_duplicated")
            else:
                rule = required[0]
                exact("environment.prevent_self_review", rule.get("prevent_self_review", _MISSING),
                      expected_environment["prevent_self_review"])
                actual_reviewers = rule.get("reviewers")
                normalized = []
                malformed = not isinstance(actual_reviewers, list)
                for entry in actual_reviewers if isinstance(actual_reviewers, list) else []:
                    reviewer = entry.get("reviewer") if isinstance(entry, dict) else None
                    if (not isinstance(entry, dict) or not isinstance(entry.get("type"), str)
                            or entry["type"] not in {"User", "Team"}
                            or not isinstance(reviewer, dict) or not _positive_int(reviewer.get("id"))):
                        malformed = True
                        continue
                    if entry["type"] == "User" and _safe_text(reviewer.get("login")) is None:
                        malformed = True
                        continue
                    normalized.append({"type": entry["type"], "id": reviewer["id"], "login": _safe_text(reviewer.get("login"))})
                configuration["environment.reviewers"] = normalized
                if malformed:
                    add("environment.reviewers", "UNKNOWN", "missing_or_invalid_reviewers")
                else:
                    same = sorted(normalized, key=lambda row: (row["type"], row["id"])) == sorted(
                        expected_environment["reviewers"], key=lambda row: (row["type"], row["id"]))
                    add("environment.reviewers", "PASS" if same else "FAIL", "matches_policy" if same else "policy_drift")
        deployment = environment.get("deployment_branch_policy", _MISSING)
        if deployment is None:
            add("environment.deployment_branch_policy", "FAIL", "deployment_refs_unrestricted")
        elif not isinstance(deployment, dict):
            add("environment.deployment_branch_policy", "UNKNOWN", "missing_or_invalid_field")
        else:
            for field, expected in expected_environment["deployment_branch_policy"].items():
                exact(f"environment.deployment_branch_policy.{field}", deployment.get(field, _MISSING), expected)

    refs = snapshot.get("branch_policies")
    if not isinstance(refs, list):
        add("environment.allowed_refs", "UNKNOWN", read_error("branch_policies"))
    elif any(not isinstance(ref, dict) or not isinstance(ref.get("type"), str) or ref["type"] not in {"branch", "tag"}
             or _safe_text(ref.get("name")) is None for ref in refs):
        add("environment.allowed_refs", "UNKNOWN", "missing_or_invalid_ref_policy")
    else:
        actual_refs = sorted([{"type": ref["type"], "name": ref["name"]} for ref in refs],
                             key=lambda ref: (ref["type"], ref["name"]))
        configuration["environment.allowed_refs"] = actual_refs
        same = actual_refs == expected_environment["allowed_refs"]
        add("environment.allowed_refs", "PASS" if same else "FAIL", "matches_policy" if same else "policy_drift")

    branch = snapshot.get("main_branch")
    if not isinstance(branch, dict):
        add("main_branch.read", "UNKNOWN", read_error("main_branch"))
    else:
        exact("main_branch.name", branch.get("name", _MISSING), policy["main_branch"]["name"])
        exact("main_branch.protected", branch.get("protected", _MISSING), True)
        protection = branch.get("protection")
        if not isinstance(protection, dict):
            add("main_branch.required_status_checks", "UNKNOWN", "missing_or_invalid_protection")
        else:
            exact("main_branch.protection_enabled", protection.get("enabled", _MISSING), True)
            required_checks = protection.get("required_status_checks", _MISSING)
            if required_checks is None:
                add("main_branch.required_status_checks", "FAIL", "required_status_checks_absent")
            elif not isinstance(required_checks, dict):
                add("main_branch.required_status_checks", "UNKNOWN", "missing_or_invalid_status_checks")
            else:
                contexts = required_checks.get("contexts", _MISSING)
                if not isinstance(contexts, list) or any(_safe_text(context) is None for context in contexts):
                    add("main_branch.required_status_checks", "UNKNOWN", "missing_or_invalid_status_contexts")
                else:
                    configuration["main_branch.required_status_checks"] = sorted(contexts)
                    same = set(policy["main_branch"]["required_status_checks"]).issubset(contexts)
                    add("main_branch.required_status_checks", "PASS" if same else "FAIL",
                        "required_checks_present" if same else "required_checks_missing")
    return _report(policy, checks, configuration, observed_at)


def _report(policy, checks, configuration, observed_at) -> dict[str, Any]:
    statuses = {check["status"] for check in checks}
    status = "FAIL" if "FAIL" in statuses else "UNKNOWN" if "UNKNOWN" in statuses or not checks else "PASS"
    return {
        "schema_version": "mor26_environment_audit/1",
        "status": status,
        "scope": "environment_configuration_and_main_branch_baseline",
        "observed_at": observed_at or datetime.now(timezone.utc).isoformat(),
        "repository": policy["repository"] if policy else None,
        "policy_sha256": digest_json(policy) if policy else None,
        "configuration_digest": digest_json(configuration),
        "observed_environment": {"id": configuration.get("environment.id"), "name": configuration.get("environment.name")},
        "checks": checks,
        "configuration": configuration,
        "credential_scope_inventory": {"status": "UNKNOWN", "reason": "separate_administrative_receipt_required"},
        "shared_postgres_acceptance": {"status": "UNKNOWN", "reason": "not_executed"},
        "limitations": [
            "Branch metadata does not prove PR enforcement, administrator exceptions, force-push or deletion protection.",
            "Secret names and scopes require separate administrative permissions; no credential values are read.",
            "Configuration PASS does not prove that the native approval gate has been exercised.",
            "UI evidence is a separate dated receipt and cannot override UNKNOWN in this automated gate.",
        ],
    }


def audit(policy: dict[str, Any], client: ReadClient) -> dict[str, Any]:
    """Collect fresh metadata and preserve every independent read failure."""
    try:
        _validate_policy(policy)
    except PolicyError:
        return evaluate_policy(policy, {})
    prefix = f"/repos/{policy['repository']}"
    environment_path = prefix + "/environments/" + policy["environment"]["name"]
    snapshot: dict[str, Any] = {"errors": {}}
    for key, path in (("environment", environment_path), ("main_branch", prefix + "/branches/main")):
        try:
            snapshot[key] = client.get(path)
        except GitHubReadError as exc:
            snapshot["errors"][key] = exc.code
    try:
        snapshot["branch_policies"] = client.paginate(environment_path + "/deployment-branch-policies", "branch_policies")
    except GitHubReadError as exc:
        snapshot["errors"]["branch_policies"] = exc.code
    return evaluate_policy(policy, snapshot)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", default="config/mor26_environment_policy.json")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    try:
        policy = read_policy(args.policy)
        report = audit(policy, GitHubClient(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")))
    except PolicyError:
        report = evaluate_policy({}, {})
    try:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        print("[ERROR] MOR-26 environment audit: UNKNOWN (report_write_failed)")
        return EXIT_CODES["UNKNOWN"]
    print(f"[INFO] MOR-26 environment audit: {report['status']}")
    return EXIT_CODES[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
