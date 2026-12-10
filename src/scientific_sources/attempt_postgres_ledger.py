"""MOR-26: durable, pre-provisioned PostgreSQL physical-attempt ledger.

No provider traffic is performed here. An authorization must already exist in
the private PostgreSQL schema; this client cannot mint or enlarge a quota.
Different hosted runner VMs share one database and lock the same authorization
row before checking any attempt count. Secrets never enter errors or audits.
"""
from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.scientific_sources.attempt_budget import (
    LEDGER_SCHEMA_VERSION,
    OUTCOMES,
    PURPOSES,
    REFUSAL_GLOBAL,
    REFUSAL_PROVIDER,
    AttemptBudgetError,
    AttemptBudgetExhausted,
    BudgetConfigurationError,
    LedgerCorruptError,
    LedgerUnavailableError,
    PhysicalAttemptBudget,
    Reservation,
    _PROVIDER_RE,
    _utc_now,
    _valid_completion_metadata,
    _valid_execution_origin,
)


_CONNECTION_ERROR_MARKERS = {
    "tls_root_certificate": ("root certificate file", "could not load system root certificates"),
    "tls_verification": ("certificate verify failed", "does not match host name"),
    "pooler_tenant_or_role": ("tenant or user not found", "tenant not found"),
    "pooler_auth_query": ("eauthquery",),
    "authentication": ("password authentication failed", "no password supplied"),
    "dns": ("could not translate host name",),
    "network": (
        "connection timeout expired", "connection timed out", "connection refused", "network is unreachable",
    ),
    "startup_parameter": ("unsupported startup parameter", "unrecognized configuration parameter"),
}


def _connection_error_reason(error: Exception) -> str:
    """Classify libpq failures without exposing the message, host, or credentials."""
    message = str(error).casefold()
    for reason, markers in _CONNECTION_ERROR_MARKERS.items():
        if any(marker in message for marker in markers):
            return reason
    return "unknown"


class PostgresAttemptLedger:
    """Fail-closed pre-approved quota; PostgreSQL row lock serializes reservations."""

    def __init__(self, dsn: str, budget: PhysicalAttemptBudget) -> None:
        self._dsn = dsn
        self.budget = budget
        # A deliberate non-secret sentinel. Audit never logs database DSNs.
        self.path = Path("[shared-postgresql-ledger]")
        self._verified = False

    def _open(self) -> Any:
        if not self._dsn or not self._dsn.strip():
            raise LedgerUnavailableError("shared ledger credentials are missing")
        try:
            driver = importlib.import_module("psycopg")
            conn = driver.connect(
                self._dsn,
                connect_timeout=5,
                options="-c statement_timeout=10000 -c lock_timeout=5000",
            )
        except Exception as exc:
            raise LedgerUnavailableError(
                f"shared ledger connection unavailable: {type(exc).__name__}"
                f" reason={_connection_error_reason(exc)}"
            ) from None
        # A pooler may ignore startup options. These transaction-local utility
        # statements establish the bounds before any ledger query, without a
        # SELECT or commit that would prevent the caller's READ ONLY/isolation
        # setup or discard the local settings.
        reason = "statement_timeout_setup"
        try:
            conn.execute("SET LOCAL statement_timeout = '10s'").close()
            reason = "lock_timeout_setup"
            conn.execute("SET LOCAL lock_timeout = '5s'").close()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                reason = "timeout_setup_rollback"
            try:
                conn.close()
            except Exception:
                reason = "timeout_setup_close"
            raise LedgerUnavailableError(
                f"shared ledger transaction unavailable: reason={reason}"
            ) from None
        return conn

    @property
    def _key(self) -> tuple[str, str]:
        return (self.budget.acquisition_id, self.budget.budget_id)

    def _check_authorization(self, cur: Any, *, lock: bool = False) -> None:
        query = (
            "SELECT schema_version, budget_sha256,"
            " maximum_total_physical_attempts, provider_ceilings_json"
            " FROM mor26_private.authorizations"
            " WHERE acquisition_id=%s AND budget_id=%s"
        )
        if lock:
            query += " FOR UPDATE"
        cur.execute(query, self._key)
        row = cur.fetchone()
        if row is None:
            raise LedgerCorruptError("pre-approved shared authorization is missing")
        schema, sha256, maximum, ceilings = row
        if (
            schema != LEDGER_SCHEMA_VERSION
            or sha256 != self.budget.sha256()
            or maximum != self.budget.maximum_total_physical_attempts
            or ceilings != dict(self.budget.provider_ceilings)
        ):
            raise LedgerCorruptError("shared ledger authorization mismatch")

    def _validated_counts(self, cur: Any) -> tuple[int, Dict[str, int]]:
        cur.execute(
            "SELECT seq, provider, purpose, status, outcome,"
            " global_count_after, provider_count_after, http_status, reserved_at, completed_at,"
            " attempt_id, workflow_run_id, run_attempt"
            " FROM mor26_private.attempts"
            " WHERE acquisition_id=%s AND budget_id=%s ORDER BY seq",
            self._key,
        )
        rows = cur.fetchall()
        per_provider: Dict[str, int] = {}
        for index, row in enumerate(rows, 1):
            (seq, provider, purpose, status, outcome, global_count, provider_count,
             http_status, reserved_at, completed_at, attempt_id, workflow_run_id, run_attempt) = row
            if not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider):
                raise LedgerCorruptError("shared ledger provider label is invalid")
            per_provider[provider] = per_provider.get(provider, 0) + 1
            if (
                seq != index
                or global_count != index
                or provider_count != per_provider[provider]
                or purpose not in PURPOSES
                or attempt_id != f"{self.budget.budget_id}:{index:06d}"
                or not _valid_completion_metadata(status, outcome, http_status, reserved_at, completed_at)
                or not _valid_execution_origin(workflow_run_id, run_attempt)
            ):
                raise LedgerCorruptError("shared ledger attempt rows are inconsistent")
        if len(rows) > self.budget.maximum_total_physical_attempts:
            raise LedgerCorruptError("shared ledger exceeds global ceiling")
        for provider, used in per_provider.items():
            ceiling = self.budget.provider_ceilings.get(provider)
            if ceiling is not None and used > ceiling:
                raise LedgerCorruptError("shared ledger exceeds provider ceiling")
        cur.execute(
            "SELECT workflow_run_id, run_attempt FROM mor26_private.refusals"
            " WHERE acquisition_id=%s AND budget_id=%s",
            self._key,
        )
        if any(not _valid_execution_origin(*row) for row in cur.fetchall()):
            raise LedgerCorruptError("shared ledger refusal execution provenance is invalid")
        return len(rows), per_provider

    def initialize(self) -> None:
        """Verify a pre-provisioned quota; never create one implicitly."""
        self.verify()

    def verify(self) -> None:
        try:
            with self._open() as conn:
                with conn.cursor() as cur:
                    self._check_authorization(cur, lock=True)
                    self._validated_counts(cur)
        except AttemptBudgetError:
            raise
        except Exception as exc:
            raise LedgerUnavailableError(
                f"shared ledger verify unavailable: {type(exc).__name__}"
            ) from None
        self._verified = True

    def reserve(self, provider: str, purpose: str) -> Reservation:
        """Commit a counted reservation before returning control to HTTP transport."""
        if not _valid_execution_origin(self.budget.workflow_run_id, self.budget.run_attempt):
            raise BudgetConfigurationError("attempt execution provenance is invalid")
        if purpose not in PURPOSES:
            raise BudgetConfigurationError("unknown physical attempt purpose")
        if not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider):
            raise BudgetConfigurationError("attempt provider label is invalid")
        if not self._verified:
            self.verify()
        result: Optional[Reservation] = None
        refusal: Optional[tuple[str, int]] = None
        try:
            with self._open() as conn:
                with conn.cursor() as cur:
                    # This row is shared by runner A and B. Holding FOR UPDATE
                    # until transaction commit serializes the check-and-insert.
                    self._check_authorization(cur, lock=True)
                    total, per_provider = self._validated_counts(cur)
                    used = per_provider.get(provider, 0)
                    ceiling = self.budget.provider_ceilings.get(provider)
                    reason = None
                    if total >= self.budget.maximum_total_physical_attempts:
                        reason = REFUSAL_GLOBAL
                    elif ceiling is not None and used >= ceiling:
                        reason = REFUSAL_PROVIDER
                    if reason is not None:
                        cur.execute(
                            "INSERT INTO mor26_private.refusals"
                            " (acquisition_id,budget_id,provider,purpose,reason,"
                            " refused_at,global_count,provider_count,workflow_run_id,run_attempt)"
                            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (*self._key, provider, purpose, reason,
                             _utc_now(), total, used, self.budget.workflow_run_id, self.budget.run_attempt),
                        )
                        refusal = reason, total
                    else:
                        attempt_id = f"{self.budget.budget_id}:{total + 1:06d}"
                        cur.execute(
                            "INSERT INTO mor26_private.attempts"
                            " (acquisition_id,budget_id,seq,attempt_id,provider,"
                            " purpose,status,reserved_at,global_count_after,"
                            " provider_count_after,workflow_run_id,run_attempt)"
                            " VALUES (%s,%s,%s,%s,%s,%s,'reserved',%s,%s,%s,%s,%s)",
                            (*self._key, total + 1, attempt_id, provider, purpose,
                             _utc_now(), total + 1, used + 1,
                             self.budget.workflow_run_id, self.budget.run_attempt),
                        )
                        result = Reservation(
                            attempt_id, provider, purpose, total + 1, used + 1
                        )
        except AttemptBudgetError:
            raise
        except Exception as exc:
            raise LedgerUnavailableError(
                f"shared reservation unavailable: {type(exc).__name__}"
            ) from None
        if refusal is not None:
            reason, total = refusal
            raise AttemptBudgetExhausted(
                reason, provider,
                f"physical attempt refused for {provider}: {reason} "
                f"(global={total}/{self.budget.maximum_total_physical_attempts})",
            )
        if result is None:
            raise LedgerCorruptError("shared ledger returned no reservation")
        return result

    def complete(
        self, reservation: Reservation, outcome: str, http_status: Optional[int]
    ) -> None:
        """Outcome update never changes the reserved count."""
        if outcome not in OUTCOMES:
            outcome = "error"
        try:
            with self._open() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE mor26_private.attempts SET"
                        " status='completed',outcome=%s,http_status=%s,"
                        " completed_at=%s"
                        " WHERE acquisition_id=%s AND budget_id=%s"
                        " AND attempt_id=%s AND status='reserved'",
                        (outcome, http_status, _utc_now(), *self._key,
                         reservation.attempt_id),
                    )
                    if cur.rowcount != 1:
                        raise LedgerCorruptError(
                            "shared ledger completion target is missing"
                        )
        except AttemptBudgetError:
            raise
        except Exception as exc:
            raise LedgerUnavailableError(
                f"shared ledger completion unavailable: {type(exc).__name__}"
            ) from None

    def snapshot(self) -> Dict[str, List[Any]]:
        """Return one locked, repeatable-read audit snapshot."""
        try:
            with self._open() as conn:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    self._check_authorization(cur, lock=True)
                    self._validated_counts(cur)
                    cur.execute(
                        "SELECT attempt_id,provider,purpose,status,outcome,"
                        " http_status,reserved_at,completed_at,"
                        " global_count_after,provider_count_after,workflow_run_id,run_attempt"
                        " FROM mor26_private.attempts"
                        " WHERE acquisition_id=%s AND budget_id=%s ORDER BY seq",
                        self._key,
                    )
                    attempts = cur.fetchall()
                    cur.execute(
                        "SELECT provider,purpose,reason,refused_at,"
                        " global_count,provider_count,workflow_run_id,run_attempt"
                        " FROM mor26_private.refusals"
                        " WHERE acquisition_id=%s AND budget_id=%s ORDER BY id",
                        self._key,
                    )
                    refusals = cur.fetchall()
        except AttemptBudgetError:
            raise
        except Exception as exc:
            raise LedgerUnavailableError(
                f"shared ledger snapshot unavailable: {type(exc).__name__}"
            ) from None
        return {"attempts": attempts, "refusals": refusals}
