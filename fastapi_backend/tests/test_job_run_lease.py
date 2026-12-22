"""The claim fence holds per run, not per worker process (H2).

A worker process can execute more than one run of the same job: a Hatchet
worker with several slots receives an overlapping redispatch, or another worker's
reaper requeues a row whose run is still alive and the first process claims it
again.
The fence used to key on the process's ``worker_id``, so every run in that
process looked like the owner: a duplicate run's retry requeued the live run's
row and claimed it, and a superseded run's finish, heartbeat or interruption
landed on its successor's row. Each claim now carries its own lease, and only
the run holding it may refresh, finish or requeue the row.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.services.job_queue_service import JobQueueService
from tests.test_job_duplicate_run import _queued
from tests.test_job_queue_hatchet_cancel import make_service
from tests.test_job_queue_hatchet_dispatch import RecordingEnqueue, _event_types


class _ScriptedPipeline:
    """Runs a per-call script for each pipeline invocation, in order.

    Every invocation is counted, so a test can tell how many runs actually
    executed the pipeline, whichever of them was the duplicate.
    """

    def __init__(self, *scripts) -> None:
        self.scripts = list(scripts)
        self.calls = 0
        self.failed_sessions: list[str] = []

    async def process_session_by_id(self, _session_id: str, *, allow_processing: bool = False) -> dict[str, Any]:
        index = self.calls
        self.calls += 1
        if index < len(self.scripts) and self.scripts[index] is not None:
            await self.scripts[index]()
        return {"ok": True}

    async def mark_session_failed(self, session_id: str, _error: Exception) -> None:
        self.failed_sessions.append(session_id)


def _service(tmp_path, **overrides: Any) -> JobQueueService:
    overrides.setdefault("job_worker_concurrency", 4)
    return make_service(tmp_path, **overrides)


# --- a duplicate run's retry cannot take the row off a live run in its process ---


def test_duplicate_run_in_the_same_worker_process_stands_down(tmp_path) -> None:
    """The audit's repro, through the service: run A is executing; a duplicate
    Hatchet run B of the same job lands in the same worker process and starts
    its retry attempt. B must neither requeue A's row nor run the pipeline."""
    service = _service(tmp_path)
    seen: dict[str, Any] = {}

    async def scenario():
        job_id = await _queued(service)

        async def during_run_a() -> None:
            seen["proceeds"] = await service.prepare_hatchet_retry_attempt(job_id, retry_count=1)
            seen["after_retry_prep"] = await service.repository.read(job_id)
            seen["run_b"] = await service.run_job(job_id, raise_on_error=True)

        pipeline = _ScriptedPipeline(during_run_a)
        service.bind_handlers(pipeline=pipeline, clips=object())
        run_a = await service.run_job(job_id, raise_on_error=True)
        return run_a, pipeline, await service.repository.read(job_id), await _event_types(service, job_id)

    run_a, pipeline, row, events = asyncio.run(scenario())

    assert seen["proceeds"] is True
    assert seen["after_retry_prep"]["status"] == "running", "B's retry prep requeued A's live row"
    assert seen["run_b"].job is None and seen["run_b"].error is None
    assert pipeline.calls == 1, "the duplicate run executed the pipeline a second time"
    assert "retry_prepared" not in events
    assert run_a.job is not None and run_a.job["status"] == "succeeded"
    assert row["status"] == "succeeded" and row["attempts"] == 1
    assert events.count("succeeded") == 1


# --- a superseded run cannot finish or requeue its successor's row ---------------


BACKENDS = pytest.mark.parametrize("backend", ["hatchet", "local"])


def _takeover_scenario(tmp_path, monkeypatch, backend: str, *, run_a_ends_with: BaseException | None):
    """Run A is executing when another worker's reaper requeues its row (its
    heartbeat went quiet; A's own process never reaps it) and run B — in A's
    process — claims it and starts executing. Then A ends: normally, or by being cancelled. B is still
    running when A ends and finishes afterwards.

    Both backends execute through the same ``run_job``; the local runner calls
    it without ``raise_on_error`` and its own dispatch is switched off here so
    that run B is the only second run."""
    # -1, not 0: a claim and a reap inside one tick of the Windows clock carry
    # the same timestamp, and the row would not be stale yet.
    service, other_worker = (
        _service(tmp_path, job_queue_backend=backend, local_job_auto_start=False, job_stale_running_timeout_seconds=-1)
        for _ in range(2)
    )
    raise_on_error = backend == "hatchet"
    monkeypatch.setattr("app.queue.hatchet_tasks.enqueue_process_job", RecordingEnqueue(run_id="run-b"))
    seen: dict[str, Any] = {}

    async def scenario():
        job_id = await _queued(service)
        b_executing = asyncio.Event()
        release_b = asyncio.Event()

        async def run_b_body() -> None:
            b_executing.set()
            await release_b.wait()

        async def during_run_a() -> None:
            seen["reaped"] = await other_worker.reap_stale_jobs()
            seen["run_b"] = asyncio.create_task(service.run_job(job_id, raise_on_error=raise_on_error))
            await asyncio.wait_for(b_executing.wait(), 10)
            seen["row_while_both_alive"] = await service.repository.read(job_id)
            if run_a_ends_with is not None:
                raise run_a_ends_with

        pipeline = _ScriptedPipeline(during_run_a, run_b_body)
        service.bind_handlers(pipeline=pipeline, clips=object())
        try:
            seen["run_a"] = await service.run_job(job_id, raise_on_error=raise_on_error)
        except asyncio.CancelledError:
            seen["run_a"] = "cancelled"
        seen["row_after_a"] = await service.repository.read(job_id)
        release_b.set()
        seen["run_b_result"] = await seen["run_b"]
        return (
            pipeline,
            await service.repository.read(job_id),
            await _event_types(service, job_id),
        )

    pipeline, row, events = asyncio.run(scenario())
    return seen, pipeline, row, events


@BACKENDS
def test_superseded_run_in_the_same_process_does_not_finish_its_successors_row(tmp_path, monkeypatch, backend) -> None:
    seen, pipeline, row, events = _takeover_scenario(tmp_path, monkeypatch, backend, run_a_ends_with=None)

    assert seen["reaped"], "precondition: the reaper requeued run A's row"
    assert seen["row_while_both_alive"]["status"] == "running"
    assert seen["run_a"].job is None, "run A reported an outcome for a row it no longer holds"
    assert seen["row_after_a"]["status"] == "running", "run A finished run B's row while B was executing"
    assert seen["run_b_result"].job is not None and seen["run_b_result"].job["status"] == "succeeded"
    assert row["status"] == "succeeded" and row["attempts"] == 2
    assert events.count("succeeded") == 1
    assert pipeline.calls == 2


@BACKENDS
def test_superseded_run_cancelled_in_the_same_process_does_not_requeue_its_successor(
    tmp_path, monkeypatch, backend
) -> None:
    seen, pipeline, row, events = _takeover_scenario(
        tmp_path, monkeypatch, backend, run_a_ends_with=asyncio.CancelledError()
    )

    assert seen["run_a"] == "cancelled"
    assert seen["row_after_a"]["status"] == "running", "run A's interruption requeued run B's live row"
    assert "interrupted" not in events
    assert seen["run_b_result"].job is not None and seen["run_b_result"].job["status"] == "succeeded"
    assert row["status"] == "succeeded"
    assert events.count("succeeded") == 1


# --- the repository contract: a claim's lease, and only it, holds the row ---------


async def _claimed_twice_by_one_worker(service: JobQueueService) -> tuple[str, Any, Any]:
    """Two successive claims of one job by the same worker id, the first one
    superseded by a stale-heartbeat requeue in between."""
    job_id = await _queued(service)
    first = await service.repository.claim_queued(job_id, "worker-1")
    await service.repository.requeue_interrupted_job(job_id, "reaped", lease=first.lease)
    second = await service.repository.claim_queued(job_id, "worker-1")
    assert first.claimed and second.claimed
    return job_id, first, second


def test_each_claim_gets_its_own_lease(tmp_path) -> None:
    service = _service(tmp_path)

    async def scenario():
        await service.repository.initialize()
        return await _claimed_twice_by_one_worker(service)

    _, first, second = asyncio.run(scenario())
    assert first.lease and second.lease and first.lease != second.lease
    assert second.job["lockedBy"] == second.lease


def test_an_unclaimed_verdict_carries_no_lease(tmp_path) -> None:
    service = _service(tmp_path)

    async def scenario():
        job_id = await _queued(service)
        await service.repository.claim_queued(job_id, "worker-1")
        return await service.repository.claim_queued(job_id, "worker-1")

    held = asyncio.run(scenario())
    assert held.held and held.lease is None


@pytest.mark.parametrize("write", ["heartbeat", "succeed", "fail", "requeue"])
def test_a_superseded_lease_cannot_touch_the_row(tmp_path, write) -> None:
    service = _service(tmp_path)

    async def scenario():
        await service.repository.initialize()
        job_id, first, second = await _claimed_twice_by_one_worker(service)
        repository = service.repository
        if write == "heartbeat":
            outcome = await repository.touch_heartbeat(job_id, first.lease)
            assert outcome is False
        elif write == "succeed":
            assert await repository.mark_succeeded(job_id, lease=first.lease) is None
        elif write == "fail":
            assert await repository.mark_failed(job_id, "late boom", lease=first.lease) is None
        else:
            requeued = await repository.requeue_interrupted_job(job_id, "late cancel", lease=first.lease)
            assert requeued["status"] == "running"
        return second, await repository.read(job_id)

    second, row = asyncio.run(scenario())
    assert row["status"] == "running" and row["lockedBy"] == second.lease


def test_the_current_lease_still_finishes_the_row(tmp_path) -> None:
    service = _service(tmp_path)

    async def scenario():
        await service.repository.initialize()
        job_id, _, second = await _claimed_twice_by_one_worker(service)
        assert await service.repository.touch_heartbeat(job_id, second.lease) is True
        return await service.repository.mark_succeeded(job_id, lease=second.lease)

    finished = asyncio.run(scenario())
    assert finished is not None and finished["status"] == "succeeded" and finished["lockedBy"] is None
