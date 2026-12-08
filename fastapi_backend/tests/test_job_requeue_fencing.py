"""A requeue only ever takes a row from the run that provably lost it (F1).

Two residual races survived the per-claim lease (H2):

* A failure that will be retried used to be recorded as ``failed`` first and
  requeued in a second write. In between, a ``failed`` row looked final to
  everyone else, and a duplicate Hatchet run's retry preparation requeued and
  claimed it. The failing run then found the row "not queued", failed the
  session and told Hatchet to stop, while the duplicate ran the pipeline.
* The stale-job reaper judged staleness when it scanned. A heartbeat from the
  same live run landing between the scan and the requeue still lost the row,
  and the reaper redispatched a job that was executing.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.core.exceptions import AppError
from app.services.job_queue_service import FinalJobFailure, JobQueueService
from tests.test_job_duplicate_run import _StealingPipeline, _age_lock, _queued, _running_under
from tests.test_job_queue_hatchet_cancel import make_service
from tests.test_job_queue_hatchet_dispatch import _event_types


def _when_failure_is_recorded(service: JobQueueService, act) -> None:
    """Run ``act(job_id)`` right after the job's ``failed`` event is written:
    the moment the failing run has reported its outcome and anyone else may
    read the row."""
    original = service.repository.append_event
    fired: list[bool] = []

    async def spy(job_id: str, event_type: str, *args: Any, **kwargs: Any) -> None:
        await original(job_id, event_type, *args, **kwargs)
        if event_type == "failed" and not fired:
            fired.append(True)
            await act(job_id)

    service.repository.append_event = spy  # type: ignore[method-assign]


# --- F1a: a retrying failure is never visible as ``failed`` --------------------


def test_a_duplicate_run_cannot_turn_a_retrying_failure_into_a_failed_session(tmp_path) -> None:
    service = make_service(tmp_path)  # hatchet backend
    duplicate: dict[str, Any] = {}

    async def duplicate_run(job_id: str) -> None:
        # A second Hatchet run for the same job (an overlapping redispatch)
        # starts its retry attempt now.
        await service.prepare_hatchet_retry_attempt(job_id, retry_count=1)
        claim = await service.repository.claim_queued(job_id, "worker-B")
        duplicate["claimed"] = claim.claimed

    _when_failure_is_recorded(service, duplicate_run)

    async def scenario():
        job_id = await _queued(service)

        async def nothing() -> None:
            return None

        pipeline = _StealingPipeline(nothing, RuntimeError("transient boom"))
        service.bind_handlers(pipeline=pipeline, clips=object())
        with pytest.raises(Exception) as raised:
            await service.run_job(job_id, raise_on_error=True)
        return raised.value, pipeline, await service.repository.read(job_id)

    raised, pipeline, row = asyncio.run(scenario())

    # The failing run asked Hatchet for its retry; it did not give up.
    assert not isinstance(raised, FinalJobFailure), f"the retrying run gave up: {raised!r}"
    assert pipeline.failed_sessions == [], "the session was failed while a retry of its job was running"
    # The duplicate legitimately picked the requeued row up.
    assert duplicate.get("claimed") is True
    assert row["status"] == "running" and row["lockedBy"].startswith("worker-B/")


def test_a_failure_the_local_runner_will_retry_cannot_be_rerun_as_finished(tmp_path) -> None:
    """Locally the runner retries; until it does, the job is still in flight,
    so a manual rerun is refused like any in-flight job's."""
    service = make_service(tmp_path, job_queue_backend="local")
    refusals: list[AppError] = []

    async def manual_rerun(job_id: str) -> None:
        try:
            await service.rerun(job_id)
        except AppError as error:
            refusals.append(error)

    _when_failure_is_recorded(service, manual_rerun)

    async def scenario():
        job_id = await _queued(service)

        async def nothing() -> None:
            return None

        service.bind_handlers(pipeline=_StealingPipeline(nothing, RuntimeError("transient boom")), clips=object())
        await service.run_job(job_id)
        return await service.repository.read(job_id)

    row = asyncio.run(scenario())

    assert [error.status_code for error in refusals] == [409]
    assert row["status"] == "queued" and row["attempts"] == 1


def test_a_failed_row_is_final_for_a_late_hatchet_retry(tmp_path) -> None:
    """``failed`` now only ever means "no retry follows", so a Hatchet retry
    that still lands (best-effort cancel, a stray duplicate) leaves it alone."""
    service = make_service(tmp_path)

    async def scenario():
        job_id, lease = await _running_under(service, "worker-A")
        await service.repository.mark_failed(job_id, "permanent", lease=lease)
        await service.prepare_hatchet_retry_attempt(job_id, retry_count=1)
        return await service.repository.read(job_id), await _event_types(service, job_id)

    row, events = asyncio.run(scenario())
    assert row["status"] == "failed" and row["error"] == "permanent"
    assert "retry_prepared" not in events


# --- F1b: the reaper's requeue re-judges staleness at write time ---------------


def test_the_reaper_leaves_a_row_whose_heartbeat_lands_after_its_scan(tmp_path, monkeypatch) -> None:
    service = make_service(tmp_path)
    dispatched: list[str] = []

    async def fake_dispatch(job: dict[str, Any]) -> None:
        dispatched.append(str(job["id"]))

    monkeypatch.setattr(service, "_dispatch", fake_dispatch)

    async def scenario():
        job_id, lease = await _running_under(service, "worker-A")
        await _age_lock(service, job_id, minutes=30)
        scan = service.repository.list_stale_running

        async def scan_then_heartbeat(older_than_seconds: int) -> list[dict[str, Any]]:
            stale = await scan(older_than_seconds)
            # The live run's heartbeat lands after the scan saw it as stale
            # (the database came back after an outage, a blocked loop resumed).
            assert await service.repository.touch_heartbeat(job_id, lease)
            return stale

        service.repository.list_stale_running = scan_then_heartbeat  # type: ignore[method-assign]
        reaped = await service.reap_stale_jobs()
        return reaped, lease, await service.repository.read(job_id), await _event_types(service, job_id)

    reaped, lease, row, events = asyncio.run(scenario())

    assert reaped == []
    assert row["status"] == "running" and row["lockedBy"] == lease
    assert dispatched == []
    assert "reaped_stale" not in events


def test_the_reaper_still_requeues_a_row_that_stayed_stale(tmp_path, monkeypatch) -> None:
    service = make_service(tmp_path)
    monkeypatch.setattr(service, "_dispatch", lambda _job: asyncio.sleep(0))

    async def scenario():
        job_id, _ = await _running_under(service, "worker-A")
        await _age_lock(service, job_id, minutes=30)
        return job_id, await service.reap_stale_jobs(), await service.repository.read(job_id)

    job_id, reaped, row = asyncio.run(scenario())
    assert reaped == [job_id]
    assert row["status"] == "queued" and row["lockedBy"] is None
