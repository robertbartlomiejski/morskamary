"""Physical-attempt outcomes follow body consumption, using only fake HTTP."""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from scripts import check_research_api_health as health
from src.scientific_sources import attempt_budget as ab


class _Response(io.BytesIO):
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self):
        super().__init__(b"ab\ncd\n")
        self.calls = []
        self.failures = {}
        self.exit_exception = None
        self.suppress = False

    def _call(self, method):
        self.calls.append(method)
        if method in self.failures:
            raise self.failures[method]

    def getcode(self):
        return self.status

    def geturl(self):
        return "https://example.invalid/fixture"

    def info(self):
        return self.headers

    def read(self, size=-1):
        self._call("read")
        return io.BytesIO.read(self, -1 if size is None else size)

    def read1(self, size=-1):
        self._call("read1")
        # A short read1 is one available chunk, not proof of EOF.
        return io.BytesIO.read(self, 2 if size < 0 else min(size, 2))

    def readinto(self, buffer):
        self._call("readinto")
        return io.BytesIO.readinto(self, buffer)

    def readinto1(self, buffer):
        self._call("readinto1")
        return io.BytesIO.readinto(self, buffer)

    def readline(self, size=-1):
        self._call("readline")
        return io.BytesIO.readline(self, size)

    def readlines(self, hint=-1):
        self._call("readlines")
        return io.BytesIO.readlines(self, hint)

    def readall(self):
        self._call("readall")
        return io.BytesIO.read(self)

    def peek(self, size=0):
        self._call("peek")
        return self.getvalue()[self.tell():self.tell() + 2]

    def __iter__(self):
        self._call("iter")
        return self

    def __next__(self):
        self._call("next")
        line = io.BytesIO.readline(self)
        if not line:
            raise StopIteration
        return line

    def __enter__(self):
        self._call("enter")
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.exit_exception = exc
        self._call("exit")
        self.close()
        return self.suppress

    def close(self):
        self._call("close")
        return io.BytesIO.close(self)


class _Harness:
    def __init__(self, raw, governor):
        self.raw = raw
        self.governor = governor
        self.dispatches = 0
        self.completions = []

    def open(self):
        return ab.governed_urlopen(
            "https://example.invalid/fixture", timeout=1, provider="crossref"
        )

    def assert_pending(self):
        attempts = self.governor.ledger.snapshot()["attempts"]
        assert len(attempts) == 1
        assert attempts[0][3:6] == ("reserved", None, None)
        assert self.completions == []

    def assert_completed(self, outcome, status=200):
        attempts = self.governor.ledger.snapshot()["attempts"]
        assert len(attempts) == 1
        assert attempts[0][3:6] == ("completed", outcome, status)
        assert [(row[0], row[1]) for row in self.completions] == [(outcome, status)]
        assert self.dispatches == 1
        with pytest.raises(ab.AttemptBudgetExhausted):
            self.open()
        assert self.dispatches == 1


@pytest.fixture
def harness(tmp_path, monkeypatch):
    budget = ab.parse_budget({
        "schema_version": "physical_attempt_budget/2",
        "acquisition_id": "body-fixture",
        "budget_id": "body-quota",
        "plan_sha256": "a" * 64,
        "workflow_run_id": "body-run",
        "run_attempt": 1,
        "maximum_total_physical_attempts": 1,
        "provider_ceilings": {"crossref": 1},
    })
    budget_file = tmp_path / "budget.json"
    budget_file.write_text(json.dumps(budget.to_dict()), encoding="utf-8")
    ledger_path = tmp_path / "ledger.sqlite"
    ab.AttemptLedger(ledger_path, budget).initialize()
    monkeypatch.setenv(ab.ENV_BUDGET_FILE, str(budget_file))
    monkeypatch.setenv(ab.ENV_LEDGER_PATH, str(ledger_path))
    monkeypatch.setenv(ab.ENV_LEDGER_BACKEND, "sqlite")
    monkeypatch.delenv(ab.ENV_RUN_ID, raising=False)
    ab.reset_governor_cache()
    h = _Harness(_Response(), ab.require_governor())
    original_complete = h.governor.ledger.complete

    def complete(reservation, outcome, status):
        h.completions.append((outcome, status, h.raw.closed))
        original_complete(reservation, outcome, status)

    def dispatch(request, *, timeout):
        # A real durable reservation exists before even the fake transport.
        h.assert_pending()
        h.dispatches += 1
        assert timeout == 1
        return h.raw

    monkeypatch.setattr(h.governor.ledger, "complete", complete)
    monkeypatch.setattr(ab, "_dispatch_request", dispatch)
    yield h
    h.raw.failures.clear()
    io.BytesIO.close(h.raw)
    ab.reset_governor_cache()


def test_headers_reserve_eagerly_without_prefetch_or_success(harness):
    response = harness.open()
    assert harness.dispatches == 1
    assert harness.raw.calls == []
    assert response.status == response.getcode() == 200
    assert response.headers is response.info() is harness.raw.headers
    assert response.geturl() == "https://example.invalid/fixture"
    harness.assert_pending()
    with pytest.raises(ab.AttemptBudgetExhausted):
        harness.open()
    assert harness.dispatches == 1
    assert harness.raw.calls == []


@pytest.mark.parametrize("use_context", [False, True], ids=["direct", "context"])
@pytest.mark.parametrize("args", [(), (None,), (-1,)], ids=["default", "none", "negative"])
def test_complete_read_finalizes_once(harness, use_context, args):
    response = harness.open()
    if use_context:
        with response as entered:
            assert entered.read(*args) == b"ab\ncd\n"
    else:
        assert response.read(*args) == b"ab\ncd\n"
    response.close()
    harness.assert_completed("success")


_PARTIAL_READS = [
    pytest.param(lambda r: r.read(1), id="read-partial"),
    pytest.param(lambda r: r.read(0), id="read-zero"),
    pytest.param(lambda r: r.read(size=0), id="read-keyword-zero"),
    pytest.param(lambda r: r.read1(), id="read1-default-chunk"),
    pytest.param(lambda r: r.read1(100), id="read1-short-chunk"),
    pytest.param(lambda r: r.read1(0), id="read1-zero"),
    pytest.param(lambda r: r.readline(), id="readline-single-line"),
    pytest.param(lambda r: r.readline(100), id="readline-short-line"),
    pytest.param(lambda r: r.readline(0), id="readline-zero"),
    pytest.param(lambda r: r.readinto(bytearray(2)), id="readinto-partial"),
    pytest.param(lambda r: r.readinto(bytearray()), id="readinto-empty-buffer"),
    pytest.param(lambda r: r.readinto1(bytearray(2)), id="readinto1-partial"),
    pytest.param(lambda r: r.readinto1(bytearray()), id="readinto1-empty-buffer"),
    pytest.param(lambda r: r.readlines(1), id="readlines-hint"),
    pytest.param(lambda r: r.peek(), id="peek"),
    pytest.param(lambda r: next(r), id="next-line"),
]


@pytest.mark.parametrize("first_read", _PARTIAL_READS)
def test_partial_or_zero_read_then_timeout_never_records_success(harness, first_read):
    response = harness.open()
    first_read(response)
    harness.assert_pending()
    error = TimeoutError("fixture body timeout")
    harness.raw.failures["read"] = error
    with pytest.raises(TimeoutError) as caught:
        response.read()
    assert caught.value is error
    response.close()
    harness.assert_completed("timeout")


@pytest.mark.parametrize("read_chunk", [
    pytest.param(lambda r: r.read(100), id="read"),
    pytest.param(lambda r: r.read1(100), id="read1"),
    pytest.param(lambda r: r.readline(), id="readline"),
    pytest.param(lambda r: r.readinto(bytearray(100)), id="readinto"),
    pytest.param(lambda r: r.readinto1(bytearray(100)), id="readinto1"),
    pytest.param(lambda r: r.readlines(1), id="readlines"),
])
def test_observed_eof_finalizes_bounded_reads(harness, read_chunk):
    response = harness.open()
    while harness.raw.tell() < len(harness.raw.getvalue()):
        read_chunk(response)
        harness.assert_pending()
    assert not read_chunk(response)
    response.close()
    harness.assert_completed("success")


@pytest.mark.parametrize("read_all", [
    pytest.param(lambda r: list(r), id="iteration"),
    pytest.param(lambda r: r.readlines(), id="readlines-default"),
    pytest.param(lambda r: r.readlines(0), id="readlines-zero-hint"),
    pytest.param(lambda r: r.readlines(-1), id="readlines-negative-hint"),
    pytest.param(lambda r: r.readall(), id="readall"),
])
def test_complete_stream_consumption_finalizes_once(harness, read_all):
    response = harness.open()
    read_all(response)
    response.close()
    harness.assert_completed("success")


@pytest.mark.parametrize("method, read", [
    pytest.param("read", lambda r: r.read(), id="read"),
    pytest.param("read1", lambda r: r.read1(), id="read1"),
    pytest.param("readinto", lambda r: r.readinto(bytearray(2)), id="readinto"),
    pytest.param("readinto1", lambda r: r.readinto1(bytearray(2)), id="readinto1"),
    pytest.param("readline", lambda r: r.readline(), id="readline"),
    pytest.param("readlines", lambda r: r.readlines(), id="readlines"),
    pytest.param("readall", lambda r: r.readall(), id="readall"),
    pytest.param("peek", lambda r: r.peek(), id="peek"),
    pytest.param("iter", lambda r: iter(r), id="iter"),
    pytest.param("next", lambda r: next(r), id="next"),
])
def test_each_stream_failure_is_terminal(harness, method, read):
    response = harness.open()
    failure = TimeoutError("fixture stream timeout")
    harness.raw.failures[method] = failure
    with pytest.raises(TimeoutError) as caught:
        read(response)
    assert caught.value is failure
    response.close()
    harness.assert_completed("timeout")


@pytest.mark.parametrize("error, outcome, status", [
    pytest.param(TimeoutError(), "timeout", 200, id="timeout"),
    pytest.param(urllib.error.URLError(TimeoutError()), "timeout", 200, id="url-timeout"),
    pytest.param(urllib.error.URLError(OSError()), "network_error", 200, id="network-error"),
    pytest.param(RuntimeError(), "error", 200, id="error"),
    pytest.param(KeyboardInterrupt(), "aborted", 200, id="keyboard-interrupt"),
    pytest.param(SystemExit(2), "aborted", 200, id="system-exit"),
    pytest.param(BaseException(), "aborted", 200, id="base-exception"),
    pytest.param(
        urllib.error.HTTPError("https://example.invalid", 429, "fixture", {}, None),
        "rate_limited", 429, id="http-error-status",
    ),
])
@pytest.mark.parametrize("source", ["body", "context"])
def test_exception_classification_preserves_exception_and_known_status(harness, error, outcome, status, source):
    response = harness.open()
    with pytest.raises(type(error)) as caught:
        with response:
            if source == "body":
                harness.raw.failures["read"] = error
                response.read()
            else:
                raise error
    assert caught.value is error
    assert harness.raw.exit_exception is error
    harness.assert_completed(outcome, status)


@pytest.mark.parametrize("cleanup", ["close", "exit"])
def test_status_only_success_occurs_after_normal_cleanup(harness, cleanup):
    response = harness.open()
    if cleanup == "close":
        response.close()
    else:
        with response:
            assert response.status == 200
    assert not set(harness.raw.calls) & {"read", "read1", "readinto", "next"}
    assert harness.completions == [("success", 200, True)]
    harness.assert_completed("success")


@pytest.mark.parametrize("cleanup", ["close", "exit"])
def test_cleanup_failure_before_completion_is_not_success(harness, cleanup):
    response = harness.open()
    failure = TimeoutError("fixture cleanup timeout")
    harness.raw.failures[cleanup] = failure
    with pytest.raises(TimeoutError) as caught:
        if cleanup == "close":
            response.close()
        else:
            with response:
                pass
    assert caught.value is failure
    harness.assert_completed("timeout")


def test_body_failure_wins_over_later_cleanup_failure(harness):
    response = harness.open()
    body_failure = TimeoutError("fixture body timeout")
    cleanup_failure = OSError("fixture cleanup failure")
    harness.raw.failures.update(read=body_failure, close=cleanup_failure)
    with pytest.raises(OSError) as caught:
        with response:
            response.read()
    assert caught.value is cleanup_failure
    assert harness.raw.exit_exception is body_failure
    harness.assert_completed("timeout")


@pytest.mark.parametrize("source", ["consumer", "cleanup"])
def test_successful_full_body_is_not_rewritten_by_later_failure(harness, source):
    response = harness.open()
    with pytest.raises(TimeoutError):
        with response:
            assert response.read() == b"ab\ncd\n"
            if source == "consumer":
                raise TimeoutError("fixture consumer failure")
            harness.raw.failures["close"] = TimeoutError("fixture cleanup failure")
    harness.assert_completed("success")


def test_enter_failure_finalizes_once(harness):
    response = harness.open()
    harness.raw.failures["enter"] = TimeoutError("fixture enter failure")
    with pytest.raises(TimeoutError):
        with response:
            pytest.fail("failed enter must not execute the body")
    response.close()
    harness.assert_completed("timeout")


def test_context_suppression_does_not_erase_attempt_failure(harness):
    response = harness.open()
    harness.raw.suppress = True
    with response:
        raise TimeoutError("fixture suppressed timeout")
    harness.assert_completed("timeout")


def test_failed_completion_remains_reserved_without_retry_or_refund(harness, monkeypatch):
    response = harness.open()

    def unavailable(reservation, outcome, status):
        harness.completions.append((outcome, status, harness.raw.closed))
        raise ab.LedgerUnavailableError("fixture completion unavailable")

    monkeypatch.setattr(harness.governor.ledger, "complete", unavailable)
    with response:
        assert response.read() == b"ab\ncd\n"
    response.close()
    attempts = harness.governor.ledger.snapshot()["attempts"]
    assert len(attempts) == 1
    assert attempts[0][3:6] == ("reserved", None, None)
    assert len(harness.completions) == 1
    with pytest.raises(ab.AttemptBudgetExhausted):
        harness.open()
    assert harness.dispatches == 1


def test_actual_status_only_health_probe_finishes_without_body_read(harness, monkeypatch):
    monkeypatch.setattr(health, "_REQUEST_TIMEOUT_SECONDS", 1)
    with ab.attempt_context(provider="crossref"):
        result = health._request("https://example.invalid/fixture", {})
    assert result.status == "ok"
    assert result.http_status == 200
    assert not set(harness.raw.calls) & {"read", "read1", "readinto", "next"}
    assert harness.completions == [("success", 200, True)]
    harness.assert_completed("success")
