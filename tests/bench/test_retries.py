"""Bounded retries: only what another attempt can fix (429, 5xx, a timeout, a lost connection),
each on its call's record and counted once in the run, never read as model latency. A call that
recovers does not degrade the run; one that runs out of retries still does.

Every client is offline, and so is time: a test clock moves only when a request is made or the
harness waits, and the harness's sleep is the clock's own, so nothing really sleeps."""

from types import SimpleNamespace

import httpx
import openai
import pytest
from bench.fake_llm import MockEquivalentClient, ScriptedLLM
from bench.metering import purpose_of, retry_wait
from bench.report import render
from bench.run import RunConfig, config_from_args, parse_args, run_benchmark

LIMIT = 2
TICK = 0.5  # seconds each request takes on the test clock
REQUEST = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
SDK_ERRORS = {400: openai.BadRequestError, 401: openai.AuthenticationError,
              403: openai.PermissionDeniedError, 404: openai.NotFoundError,
              429: openai.RateLimitError}


def http_error(status, **headers):
    """The SDK's own exception for an HTTP status, as its client raises it."""
    response = httpx.Response(status, headers=headers, request=REQUEST)
    return SDK_ERRORS.get(status, openai.InternalServerError)(
        f"HTTP {status}", response=response, body=None)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.waits: list[float] = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


class Flaky:
    """An offline client: its calls of one purpose raise ``errors`` in turn while any are left,
    then it answers as ``inner`` does. Each request takes ``TICK`` on the clock."""

    def __init__(self, inner, clock, *, purpose, errors):
        self.inner, self.clock, self.purpose = inner, clock, purpose
        self.errors = list(errors)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def bind(self, item):
        if hasattr(self.inner, "bind"):
            self.inner.bind(item)

    def create(self, **kwargs):
        self.clock.now += TICK
        if purpose_of(kwargs) == self.purpose and self.errors:
            raise self.errors.pop(0)
        return self.inner.create(**kwargs)


def run_offline(errors, *, system="A", purpose="baseline", **settings):
    clock = Clock()
    inner = ScriptedLLM() if system == "A" else MockEquivalentClient()
    client = Flaky(inner, clock, purpose=purpose, errors=errors)
    results = run_benchmark(RunConfig(
        provider="openai_compat", model="offline-test", systems=(system,), limit=LIMIT,
        client_factory=lambda name: client, sleep=clock.sleep, clock=clock, **settings))
    return results, clock


def first_call(results, view="A"):
    record = next(r for r in results["records"] if r["view"] == view)
    return record, record["calls"][0]


def test_a_rate_limited_call_waits_as_asked_and_does_not_degrade_the_run():
    results, clock = run_offline([http_error(429, **{"retry-after": "2"})])
    record, call = first_call(results)
    assert clock.waits == [2.0]  # the endpoint's retry-after, not the backoff
    assert call["ok"] and call["attempts"] == 2 and call["error"] is None
    assert call["latency_ms"] == TICK * 1000  # the attempt that answered
    assert call["retry_ms"] == (TICK + 2.0) * 1000  # the failed attempt and the wait
    # the question's latency is its calls' last attempts (tools take no time on this clock):
    # neither the wait nor the failed attempt is in it
    assert record["latency_ms"] == sum(c["latency_ms"] for c in record["calls"])
    meta = results["meta"]
    assert meta["degraded"] is False and meta["failed_calls"] == 0
    assert "model_errors" not in record
    assert meta["retries"] == {"retries": 1, "retried_calls": 1, "recovered_calls": 1,
                               "question_runs": 1}
    text = render(results)
    assert "- Retries: 1 on 1 call(s) in 1 question run(s) (at most 3 per call); 1 of those " \
           "calls then succeeded" in text
    assert "DEGRADED" not in text


def test_twotrack_calls_are_retried_the_same_way_and_counted_once():
    results, clock = run_offline([http_error(503)], system="B", purpose="route")
    seen, call = first_call(results, "B_seen")
    text_view, same = first_call(results, "B_text")
    assert call == same and call["purpose"] == "route" and call["attempts"] == 2
    assert clock.waits == [1.0]  # no retry-after: the backoff
    assert seen["detail"]["answer_source"] == text_view["detail"]["answer_source"]
    assert seen["latency_ms"] == sum(c["latency_ms"] for c in seen["calls"])
    meta = results["meta"]
    assert meta["degraded"] is False
    assert meta["retries"]["retried_calls"] == 1  # two views carry it, the run counts it once


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_a_client_error_is_not_retried(status):
    results, clock = run_offline([http_error(status)])
    record, call = first_call(results)
    assert call["attempts"] == 1 and not call["ok"] and clock.waits == []
    assert record["model_errors"] == [{"call": "baseline", "error": type(http_error(status))
                                       .__name__, "http_status": status}]
    meta = results["meta"]
    assert meta["degraded"] is True and meta["failed_calls"] == 1
    assert meta["retries"]["retries"] == 0


@pytest.mark.parametrize("error", [
    http_error(429), http_error(500), http_error(503), http_error(529),
    openai.APITimeoutError(request=REQUEST), openai.APIConnectionError(request=REQUEST),
], ids=["429", "500", "503", "529", "timeout", "connection"])
def test_what_another_attempt_can_fix_is_retried(error):
    results, _ = run_offline([error])
    _, call = first_call(results)
    assert call["ok"] and call["attempts"] == 2
    assert results["meta"]["degraded"] is False


def test_a_call_that_keeps_failing_gets_its_retries_then_degrades_the_run():
    results, clock = run_offline([http_error(503)] * 10)
    record, call = first_call(results)
    assert call["attempts"] == 4 and not call["ok"]  # one try and three retries
    assert clock.waits[:3] == [1.0, 2.0, 4.0]  # exponential backoff
    assert record["error"] == "InternalServerError"
    meta = results["meta"]
    # every question's first call ran out (2 x 4 attempts): each counts once as failed
    assert meta["degraded"] is True and meta["failed_calls"] == LIMIT
    assert meta["failed_call_kinds"] == [{"system": "A", "call": "baseline",
                                          "error": "InternalServerError", "http_status": 503,
                                          "count": LIMIT}]
    assert meta["retries"] == {"retries": 3 * LIMIT, "retried_calls": LIMIT,
                               "recovered_calls": 0, "question_runs": LIMIT}
    assert "**DEGRADED RUN.**" in render(results)


@pytest.mark.parametrize("max_retries", [0, 1])
def test_max_retries_sets_the_limit(max_retries):
    results, clock = run_offline([http_error(503)] * 10, max_retries=max_retries)
    _, call = first_call(results)
    assert call["attempts"] == 1 + max_retries
    assert clock.waits == [1.0] * max_retries * LIMIT
    assert results["meta"]["settings"]["max_retries"] == max_retries


def test_the_wait_follows_retry_after_within_a_minute_else_doubles():
    assert [retry_wait(http_error(503), n) for n in (1, 2, 3)] == [1.0, 2.0, 4.0]
    assert retry_wait(http_error(429, **{"retry-after": "7"}), 3) == 7.0
    assert retry_wait(http_error(429, **{"retry-after-ms": "1500"}), 1) == 1.5
    assert retry_wait(http_error(429, **{"retry-after": "600"}), 1) == 60.0
    # the HTTP-date form is not read: the backoff applies
    assert retry_wait(http_error(429, **{"retry-after": "Sun, 29 Nov 2026 12:00:00 GMT"}),
                      2) == 2.0


def test_the_flag_sets_max_retries():
    assert config_from_args(parse_args([])).max_retries == 3
    assert config_from_args(parse_args(["--max-retries", "5"])).max_retries == 5
