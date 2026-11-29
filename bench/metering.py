"""A transparent wrapper around an OpenAI-SDK-shaped client: usage, latency and purpose per call.

Both systems talk to the endpoint through it (the baseline directly, twotrack through
``OpenAICompatProvider(client=...)``), so tokens are counted the same way for both and the
product's provider code stays untouched. It can pin ``temperature``; ``bench.run`` does not use
that: each system sends its own (the baseline's ``temperature`` argument, twotrack's provider
``temperature`` setting), so ``--omit-temperature`` reaches the wire as the product sends it.

Usage comes from the endpoint's ``usage`` field. When an endpoint omits it (or the client is an
offline fake), tokens are approximated from characters and the record says ``estimated``.

Retries happen here, not in the SDK (whose own are off, ``max_retries=0``), so each one is on
the record: a call that fails with a 429, a 5xx, a timeout or a connection error is tried again
up to ``max_retries`` times, after the endpoint's ``retry-after`` or else an exponential
backoff. Its record keeps the attempts and the time they took apart from the last attempt's
latency, so a backoff never reads as a slow model.

Each reply's ``model`` (and ``system_fingerprint``, when the endpoint sends one) is recorded:
the model that answered, which an alias or a routing endpoint can make differ from the id asked
for.
"""

import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from types import SimpleNamespace
from typing import Any

from openai import APIConnectionError

from twotrack.core.agent_loop import AGENT_SYSTEM
from twotrack.core.graph.builder import CHAT_SYSTEM
from twotrack.core.workflow import UNDERSTAND_SYSTEM
from twotrack.providers.base import http_status_of
from twotrack.providers.openai_compat import NARRATE_SYSTEM, ROUTE_SYSTEM

from .baseline import BASELINE_SYSTEM

_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯]")  # same ranges as core.routing.text


def approx_tokens(text: str) -> int:
    """chars / 4 for non-CJK text plus one token per CJK character (no tokenizer needed)."""
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    return math.ceil((len(text) - cjk) / 4) + cjk


def request_text(kwargs: dict[str, Any]) -> str:
    """Everything a chat-completions request sends that costs prompt tokens."""
    parts = {"messages": kwargs.get("messages"), "tools": kwargs.get("tools"),
             "response_format": kwargs.get("response_format")}
    return json.dumps({k: v for k, v in parts.items() if v}, ensure_ascii=False, default=str)


def reply_text(reply: Any) -> tuple[str, int]:
    """(content plus tool-call arguments, number of tool calls) of a completion."""
    try:
        message = reply.choices[0].message
    except (AttributeError, IndexError, TypeError):
        return "", 0
    calls = list(getattr(message, "tool_calls", None) or [])
    pieces = [getattr(message, "content", None) or ""]
    for call in calls:
        function = getattr(call, "function", None)
        pieces += [getattr(function, "name", "") or "", getattr(function, "arguments", "") or ""]
    return "".join(pieces), len(calls)


def _prefix(template: str) -> str:
    return template.split("{", 1)[0][:60]


_PURPOSES = ((ROUTE_SYSTEM, "route", True), (NARRATE_SYSTEM, "narrate", True),
             (_prefix(CHAT_SYSTEM), "chat", False), (_prefix(AGENT_SYSTEM), "agent", False),
             (_prefix(UNDERSTAND_SYSTEM), "understand", False),
             (_prefix(BASELINE_SYSTEM), "baseline", False))


def purpose_of(kwargs: dict[str, Any]) -> str:
    messages = kwargs.get("messages") or []
    system = messages[0].get("content", "") if messages and isinstance(messages[0], dict) else ""
    for text, name, exact in _PURPOSES:
        if (system == text) if exact else system.startswith(text):
            return name
    return "other"


RETRY_BACKOFF_S = 1.0  # the wait before the first retry; it doubles for each one after it
MAX_RETRY_WAIT_S = 60.0  # longest wait, a longer retry-after included: no stall for minutes


def retryable(exc: BaseException) -> bool:
    """A failure that another attempt can fix: HTTP 429 or 5xx, a timeout, a lost connection.
    Any other (400, 401, 403, 404, ...) fails the same way again, so it is not retried."""
    status = http_status_of(exc)
    if status is not None:
        return status == 429 or status >= 500
    return isinstance(exc, APIConnectionError)  # the SDK's APITimeoutError is one too


def retry_after(exc: BaseException) -> float | None:
    """Seconds the endpoint asked to wait: ``retry-after-ms``, else ``retry-after`` in seconds.
    The HTTP-date form of ``retry-after`` is not read; the backoff applies then."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    for name, per_second in (("retry-after-ms", 1000), ("retry-after", 1)):
        try:
            seconds = float(headers[name]) / per_second
        except (KeyError, ValueError):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def retry_wait(exc: BaseException, retry: int) -> float:
    """Seconds before retry number ``retry`` (1, 2, ...)."""
    asked = retry_after(exc)
    backoff = RETRY_BACKOFF_S * 2 ** (retry - 1)
    return min(asked if asked is not None else backoff, MAX_RETRY_WAIT_S)


@dataclass
class CallRecord:
    purpose: str
    ok: bool
    latency_ms: float  # the last attempt only
    prompt_tokens: int | None
    completion_tokens: int | None
    estimated: bool
    prompt_chars: int
    completion_chars: int
    tool_calls: int = 0
    error: str | None = None  # exception type name only: messages may echo request details
    attempts: int = 1
    retry_ms: float = 0.0  # the attempts before the last one and the waits between them
    model: str | None = None  # as the reply names it
    system_fingerprint: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class MeteredClient:
    """``pin_temperature`` overrides every request's temperature; None leaves requests as sent.
    ``sleep`` and ``clock`` are seams for tests (a clock in seconds, like ``perf_counter``)."""

    def __init__(self, inner: Any, *, pin_temperature: float | None = 0.0, max_retries: int = 0,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.perf_counter) -> None:
        self.inner = inner
        self.pin_temperature = pin_temperature
        self.max_retries = max_retries
        self.sleep, self.clock = sleep, clock
        self.records: list[CallRecord] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        if self.pin_temperature is not None:
            kwargs["temperature"] = self.pin_temperature
        request = request_text(kwargs)
        purpose = purpose_of(kwargs)
        attempts = 1
        first = started = self.clock()
        while True:
            try:
                reply = self.inner.chat.completions.create(**kwargs)
            except Exception as exc:  # retry wrapper: the last failure is re-raised as it is
                if attempts > self.max_retries or not retryable(exc):
                    self.records.append(CallRecord(
                        purpose=purpose, ok=False, latency_ms=self._ms_since(started),
                        prompt_tokens=None, completion_tokens=None, estimated=True,
                        prompt_chars=len(request), completion_chars=0,
                        error=type(exc).__name__, attempts=attempts,
                        retry_ms=_ms(started - first)))
                    raise
                self.sleep(retry_wait(exc, attempts))
                attempts += 1
                started = self.clock()
            else:
                break
        text, calls = reply_text(reply)
        usage = getattr(reply, "usage", None)
        prompt = getattr(usage, "prompt_tokens", None)
        completion = getattr(usage, "completion_tokens", None)
        estimated = bool(getattr(usage, "estimated", False)) or prompt is None
        self.records.append(CallRecord(
            purpose=purpose, ok=True, latency_ms=self._ms_since(started),
            prompt_tokens=int(prompt) if prompt is not None else approx_tokens(request),
            completion_tokens=int(completion) if completion is not None
            else approx_tokens(text),
            estimated=estimated, prompt_chars=len(request), completion_chars=len(text),
            tool_calls=calls, attempts=attempts, retry_ms=_ms(started - first),
            model=getattr(reply, "model", None),
            system_fingerprint=getattr(reply, "system_fingerprint", None)))
        return reply

    def _ms_since(self, started: float) -> float:
        return _ms(self.clock() - started)

    def take(self) -> list[CallRecord]:
        """Records since the last call to take (one question's worth)."""
        out, self.records = self.records, []
        return out


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)
