"""The start page says "stopping" while the VM is going down, and only then.

``stopping`` outranks a passing probe there, so a shutdown command that fails
must not leave it behind: the app is up and its link would stay hidden. Nor may
it be published only after the command: the shutdown it starts stops this app.
And ``ready`` goes back with the time the app came up, which is what the start
page learns its start-up estimate from.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.core.boot_stage import BootStage, BootStageReporter
from tests.test_idle_shutdown import FakeClock, _service
from tests.test_start_gate import START_TS, FakeCompute, MemoryHistory, TestClient, _config, create_app


def _idle_service(run_command):
    clock = FakeClock()
    service, _jobs, _sessions, reporter = _service(clock, command="not-run")
    service._run_command = run_command
    clock.now += 31 * 60
    return service, reporter


def test_a_failed_command_puts_the_ready_stage_back() -> None:
    async def fails() -> bool:
        return False

    service, reporter = _idle_service(fails)
    assert asyncio.run(service.check_once()) is False
    assert reporter.stages[-1] is BootStage.READY


def test_a_command_that_cannot_be_parsed_puts_the_ready_stage_back() -> None:
    clock = FakeClock()
    service, _jobs, _sessions, reporter = _service(clock, command='shutdown "-h now')
    clock.now += 31 * 60
    with pytest.raises(ValueError):
        asyncio.run(service.check_once())
    assert reporter.stages[-1] is BootStage.READY


def test_stopping_is_published_even_when_the_shutdown_ends_this_app_at_once() -> None:
    """The OS signals the app while the command is still returning."""

    async def shuts_down_this_app() -> bool:
        asyncio.current_task().cancel()
        await asyncio.sleep(0)
        return True

    service, reporter = _idle_service(shuts_down_this_app)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(service.check_once())
    assert reporter.stages == [BootStage.STOPPING]


@pytest.mark.parametrize("raises", [False, True])
def test_a_failed_shutdown_does_not_change_how_long_the_start_took(raises) -> None:
    """The start page had not been opened since the VM came up, so the stage put
    back after the failure is the first one its history learns from."""
    vm, now = FakeCompute("RUNNING"), [START_TS + 180]

    def publish(request: httpx.Request) -> httpx.Response:
        vm.boot = request.content.decode()
        return httpx.Response(200)

    async def fails() -> bool:
        if raises:
            raise ValueError("no closing quotation")
        return False

    service, _reporter = _idle_service(fails)
    service.boot_stage = BootStageReporter(True, clock=lambda: now[0], transport=httpx.MockTransport(publish))
    asyncio.run(service.boot_stage.report(BootStage.READY))
    now[0] += 61 * 60
    asyncio.run(asyncio.wait_for(_check(service), 5))

    history = MemoryHistory()
    page = TestClient(create_app(_config(), compute=vm, verify_token=lambda _c: {}, history=history,
                                 probe=lambda _u: True, clock=lambda: now[0] + 5))
    assert page.get("/api/status").json()["running"] is True
    assert history.durations() == [180.0]


async def _check(service) -> None:
    try:
        await service.check_once()
    except ValueError:
        pass
