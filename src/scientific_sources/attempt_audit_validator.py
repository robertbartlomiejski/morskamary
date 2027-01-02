"""Strict, fail-closed validation of sanitized physical-attempt audit artifacts."""
from __future__ import annotations

import json
import os
import re
from bisect import bisect_right
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any, List

from src.scientific_sources.attempt_budget import (
    AUDIT_SCHEMA_VERSION,
    OUTCOMES,
    PURPOSES,
    REFUSAL_GLOBAL,
    REFUSAL_PROVIDER,
    parse_budget,
    AttemptBudgetError,
)


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


_RESERVATION_FIELDS = {
    "attempt_id", "provider", "purpose", "status", "outcome", "http_status",
    "reserved_at_utc", "completed_at_utc", "global_count_after",
    "provider_count_after",
}
_REFUSAL_FIELDS = {
    "provider", "purpose", "stop_reason", "refused_at_utc",
    "global_count", "provider_count",
}
_ORIGIN_FIELDS = {"workflow_run_id", "run_attempt"}
_COUNTER_FIELDS = {
    "reserved_total", "remaining_global", "completed", "unresolved",
    "refused_total", "by_provider",
}
_PROVIDER_COUNTER_FIELDS = {"ceiling", "reserved", "refused", "outcomes"}
_CONTROL_FIELDS = {"logical_page_budget", "attempts_are_never_refunded"}
_PROVIDER_LABEL = re.compile(r"[a-z][a-z0-9_]{0,63}")
_RUN_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_LEGACY_AUDIT_SCHEMA_VERSION = "physical_attempt_audit/2"
# Fixed producer statement; a valid audit never claims empirical support.
_EVIDENCE_BOUNDARY = (
    "Operational acquisition-control audit only; contains no query text, "
    "URLs, headers, credentials or provider payloads and makes no "
    "empirical H1-H3 claim."
)
_UTC_TIMESTAMP = re.compile(
    r"(?P<seconds>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.(?P<fraction>[0-9]{1,6}))?(?:Z|\+00:00)"
)


def _exact_fields(row: Any, expected: set[str]) -> bool:
    return isinstance(row, dict) and set(row) == expected


def _plain_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _provider_label(value: Any) -> bool:
    return isinstance(value, str) and _PROVIDER_LABEL.fullmatch(value) is not None


def _execution_origin(row: dict[str, Any]) -> bool:
    """Validate stored origin without relabelling earlier runs as the audit run.

    Empty run identity and attempt zero may represent explicitly unknown legacy
    provenance. They do not claim that the current runner made the reservation.
    """
    run_id = row.get("workflow_run_id")
    return (
        isinstance(run_id, str)
        and (not run_id or _RUN_ID.fullmatch(run_id) is not None)
        and _count(row.get("run_attempt"))
    )


def _utc_timestamp(value: Any) -> bool:
    """Accept real UTC timestamps without arbitrary text or local-time ambiguity."""
    match = _UTC_TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return False
    # Python 3.10's parser requires millisecond/microsecond precision. Normalize
    # only already-admitted syntax; preserve the value by padding on the right.
    fraction = (match.group("fraction") or "").ljust(6, "0")
    normalized = f"{match.group('seconds')}.{fraction}+00:00"
    try:
        datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return True


def verify_audit_file(
    path: str | os.PathLike[str], *, allow_legacy: bool = False,
) -> List[str]:
    """Validate current audits; opt in explicitly to read-only historical v2 checks.

    Operational callers remain strict by default. Legacy validation retains the
    original row schema and does not invent per-execution provenance. Errors
    contain neither raw nor secret-bearing content.
    """
    try:
        raw = Path(path).read_bytes()
        text = raw.decode("utf-8", errors="strict")
        audit = json.loads(text)
    except (OSError, UnicodeError, ValueError):
        return ["audit missing, malformed UTF-8, or invalid JSON"]
    if not isinstance(audit, dict):
        return ["audit must be a JSON object"]
    errors: List[str] = []
    expected_keys = {
        "schema_version", "acquisition_id", "budget_id", "workflow_run_id",
        "run_attempt", "budget", "budget_sha256", "ledger_path", "counters",
        "stop_reasons", "status", "reservations", "refusals",
        "separate_controls", "evidence_boundary",
    }
    if set(audit) != expected_keys:
        errors.append("audit top-level keys mismatch")
    legacy = (
        allow_legacy
        and audit.get("schema_version") == _LEGACY_AUDIT_SCHEMA_VERSION
    )
    if audit.get("schema_version") != AUDIT_SCHEMA_VERSION and not legacy:
        errors.append("audit schema mismatch")
    if audit.get("evidence_boundary") != _EVIDENCE_BOUNDARY:
        errors.append("audit operational evidence boundary mismatch")
    forbidden = (
        "bearer ", "authorization:", "api_key", "apikey", "client_secret",
        "x-els-apikey", "password=", "token=", "/home/", "/tmp/",
        "/runner/", "/users/", "c:\\",
    )
    lowered = text.lower()
    if any(s in lowered for s in forbidden):
        errors.append("audit may contain credentials or absolute paths")
    try:
        budget = parse_budget(audit.get("budget"))
    except AttemptBudgetError:
        errors.append("audit budget is invalid")
        return errors
    if (
        audit.get("acquisition_id") != budget.acquisition_id
        or audit.get("budget_id") != budget.budget_id
        or audit.get("workflow_run_id") != budget.workflow_run_id
        or not _count(audit.get("run_attempt"))
        or audit.get("run_attempt") != budget.run_attempt
        or audit.get("budget_sha256") != budget.sha256()
    ):
        errors.append("audit identity or authorization digest mismatch")
    location = audit.get("ledger_path")
    if (
        not isinstance(location, str)
        or location.startswith(("/", "\\"))
        or bool(PureWindowsPath(location).drive)
        or ".." in location.replace("\\", "/").split("/")
    ):
        errors.append("audit ledger path is invalid")
    reservations = audit.get("reservations")
    refusals = audit.get("refusals")
    counters = audit.get("counters")
    if not isinstance(reservations, list) or not isinstance(refusals, list):
        errors.append("audit rows must be arrays")
        return errors
    if not isinstance(counters, dict) or not _exact_fields(counters, _COUNTER_FIELDS):
        errors.append("audit counters schema mismatch")
        return errors
    used_by_provider: dict[str, int] = {}
    reservation_positions: dict[str, list[int]] = {}
    outcomes_by_provider: dict[str, dict[str, int]] = {}
    seen_ids: set[str] = set()
    completed = 0
    origin_fields = set() if legacy else _ORIGIN_FIELDS
    for idx, row in enumerate(reservations, 1):
        if not _exact_fields(row, _RESERVATION_FIELDS | origin_fields):
            errors.append("audit reservation schema mismatch")
            continue
        provider = row.get("provider")
        purpose = row.get("purpose")
        status = row.get("status")
        attempt_id = row.get("attempt_id")
        if (
            not _provider_label(provider)
            or purpose not in PURPOSES
            or status not in ("reserved", "completed")
            or not _plain_text(attempt_id)
            or attempt_id != f"{budget.budget_id}:{idx:06d}"
            or attempt_id in seen_ids
            or (not legacy and not _execution_origin(row))
            or not _utc_timestamp(row.get("reserved_at_utc"))
            or (
                status == "completed"
                and not _utc_timestamp(row.get("completed_at_utc"))
            )
            or (
                status == "reserved"
                and (
                    row.get("completed_at_utc") is not None
                    or row.get("http_status") is not None
                )
            )
            or (
                row.get("http_status") is not None
                and (
                    not isinstance(row.get("http_status"), int)
                    or isinstance(row.get("http_status"), bool)
                )
            )
            or not _count(row.get("global_count_after"))
            or not _count(row.get("provider_count_after"))
        ):
            errors.append("audit reservation identity or status invalid")
            continue
        seen_ids.add(attempt_id)
        used_by_provider[provider] = used_by_provider.get(provider, 0) + 1
        reservation_positions.setdefault(provider, []).append(idx)
        if (
            row.get("global_count_after") != idx
            or row.get("provider_count_after") != used_by_provider[provider]
        ):
            errors.append("audit reservation sequence inconsistent")
        outcome = row.get("outcome")
        if status == "completed":
            completed += 1
            if not isinstance(outcome, str) or outcome not in OUTCOMES:
                errors.append("audit completed outcome invalid")
                continue
        elif outcome is not None:
            errors.append("audit unresolved reservation contains outcome")
            continue
        key = outcome or "unresolved"
        by_outcome = outcomes_by_provider.setdefault(provider, {})
        by_outcome[key] = by_outcome.get(key, 0) + 1
    if len(reservations) > budget.maximum_total_physical_attempts:
        errors.append("audit exceeds global ceiling")
    for provider, used in used_by_provider.items():
        ceiling = budget.provider_ceilings.get(provider)
        if ceiling is not None and used > ceiling:
            errors.append("audit exceeds provider ceiling")
    counted = (
        ("reserved_total", len(reservations)),
        ("remaining_global",
         budget.maximum_total_physical_attempts - len(reservations)),
        ("completed", completed),
        ("unresolved", len(reservations) - completed),
        ("refused_total", len(refusals)),
    )
    for name, expected in counted:
        if not _count(counters.get(name)) or counters[name] != expected:
            errors.append(f"audit counter {name} mismatch")
    stop_reasons: dict[str, int] = {}
    refused_by_provider: dict[str, int] = {}
    previous_global_count = 0
    for row in refusals:
        if not _exact_fields(row, _REFUSAL_FIELDS | origin_fields):
            errors.append("audit refusal schema mismatch")
            continue
        provider = row.get("provider")
        reason = row.get("stop_reason")
        if (
            not _provider_label(provider)
            or (not legacy and not _execution_origin(row))
            or row.get("purpose") not in PURPOSES
            or reason not in (REFUSAL_GLOBAL, REFUSAL_PROVIDER)
            or not _count(row.get("global_count"))
            or not _count(row.get("provider_count"))
            or not _utc_timestamp(row.get("refused_at_utc"))
        ):
            errors.append("audit refusal record invalid")
            continue
        global_count = row["global_count"]
        provider_count = row["provider_count"]
        if global_count < previous_global_count:
            errors.append("audit refusal global count goes backward")
        previous_global_count = global_count
        if (
            global_count > len(reservations)
            or provider_count > used_by_provider.get(provider, 0)
        ):
            errors.append("audit refusal counts exceed recorded reservation history")
        if provider_count > global_count:
            errors.append("audit refusal provider count exceeds global count")
        expected_provider_count = bisect_right(
            reservation_positions.get(provider, []), global_count
        )
        if provider_count != expected_provider_count:
            errors.append("audit refusal counts contradict reservation history")
        if (
            reason == REFUSAL_GLOBAL
            and global_count != budget.maximum_total_physical_attempts
        ):
            errors.append("audit global refusal does not show exhausted ceiling")
        if reason == REFUSAL_PROVIDER:
            ceiling = budget.provider_ceilings.get(provider)
            if ceiling is None or provider_count != ceiling:
                errors.append("audit provider refusal does not show exhausted ceiling")
            if global_count >= budget.maximum_total_physical_attempts:
                errors.append("audit provider refusal contradicts global exhaustion")
        stop_reasons[reason] = stop_reasons.get(reason, 0) + 1
        refused_by_provider[provider] = refused_by_provider.get(provider, 0) + 1
    if audit.get("stop_reasons") != stop_reasons:
        errors.append("audit stop reasons mismatch")
    if audit.get("status") != (
        "ceiling_reached" if refusals else "within_budget"
    ):
        errors.append("audit status mismatch")
    by_provider = counters.get("by_provider")
    if not isinstance(by_provider, dict):
        errors.append("audit provider counters missing")
    else:
        for provider, row in by_provider.items():
            if (
                not _exact_fields(row, _PROVIDER_COUNTER_FIELDS)
                or not _provider_label(provider)
                or (row.get("ceiling") is not None and not _count(row.get("ceiling")))
                or not _count(row.get("reserved"))
                or not _count(row.get("refused"))
                or not isinstance(row.get("outcomes"), dict)
                or any(
                    key not in set(OUTCOMES) | {"unresolved"}
                    or not _count(value)
                    for key, value in row.get("outcomes", {}).items()
                )
            ):
                errors.append("audit provider row invalid")
                continue
            if (
                row.get("ceiling") != budget.provider_ceilings.get(provider)
                or row.get("reserved") != used_by_provider.get(provider, 0)
                or row.get("refused") != refused_by_provider.get(provider, 0)
                or row.get("outcomes") != outcomes_by_provider.get(provider, {})
            ):
                errors.append("audit per-provider counters mismatch")
        required_providers = (
            set(budget.provider_ceilings) | set(used_by_provider) | set(refused_by_provider)
        )
        # Requested but unattempted providers may also appear with zero counters.
        if not required_providers.issubset(by_provider):
            errors.append("audit provider enumeration mismatch")
    controls = audit.get("separate_controls")
    if not isinstance(controls, dict) or not _exact_fields(controls, _CONTROL_FIELDS) or (
        controls.get("attempts_are_never_refunded") is not True
        or not _plain_text(controls.get("logical_page_budget"))
    ):
        errors.append("audit no-refund control missing")
    return errors
