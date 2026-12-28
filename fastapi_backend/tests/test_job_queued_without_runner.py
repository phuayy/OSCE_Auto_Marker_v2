"""Every ``queued`` row has a runner, or a reason not to have one (B4, S6).

On the local backend a queued job runs only if this process holds a task for
it. Two ways lost that task until the next restart: the reaper requeued a run
this same process was still executing (a host that slept looks like a dead
heartbeat), and a database error in the claim, or right after a retry was
queued, ended the task with the row still ``queued``.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from app.core.utils import fixed_utc_iso
from app.database.models import JobRecord
from app.domain.enums import TaskType
from app.services.job_queue_service import JobQueueService, compute_retry_backoff_seconds
from tests.test_job_queue_hatchet_cancel import make_service as make_hatchet_service
from tests.test_job_queue_local_retry import make_service


class _GatedPipeline:
    """Counts runs per session; a run waits for ``release`` once it started."""

    def __init__(self, *, open_gate: bool = True) -> None:
        self.runs: list[str] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        if open_gate:
            self.release.set()

    async def process_session_by_id(self, session_id: str, *_args: Any, **_kwargs: Any) -> None:
        self.runs.append(session_id)
        self.started.set()
        await self.release.wait()

    stitch_recording_by_id = process_session_by_id

    async def mark_session_failed(self, _session_id: str, _error: Exception) -> None:
        return None


def _db_locked() -> OperationalError:
    return OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch) -> None:
    monkeypatch.setattr("app.services.job_queue_service.compute_retry_backoff_seconds", lambda *_a, **_k: 0.0)


async def _age(service: JobQueueService, job_id: str, *columns: str) -> None:
    """Make the row look untouched for an hour."""
    then = fixed_utc_iso(datetime.now(timezone.utc) - timedelta(hours=1))
    async with service.repository.database.transaction() as db:
        await db.execute(update(JobRecord).where(JobRecord.id == job_id).values(dict.fromkeys(columns, then)))


async def _finish_tasks(service: JobQueueService) -> None:
    await asyncio.wait_for(asyncio.gather(*list(service._tasks.values())), 10)


# --- B4: a live run is not reaped, however late its heartbeat ---------------------


@pytest.mark.parametrize("backend", ["local", "hatchet"])
def test_a_live_run_with_a_late_heartbeat_finishes_once(tmp_path, backend) -> None:
    async def scenario():
        pipeline = _GatedPipeline(open_gate=False)
        service = (make_service if backend == "local" else lambda path, _p: make_hatchet_service(path))(
            tmp_path, pipeline
        )
        service.bind_handlers(pipeline=pipeline, clips=object())
        await service.repository.initialize()
        job = await service.enqueue("s1", "process_session", {}, auto_start=False)
        run = asyncio.create_task(service.run_job(job["id"]))
        await asyncio.wait_for(pipeline.started.wait(), 10)
        await _age(service, job["id"], "locked_at", "updated_at")

        reaped = await service.reap_stale_jobs()
        while_running = await service.read(job["id"])
        pipeline.release.set()
        await asyncio.wait_for(run, 10)
        return reaped, while_running, await service.read(job["id"]), pipeline.runs

    reaped, while_running, final, runs = asyncio.run(scenario())

    assert reaped == [], "the reaper took the row off a run this process is executing"
    assert while_running["status"] == "running"
    assert (final["status"], final["attempts"]) == ("succeeded", 1)
    assert runs == ["s1"]


def test_a_run_that_could_not_record_its_end_is_reaped(tmp_path) -> None:
    """The live-run exemption ends with the run: a row it left ``running`` is
    requeued and run again. A guard, not a regression test: it also passes
    without the exemption."""

    async def scenario():
        pipeline = _GatedPipeline()
        service = make_service(tmp_path, pipeline)
        await service.repository.initialize()
        real = service.repository.mark_succeeded, service.repository.requeue_failed_run

        async def unreachable(*_args: Any, **_kwargs: Any) -> None:
            raise _db_locked()

        service.repository.mark_succeeded = service.repository.requeue_failed_run = unreachable
        job = await service.enqueue("s1", "process_session", {})
        await _finish_tasks(service)
        left = await service.read(job["id"])
        service.repository.mark_succeeded, service.repository.requeue_failed_run = real
        await _age(service, job["id"], "locked_at")
        reaped = await service.reap_stale_jobs()
        await _finish_tasks(service)
        return job["id"], left, reaped, await service.read(job["id"])

    job_id, left, reaped, final = asyncio.run(scenario())

    assert left["status"] == "running"
    assert reaped == [job_id]
    assert (final["status"], final["attempts"]) == ("succeeded", 2)


# --- S6: an error around the claim does not end the job's runner ------------------


def test_a_database_error_during_the_claim_is_tried_again(tmp_path) -> None:
    async def scenario():
        pipeline = _GatedPipeline()
        service = make_service(tmp_path, pipeline)
        await service.repository.initialize()
        claim, failures = service.repository.claim_queued, [_db_locked(), _db_locked()]

        async def flaky(*args: Any):
            if failures:
                raise failures.pop()
            return await claim(*args)

        service.repository.claim_queued = flaky
        job = await service.enqueue("s1", "process_session", {})
        await _finish_tasks(service)
        return await service.read(job["id"]), pipeline.runs

    final, runs = asyncio.run(scenario())

    assert (final["status"], final["attempts"]) == ("succeeded", 1), "a failed claim is not an attempt"
    assert runs == ["s1"]


def test_an_outage_longer_than_a_thousand_claims_does_not_end_the_runner(tmp_path, monkeypatch) -> None:
    """The real backoff, with only the waiting removed: past about 1,025 failed
    claims it raised and took the runner with it."""
    monkeypatch.setattr("app.services.job_queue_service.compute_retry_backoff_seconds", compute_retry_backoff_seconds)
    sleep = asyncio.sleep

    async def scenario():
        pipeline = _GatedPipeline()
        service = make_service(tmp_path, pipeline)
        await service.repository.initialize()
        claim, failed_claims = service.repository.claim_queued, 0

        async def down_for_a_long_time(*args: Any):
            nonlocal failed_claims
            if failed_claims < 1100:
                failed_claims += 1
                raise _db_locked()
            monkeypatch.setattr(asyncio, "sleep", sleep)
            return await claim(*args)

        service.repository.claim_queued = down_for_a_long_time
        monkeypatch.setattr(asyncio, "sleep", lambda _seconds: sleep(0))
        job = await service.enqueue("s1", "process_session", {})
        await _finish_tasks(service)
        return failed_claims, await service.read(job["id"])

    failed_claims, final = asyncio.run(scenario())

    assert failed_claims == 1100
    assert (final["status"], final["attempts"]) == ("succeeded", 1)


def test_a_database_error_while_announcing_a_retry_does_not_drop_the_retry(tmp_path) -> None:
    async def scenario():
        pipeline = _GatedPipeline()
        service = make_service(tmp_path, pipeline)
        await service.repository.initialize()
        run, append = pipeline.process_session_by_id, service.repository.append_event

        async def fails_once(session_id: str, **kwargs: Any) -> None:
            await run(session_id, **kwargs)
            if len(pipeline.runs) == 1:
                raise RuntimeError("transient")

        async def unreachable_for_the_announcement(job_id: str, event_type: str, *args: Any) -> None:
            if event_type == "retry_scheduled":
                raise _db_locked()
            await append(job_id, event_type, *args)

        pipeline.process_session_by_id = fails_once
        service.repository.append_event = unreachable_for_the_announcement
        job = await service.enqueue("s1", "process_session", {})
        await _finish_tasks(service)
        return await service.read(job["id"])

    final = asyncio.run(scenario())

    assert (final["status"], final["attempts"]) == ("succeeded", 2)


# --- the sweep: a queued row nobody holds, and the ones it must leave alone -------


def test_a_job_whose_enqueue_failed_before_the_dispatch_is_started(tmp_path) -> None:
    async def scenario():
        pipeline = _GatedPipeline()
        service = make_service(tmp_path, pipeline)
        await service.repository.initialize()
        append = service.repository.append_event

        async def unreachable(*_args: Any) -> None:
            raise _db_locked()

        service.repository.append_event = unreachable
        with pytest.raises(OperationalError):
            await service.enqueue("s1", "process_session", {})
        service.repository.append_event = append
        [job] = await service.repository.list_queued()

        too_soon = await service.start_stranded_jobs()
        await _age(service, job["id"], "updated_at")
        started = await service.start_stranded_jobs()
        await _finish_tasks(service)
        return job["id"], too_soon, started, await service.read(job["id"])

    job_id, too_soon, started, final = asyncio.run(scenario())

    assert too_soon == [], "a row just queued may still be about to be started"
    assert started == [job_id]
    assert final["status"] == "succeeded"


async def _committed_but_not_yet_started(service: JobQueueService, _pipeline: _GatedPipeline) -> None:
    """An upload's job between its commit and ``start_job``."""
    await service.enqueue("s1", "process_session", {}, auto_start=False)


async def _auto_start_off(service: JobQueueService, _pipeline: _GatedPipeline) -> None:
    service.settings = replace(service.settings, local_job_auto_start=False)
    job = await service.enqueue("s1", "process_session", {})
    await _age(service, job["id"], "updated_at")


async def _waiting_for_its_upload(service: JobQueueService, _pipeline: _GatedPipeline) -> None:
    job = await service.create_waiting_job("s1", "process_session", {})
    await _age(service, job["id"], "updated_at")


async def _successors_of_a_running_join(service: JobQueueService, pipeline: _GatedPipeline) -> None:
    stitch = await service.enqueue("s1", TaskType.STITCH_RECORDING, {})
    await asyncio.wait_for(pipeline.started.wait(), 10)
    for task_type in (TaskType.PROCESS_SESSION, TaskType.PREPARE_MEDIA):
        job = await service.enqueue(
            "s1", task_type, {}, auto_start=False, handoff_from=TaskType.STITCH_RECORDING
        )
        await _age(service, job["id"], "updated_at")
    await _age(service, stitch["id"], "updated_at", "locked_at")


async def _waiting_for_a_slot(service: JobQueueService, pipeline: _GatedPipeline) -> None:
    await service.enqueue("busy", "process_session", {})
    await asyncio.wait_for(pipeline.started.wait(), 10)
    job = await service.enqueue("s1", "process_session", {})
    await _age(service, job["id"], "updated_at")


async def _sleeping_out_its_backoff(service: JobQueueService, pipeline: _GatedPipeline) -> None:
    import app.services.job_queue_service as module

    sleeping = asyncio.Event()

    def backoff(attempt: int) -> float:
        if attempt > 1:
            sleeping.set()
            return 3600.0
        return 0.0

    module.compute_retry_backoff_seconds = backoff  # restored by the autouse fixture

    async def fails(session_id: str, **_kwargs: Any) -> None:
        pipeline.runs.append(session_id)
        raise RuntimeError("transient")

    pipeline.process_session_by_id = fails
    job = await service.enqueue("s1", "process_session", {})
    await asyncio.wait_for(sleeping.wait(), 10)
    await _age(service, job["id"], "updated_at")


@pytest.mark.parametrize(
    "prepare",
    [
        _committed_but_not_yet_started,
        _auto_start_off,
        _waiting_for_its_upload,
        _successors_of_a_running_join,
        _waiting_for_a_slot,
        _sleeping_out_its_backoff,
    ],
)
def test_a_row_deliberately_without_a_runner_is_left_alone(tmp_path, prepare) -> None:
    async def scenario():
        pipeline = _GatedPipeline(open_gate=False)
        service = make_service(tmp_path, pipeline, job_worker_concurrency=1)
        await service.repository.initialize()
        await prepare(service, pipeline)
        tasks, runs = dict(service._tasks), list(pipeline.runs)
        started = await service.start_stranded_jobs()
        unchanged = service._tasks == tasks and pipeline.runs == runs
        await service.shutdown()
        return started, unchanged

    started, unchanged = asyncio.run(scenario())

    assert started == []
    assert unchanged


def test_a_row_in_an_uncommitted_transaction_is_not_seen(tmp_path) -> None:
    async def scenario():
        service = make_service(tmp_path, _GatedPipeline())
        await service.repository.initialize()
        queued, commit = asyncio.Event(), asyncio.Event()

        async def commit_upload() -> str:
            async with service.repository.database.unit_of_work():
                job = await service.enqueue("s1", "process_session", {}, auto_start=False)
                await _age(service, job["id"], "updated_at")
                queued.set()
                await commit.wait()
            return str(job["id"])

        upload = asyncio.create_task(commit_upload())
        await asyncio.wait_for(queued.wait(), 10)
        before = await service.start_stranded_jobs()
        commit.set()
        job_id = await asyncio.wait_for(upload, 10)
        after = await service.start_stranded_jobs()
        await _finish_tasks(service)
        return before, after == [job_id]

    before, started_after_commit = asyncio.run(scenario())

    assert before == []
    assert started_after_commit


def test_the_successors_of_a_join_that_failed_for_good_are_started(tmp_path) -> None:
    """The join handed the session on and then could not delete its parts, so
    it never started the jobs it had queued. Nothing else would."""

    async def scenario():
        pipeline = _GatedPipeline()
        service = make_service(tmp_path, pipeline)
        await service.repository.initialize()
        stitch = await service.enqueue("s1", TaskType.STITCH_RECORDING, {}, auto_start=False)
        claim = await service.repository.claim_queued(stitch["id"], "worker")
        successor = await service.enqueue(
            "s1", TaskType.PROCESS_SESSION, {}, auto_start=False, handoff_from=TaskType.STITCH_RECORDING
        )
        await _age(service, successor["id"], "updated_at")
        during = await service.start_stranded_jobs()
        await service.repository.mark_failed(stitch["id"], "bucket down", lease=claim.lease)
        after = await service.start_stranded_jobs()
        await _finish_tasks(service)
        return during, after == [successor["id"]], (await service.read(successor["id"]))["status"]

    assert asyncio.run(scenario()) == ([], True, "succeeded")


def test_hatchet_queued_rows_are_not_started_here(tmp_path) -> None:
    async def scenario():
        service = make_hatchet_service(tmp_path)
        await service.repository.initialize()
        job = await service.enqueue("s1", "process_session", {}, auto_start=False)
        await _age(service, job["id"], "updated_at")
        return await service.start_stranded_jobs(), service._tasks

    assert asyncio.run(scenario()) == ([], {})


def test_a_cancelled_run_ending_late_keeps_its_reruns_task(tmp_path) -> None:
    """Rerun after a cancel: the old task may still be unwinding, and it used
    to drop the new task's entry, so the row looked like nobody held it."""

    async def scenario():
        pipeline = _GatedPipeline(open_gate=False)
        service = make_service(tmp_path, pipeline)
        await service.repository.initialize()
        unwinding, unwound = asyncio.Event(), asyncio.Event()

        async def slow_to_stop(session_id: str, **_kwargs: Any) -> None:
            pipeline.started.set()
            try:
                await pipeline.release.wait()
            except asyncio.CancelledError:
                unwinding.set()
                await unwound.wait()
                raise

        pipeline.process_session_by_id = slow_to_stop
        job = await service.enqueue("s1", "process_session", {})
        old = service._tasks[job["id"]]
        await asyncio.wait_for(pipeline.started.wait(), 10)
        await service.cancel(job["id"])
        await asyncio.wait_for(unwinding.wait(), 10)
        await service.rerun(job["id"])
        new = service._tasks[job["id"]]
        unwound.set()
        ended, _ = await asyncio.wait({old}, timeout=10)
        assert ended, "the cancelled run did not end; it is waiting behind its own rerun"
        kept = service._tasks.get(job["id"]) is new
        pipeline.release.set()
        await asyncio.wait_for(new, 10)
        return kept, (await service.read(job["id"]))["status"]

    assert asyncio.run(scenario()) == (True, "succeeded")


def test_the_reaper_loop_sweeps_even_when_the_reap_fails(tmp_path, monkeypatch) -> None:
    async def scenario():
        service = make_service(tmp_path, _GatedPipeline(), job_reaper_interval_seconds=0)
        swept = asyncio.Event()

        async def broken() -> list[str]:
            raise _db_locked()

        async def sweep() -> list[str]:
            swept.set()
            return []

        monkeypatch.setattr(service, "reap_stale_jobs", broken)
        monkeypatch.setattr(service, "start_stranded_jobs", sweep)
        loop = asyncio.create_task(service.stale_job_reaper_loop())
        await asyncio.wait_for(swept.wait(), 10)
        loop.cancel()

    asyncio.run(scenario())
