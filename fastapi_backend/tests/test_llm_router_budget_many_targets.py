"""Three or more targets, long timeouts and single targets under the shared LLM deadline."""
from __future__ import annotations

import pytest

from app.llm.base import (
    AllTargetsFailedError,
    ChatRequest,
    ChatResponse,
    LLMConfigError,
    LLMRequestError,
    LLMTransportError,
    RequestMode,
)
from tests.test_llm_router import ScriptedProvider
from tests.test_llm_router_fallback_budget import ANSWER, Clock, Hanging, QuotaExhausted, Timed, _router


class Slow(ScriptedProvider):
    """Answers correctly after ``takes`` seconds, if the request allows that long."""

    def __init__(self, name: str, clock: Clock, takes: float) -> None:
        super().__init__(name, [])
        self.clock, self.takes = clock, takes
        self.timeouts: list[float] = []

    def complete(self, request: ChatRequest, model: str, mode: RequestMode) -> ChatResponse:
        self.calls.append((model, mode.value))
        self.timeouts.append(request.timeout_seconds)
        if request.timeout_seconds < self.takes:
            self.clock.sleep(request.timeout_seconds)
            raise LLMTransportError("Read timed out", provider_id=self.descriptor.id, model=model)
        self.clock.sleep(self.takes)
        return ChatResponse(content=ANSWER, provider_id=self.descriptor.id, model=model, mode=mode)


class BadKey(ScriptedProvider):
    def complete(self, request: ChatRequest, model: str, mode: RequestMode) -> ChatResponse:
        self.calls.append((model, mode.value))
        raise LLMConfigError("401", provider_id=self.descriptor.id, model=model)


def _defaults() -> ChatRequest:
    # What the content scorer sends: 360 s per request, the deadline derived.
    return ChatRequest(messages=[], timeout_seconds=360)


@pytest.mark.parametrize("fallbacks", [2, 3])
def test_slow_but_working_primary_with_several_fallbacks_gets_a_full_request(fallbacks: int) -> None:
    """A primary that answers in 330 s (inside its 360 s timeout) succeeded
    before the split; with three or more targets under the derived 900 s
    deadline its request must not be cut to an equal third (300 s)."""
    clock = Clock()
    primary = Slow("primary", clock, takes=330)
    providers = {"primary": primary}
    for i in range(fallbacks):
        providers[f"f{i}"] = Hanging(f"f{i}", clock)
    response = _router(providers, clock).complete(_defaults())
    assert response.provider_id == "primary"
    assert primary.timeouts[0] == 360


def test_three_hanging_targets_each_get_a_full_request_under_the_derived_deadline() -> None:
    clock = Clock()
    providers = {name: Hanging(name, clock) for name in ("a", "b", "c")}
    with pytest.raises(Exception):
        _router(providers, clock).complete(_defaults())
    assert [p.timeouts[0] for p in providers.values()] == [360, 360, 360]


def test_explicit_total_deadline_is_still_respected_and_split() -> None:
    clock = Clock()
    providers = {name: Hanging(name, clock) for name in ("a", "b", "c")}
    request = ChatRequest(messages=[], timeout_seconds=360, total_timeout_seconds=900)
    with pytest.raises(Exception):
        _router(providers, clock).complete(request)
    assert clock.now <= 900 + 1e-9
    assert providers["c"].timeouts and providers["c"].timeouts[0] > 0


def test_one_and_two_target_derived_deadlines_are_unchanged() -> None:
    for names in (("a",), ("a", "b")):
        clock = Clock()
        providers = {name: Hanging(name, clock) for name in names}
        with pytest.raises(Exception):
            _router(providers, clock).complete(_defaults())
        assert clock.now <= 900 + 1e-9


def test_communication_scorer_long_timeout_two_targets_primary_keeps_full_request() -> None:
    clock = Clock()
    primary = Slow("primary", clock, takes=4900)
    fallback = Hanging("fallback", clock)
    response = _router({"primary": primary, "fallback": fallback}, clock).complete(
        ChatRequest(messages=[], timeout_seconds=5000)
    )
    assert response.provider_id == "primary" and primary.timeouts[0] == 5000


def test_fallback_with_bad_key_after_hanging_primary_fails_cleanly() -> None:
    clock = Clock()
    primary = Hanging("primary", clock)
    fallback = BadKey("fallback", [])
    with pytest.raises(Exception):
        _router({"primary": primary, "fallback": fallback}, clock).complete(_defaults())
    assert fallback.calls
    assert clock.now <= 900 + 1e-9


def test_single_target_panel_marker_unchanged() -> None:
    clock = Clock()
    marker = Hanging("marker", clock)
    with pytest.raises(Exception):
        _router({"marker": marker}, clock).complete(_defaults())
    assert marker.timeouts[0] == 360
    assert clock.now == pytest.approx(900)


def test_mode_ladder_still_degrades_inside_a_share() -> None:
    clock = Clock()
    primary = Timed("primary", clock, [LLMRequestError("400"), LLMRequestError("400"), ANSWER])
    fallback = Hanging("fallback", clock)
    response = _router({"primary": primary, "fallback": fallback}, clock).complete(
        ChatRequest(messages=[], timeout_seconds=360)
    )
    assert response.mode == RequestMode.PLAIN.value and not fallback.calls


def test_retry_after_that_fits_the_share_is_waited_for() -> None:
    clock = Clock()

    class Once(QuotaExhausted):
        def complete(self, request, model, mode):
            if not self.calls:
                return super().complete(request, model, mode)
            return ChatResponse(content=ANSWER, provider_id=self.descriptor.id, model=model, mode=mode)

    primary = Once("primary", clock, retry_after=400)
    fallback = Hanging("fallback", clock)
    response = _router({"primary": primary, "fallback": fallback}, clock).complete(
        ChatRequest(messages=[], timeout_seconds=360)
    )
    assert response.provider_id == "primary" and clock.now == pytest.approx(401)
    assert not fallback.calls


@pytest.mark.parametrize("count", [2, 3, 5])
def test_short_explicit_deadline_reaches_every_target_and_is_not_overrun(count: int) -> None:
    clock = Clock()
    providers = {f"t{i}": Hanging(f"t{i}", clock) for i in range(count)}
    with pytest.raises(AllTargetsFailedError):
        _router(providers, clock).complete(
            ChatRequest(messages=[], timeout_seconds=360, total_timeout_seconds=10)
        )
    assert all(p.calls for p in providers.values())
    assert clock.now <= 10 + 1e-6


def test_target_with_an_open_circuit_is_owed_no_share() -> None:
    clock = Clock()
    primary = Hanging("primary", clock)
    fallback = Hanging("fallback", clock)
    router = _router({"primary": primary, "fallback": fallback}, clock)
    for _ in range(router.config.retry.circuit_failure_threshold):
        router.breaker.record_failure("primary")
    with pytest.raises(AllTargetsFailedError):
        router.complete(ChatRequest(messages=[], timeout_seconds=360))
    # The healthy target runs with nothing held back for the open one.
    assert fallback.timeouts[0] == 360 and clock.now <= 900 + 1e-6


def test_five_targets_under_the_derived_deadline_each_get_a_full_request() -> None:
    clock = Clock()
    providers = {f"t{i}": Hanging(f"t{i}", clock) for i in range(5)}
    with pytest.raises(AllTargetsFailedError):
        _router(providers, clock).complete(ChatRequest(messages=[], timeout_seconds=360))
    assert [p.timeouts[0] for p in providers.values()] == [360] * 5
