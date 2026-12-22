"""A cancelled runner ends; it never claims its job again (D1).

A cancellation is delivered once. When the database failed while a cancelled
run was putting its row back, that error replaced the cancellation, the local
runner took it for a failed claim and started the job a second time, and
``shutdown()`` waited for a run nobody would cancel again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from app.domain.enums import TaskType
from app.services.job_queue_service import JobQueueService
from tests.test_job_queue_hatchet_cancel import make_service as make_hatchet_service
from tests.test_job_queue_local_retry import make_service

WAIT_SECONDS = 5


def _db_locked() -> OperationalError:
    return OperationalError("UPDATE jobs", {}, Exception("database is locked"))


class _Handlers:
    """Both handler objects of the queue: any task's handler runs ``body``."""

    def __init__(self) -> None:
        self.runs = 0
        self.started = asyncio.Event()
        self.body: Callable[[], Awaitable[Any]] = asyncio.Event().wait

    def __getattr__(self, name: str) -> Callable[..., Awaitable[None]]:
        if not name.endswith("_by_id"):
            raise AttributeError(name)

        async def handler(*_args: Any, **_kwargs: Any) -> None:
            self.runs += 1
            self.started.set()
            await self.body()

        return handler

    async def mark_session_failed(self, _session_id: str, _error: Exception) -> None:
        return None


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch) -> None:
    monkeypatch.setattr("app.services.job_queue_service.compute_retry_backoff_seconds", lambda *_a, **_k: 0.0)


async def _service(tmp_path, factory=make_service, **settings: Any) -> tuple[JobQueueService, _Handlers, list[str]]:
    """A service, its handlers and the ids of every claim it has asked for."""
    handlers = _Handlers()
    service = factory(tmp_path, handlers, **settings) if factory is make_service else factory(tmp_path, **settings)
    service.bind_handlers(pipeline=handlers, clips=handlers)
    await service.repository.initialize()
    claims: list[str] = []
    claim = service.repository.claim_queued

    async def counted(job_id: str, worker_id: str):
        claims.append(job_id)
        return await claim(job_id, worker_id)

    service.repository.claim_queued = counted
    return service, handlers, claims


def _fail_once(service: JobQueueService, method: str, event_type: str | None = None) -> None:
    """Let one call of a repository write fail (only of ``event_type``, for events)."""
    real, failures = getattr(service.repository, method), [_db_locked()]

    async def flaky(*args: Any, **kwargs: Any):
        if failures and event_type in (None, args[1]):
            raise failures.pop()
        return await real(*args, **kwargs)

    setattr(service.repository, method, flaky)


def _lose_the_cancellation(entered: asyncio.Event) -> Callable[..., Awaitable[Any]]:
    """An await whose clean-up fails when it is cancelled, once."""

    async def wait(*_args: Any, **_kwargs: Any) -> None:
        if entered.is_set():
            await asyncio.Event().wait()
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise _db_locked() from None

    return wait


def _run(scenario: Coroutine[Any, Any, Any]) -> Any:
    """Bounded, so a hang fails instead of blocking the suite."""
    return asyncio.run(asyncio.wait_for(scenario, 60))


async def _reached(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), WAIT_SECONDS)


async def _ends(task: asyncio.Task[Any]) -> bool:
    """Whether ``task`` ends in time. Never cancels it: a second cancellation is
    exactly what the production code does not get."""
    done, _ = await asyncio.wait({task}, timeout=WAIT_SECONDS)
    return bool(done)


async def _stops(service: JobQueueService) -> bool:
    return await _ends(asyncio.create_task(service.shutdown()))


@pytest.mark.parametrize("write", ["requeue_interrupted_job", "append_event"])
@pytest.mark.parametrize("task_type", list(TaskType))
def test_a_stop_ends_the_run_though_putting_the_row_back_fails(tmp_path, task_type, write) -> None:
    async def scenario():
        service, handlers, claims = await _service(tmp_path)
        job = await service.enqueue("s1", task_type, {})
        await _reached(handlers.started)
        _fail_once(service, write, "interrupted" if write == "append_event" else None)
        stopped = await _stops(service)
        return stopped, handlers.runs, len(claims), (await service.read(job["id"]))["attempts"]

    assert _run(scenario()) == (True, 1, 1, 1), "(stopped, runs, claims, attempts)"


async def _in_the_handler(service: JobQueueService, handlers: _Handlers) -> asyncio.Event:
    entered = asyncio.Event()
    handlers.body = _lose_the_cancellation(entered)
    return entered


async def _in_the_claim(service: JobQueueService, _handlers: _Handlers) -> asyncio.Event:
    entered, counted = asyncio.Event(), service.repository.claim_queued
    lose = _lose_the_cancellation(entered)

    async def claim(*args: Any):
        if not entered.is_set():
            await lose()
        return await counted(*args)

    service.repository.claim_queued = claim
    return entered


async def _in_the_finish(service: JobQueueService, handlers: _Handlers) -> asyncio.Event:
    async def ends_at_once() -> None:
        return None

    entered = asyncio.Event()
    handlers.body = ends_at_once
    service.repository.mark_succeeded = _lose_the_cancellation(entered)
    return entered


async def _in_a_heartbeat(service: JobQueueService, _handlers: _Handlers) -> asyncio.Event:
    entered = asyncio.Event()
    service.repository.touch_heartbeat = _lose_the_cancellation(entered)
    return entered


async def _in_the_backoff(service: JobQueueService, handlers: _Handlers) -> asyncio.Event:
    import app.services.job_queue_service as module

    sleeping = asyncio.Event()

    def backoff(attempt: int) -> float:
        if attempt > 1:
            sleeping.set()
            return 3600.0
        return 0.0

    async def fails() -> None:
        raise RuntimeError("transient")

    module.compute_retry_backoff_seconds = backoff  # restored by the autouse fixture
    handlers.body = fails
    return sleeping


@pytest.mark.parametrize(
    "point", [_in_the_handler, _in_the_claim, _in_the_finish, _in_a_heartbeat, _in_the_backoff]
)
def test_a_stop_ends_the_runner_wherever_it_waits(tmp_path, point) -> None:
    """The cancellation is lost to a database error at every await that can
    lose it, and the runner still ends without asking for the job again."""

    async def scenario():
        service, handlers, claims = await _service(tmp_path, job_heartbeat_interval_seconds=0)
        entered = await point(service, handlers)
        await service.enqueue("s1", "process_session", {})
        await _reached(entered)
        before = len(claims)
        return await _stops(service), len(claims) - before, handlers.runs <= 1

    assert _run(scenario()) == (True, 0, True), "(stopped, claims after the stop, ran at most once)"


def test_a_stop_ends_a_runner_waiting_for_a_slot(tmp_path) -> None:
    async def scenario():
        service, handlers, claims = await _service(tmp_path, job_worker_concurrency=1)
        await service.enqueue("busy", "process_session", {})
        await _reached(handlers.started)
        waiting = await service.enqueue("s1", "process_session", {})
        _fail_once(service, "requeue_interrupted_job")
        stopped = await _stops(service)
        return stopped, waiting["id"] in claims, (await service.read(waiting["id"]))["status"]

    assert _run(scenario()) == (True, False, "queued")


def test_a_users_cancel_ends_the_runner_and_leaves_the_rerun_to_its_own(tmp_path) -> None:
    """The old runner used to queue for the slot again behind its job's rerun,
    where no later cancel could reach it."""

    async def scenario():
        service, handlers, claims = await _service(tmp_path, job_worker_concurrency=1)
        job = await service.enqueue("s1", "process_session", {})
        old = service._tasks[job["id"]]
        await _reached(handlers.started)
        _fail_once(service, "requeue_interrupted_job")
        await service.cancel(job["id"])
        release = asyncio.Event()
        handlers.body = release.wait
        await service.rerun(job["id"])
        new = service._tasks[job["id"]]
        old_ended = await _ends(old)
        release.set()
        return old_ended, await _ends(new), len(claims), (await service.read(job["id"]))["status"]

    assert _run(scenario()) == (True, True, 2, "succeeded"), "(old ended, new ended, claims, status)"


def test_a_cancelled_hatchet_run_reports_the_cancellation(tmp_path) -> None:
    """Hatchet awaits ``run_job`` itself: told of a database error instead, it
    would retry a run it had just cancelled."""

    async def scenario():
        service, handlers, _claims = await _service(tmp_path, make_hatchet_service)
        job = await service.enqueue("s1", "process_session", {}, auto_start=False)
        run = asyncio.create_task(service.run_job(job["id"], raise_on_error=True))
        await _reached(handlers.started)
        _fail_once(service, "requeue_interrupted_job")
        run.cancel()
        return await _ends(run) and run.cancelled()

    assert _run(scenario())


def test_a_stop_ends_the_reaper_loop_in_the_middle_of_a_scan(tmp_path) -> None:
    async def scenario():
        service, _handlers, _claims = await _service(tmp_path, job_reaper_interval_seconds=0)
        entered = asyncio.Event()
        service.reap_stale_jobs = _lose_the_cancellation(entered)
        loop = asyncio.create_task(service.stale_job_reaper_loop())
        await _reached(entered)
        loop.cancel()
        return await _ends(loop)

    assert _run(scenario())
