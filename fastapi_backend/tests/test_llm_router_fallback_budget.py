"""A slow or rate-limited primary must leave time for the fallback.

The router's total deadline is shared by every target. Before targets kept a
share of it for each other, a primary that hung for its whole per-request
timeout (360 s, three attempts per mode) or answered 429 with a long
``Retry-After`` used the 900 s deadline up — or raised ``LLMDeadlineError`` on
the retry delay — so the configured fallback was never called and the
assessment failed while a working model sat unused.
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from app.llm.base import (
    ChatRequest,
    ChatResponse,
    LLMDeadlineError,
    LLMProvider,
    LLMTransportError,
    RequestMode,
)
from app.llm.router import LLMRouter
from app.llm.routing import LLMTarget, RetryPolicy, RoutingConfig
from app.llm.runtime import request_defaults_from_env

from tests.test_llm_router import ScriptedProvider

ANSWER = '{"ok": true, "pad": "................................"}'


@dataclass
class Clock:
    now: float = 0.0

    def read(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Hanging(ScriptedProvider):
    """Every call takes its whole per-request timeout and then times out."""

    def __init__(self, name: str, clock: Clock) -> None:
        super().__init__(name, [])
        self.clock = clock
        self.timeouts: list[float] = []

    def complete(self, request: ChatRequest, model: str, mode: RequestMode) -> ChatResponse:
        self.calls.append((model, mode.value))
        self.timeouts.append(request.timeout_seconds)
        self.clock.sleep(request.timeout_seconds)
        raise LLMTransportError("Read timed out", provider_id=self.descriptor.id, model=model)


class QuotaExhausted(ScriptedProvider):
    def __init__(self, name: str, clock: Clock, retry_after: float = 3600) -> None:
        super().__init__(name, [])
        self.clock = clock
        self.retry_after = retry_after

    def complete(self, request: ChatRequest, model: str, mode: RequestMode) -> ChatResponse:
        self.calls.append((model, mode.value))
        self.clock.sleep(1)
        raise LLMTransportError(
            "429 quota exceeded", provider_id=self.descriptor.id, model=model,
            retry_after_seconds=self.retry_after,
        )


class Timed(ScriptedProvider):
    def __init__(self, name: str, clock: Clock, script: list[object]) -> None:
        super().__init__(name, script)
        self.clock = clock
        self.timeouts: list[float] = []

    def complete(self, request: ChatRequest, model: str, mode: RequestMode) -> ChatResponse:
        self.timeouts.append(request.timeout_seconds)
        self.clock.sleep(1)
        return super().complete(request, model, mode)


def _router(providers: dict[str, LLMProvider], clock: Clock, retry: RetryPolicy | None = None) -> LLMRouter:
    names = list(providers)
    return LLMRouter(
        providers,
        RoutingConfig(
            primary=LLMTarget(names[0], "m"),
            fallbacks=tuple(LLMTarget(name, "m") for name in names[1:]),
            **({"retry": retry} if retry else {}),
        ),
        clock=clock.read, sleep=clock.sleep,
    )


def test_hanging_primary_leaves_time_for_the_fallback() -> None:
    clock = Clock()
    primary = Hanging("primary", clock)
    fallback = Timed("fallback", clock, [ANSWER])
    request = request_defaults_from_env({})  # the scorers' defaults: 360 s per call, 900 s total

    response = _router({"primary": primary, "fallback": fallback}, clock).complete(request)

    assert response.provider_id == "fallback"
    # The fallback was given a full per-request timeout, not the scraps.
    assert fallback.timeouts == [request.timeout_seconds]
    assert clock.now <= request.deadline_seconds()
    # The primary still got its first full attempt.
    assert primary.timeouts[0] == request.timeout_seconds


def test_retry_after_longer_than_the_targets_share_moves_on_to_the_fallback() -> None:
    clock = Clock()
    primary = QuotaExhausted("primary", clock)
    fallback = Timed("fallback", clock, [ANSWER])

    response = _router({"primary": primary, "fallback": fallback}, clock).complete(
        request_defaults_from_env({})
    )

    assert response.provider_id == "fallback"
    assert len(primary.calls) == 1  # no hour-long sleep, no second call
    assert clock.now == 2


def test_every_untried_target_keeps_a_share() -> None:
    clock = Clock()
    first = Hanging("first", clock)
    second = Hanging("second", clock)
    third = Timed("third", clock, [ANSWER])
    request = ChatRequest(messages=[], timeout_seconds=360, total_timeout_seconds=900)

    response = _router({"first": first, "second": second, "third": third}, clock).complete(request)

    assert response.provider_id == "third"
    assert third.timeouts and third.timeouts[0] > 0
    # Nobody may spend what the targets after it need for one attempt.
    assert sum(first.timeouts) <= 900 - 2 * 300 + 1e-9


def test_the_last_target_may_use_everything_left_and_then_the_deadline_is_reported() -> None:
    clock = Clock()
    primary = Hanging("primary", clock)
    fallback = Hanging("fallback", clock)
    request = request_defaults_from_env({})

    with pytest.raises(LLMDeadlineError):
        _router(
            {"primary": primary, "fallback": fallback}, clock,
            RetryPolicy(initial_backoff_seconds=0),
        ).complete(request)

    assert clock.now == pytest.approx(request.deadline_seconds())
    assert fallback.calls


def test_retry_after_that_does_not_fit_the_last_target_still_raises_the_deadline() -> None:
    clock = Clock()
    primary = QuotaExhausted("primary", clock)
    fallback = QuotaExhausted("fallback", clock)

    with pytest.raises(LLMDeadlineError, match="retry delay"):
        _router({"primary": primary, "fallback": fallback}, clock).complete(
            request_defaults_from_env({})
        )

    assert len(primary.calls) == 1
    assert len(fallback.calls) == 1


def test_a_retry_that_fits_the_share_is_still_made_on_the_same_target() -> None:
    clock = Clock()
    primary = Timed("primary", clock, [LLMTransportError("rate limit", retry_after_seconds=30), ANSWER])
    fallback = Timed("fallback", clock, [ANSWER])

    response = _router({"primary": primary, "fallback": fallback}, clock).complete(
        request_defaults_from_env({})
    )

    assert response.provider_id == "primary"
    assert not fallback.calls


def test_a_fallback_whose_circuit_is_open_is_owed_no_share() -> None:
    """The breaker's rule is unchanged: an open circuit is the last resort.

    A healthy primary ahead of a circuit-broken fallback is, in effect, the
    last target, so it keeps the whole deadline rather than halving it for a
    provider the breaker says is down.
    """
    clock = Clock()
    primary = Timed("primary", clock, [ANSWER])
    fallback = Timed("fallback", clock, [ANSWER])
    request = request_defaults_from_env({})
    router = _router({"primary": primary, "fallback": fallback}, clock)
    for _ in range(router.config.retry.circuit_failure_threshold):
        router.breaker.record_failure("fallback")

    response = router.complete(request)

    assert response.provider_id == "primary"
    assert primary.timeouts == [request.timeout_seconds]
    assert not fallback.calls
