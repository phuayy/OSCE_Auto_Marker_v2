"""Cancelling a job hands its session back (audit finding H1).

For the task types whose job drives ``session.status`` (``process_session``,
``auto_crop``), the queue mirrored a running job as ``processing`` and a queued
one as ``queued`` — and mirrored nothing for a cancelled one. A cancelled job
therefore left its session ``queued``/``processing`` with no active job row:
un-openable, ``/rerun`` and ``/process`` refused it as in flight, and only a
restart's reconciliation (or a delete) freed it. A session in flight must
always have a job row that can move it; a cancel is the queue ending that job,
so the queue settles the session it was driving.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.core.exceptions import AppError
from tests.test_pipeline_integrity import _queue
from tests.test_session_maintenance_failures import _container, _seed

REASON = "Job cancelled by API request."


@pytest.mark.parametrize("entry", ["start_processing", "rerun_session"])
def test_cancelling_a_queued_run_lets_the_session_be_rerun_without_a_restart(tmp_path, entry) -> None:
    async def _run() -> tuple[dict[str, Any], dict[str, Any]]:
        container = await _container(tmp_path)
        await _seed(container, tmp_path, status="failed" if entry == "rerun_session" else "uploaded")
        started = await getattr(container.session_maintenance, entry)("s1")
        job_id = str(started["job"]["id"])

        await container.jobs.cancel(job_id, REASON)
        cancelled = await container.sessions.read("s1")

        rerun = await container.session_maintenance.rerun_session("s1")
        await container.shutdown()
        return cancelled, rerun

    cancelled, rerun = asyncio.run(_run())

    assert cancelled["status"] == "cancelled"
    assert cancelled["error"] == REASON
    assert cancelled["job"]["status"] == "cancelled"
    assert rerun["job"] is not None and rerun["job"]["status"] == "queued"


class _BlockingPipeline:
    """A pipeline whose run only ends when it is cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.failed: list[str] = []

    async def process_session_by_id(self, _session_id: str, *, allow_processing: bool = False) -> dict[str, Any]:
        self.started.set()
        await asyncio.Event().wait()
        return {}

    async def mark_session_failed(self, session_id: str, _error: Exception) -> None:
        self.failed.append(session_id)


def test_cancelling_a_running_job_releases_its_session_and_it_stays_released(tmp_path) -> None:
    pipeline = _BlockingPipeline()
    service, sessions = _queue(tmp_path, pipeline)

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        await service.repository.initialize()
        await sessions.write({"id": "s1", "name": "S", "status": "queued", "createdAt": "2026-01-01T00:00:00Z"})
        job = await service.enqueue("s1", "process_session", {}, auto_start=True)
        await asyncio.wait_for(pipeline.started.wait(), timeout=5)
        assert (await sessions.read("s1"))["status"] == "processing"
        task = service._tasks.get(str(job["id"]))

        await service.cancel(str(job["id"]), REASON)
        if task is not None:
            with pytest.raises(asyncio.CancelledError):
                await task
        return await sessions.read("s1"), await service.repository.read(str(job["id"]))

    after_cancel, row = asyncio.run(scenario())

    assert row["status"] == "cancelled"
    assert after_cancel["status"] == "cancelled"
    assert after_cancel["error"] == REASON
    assert pipeline.failed == [], "a cancel is not a failure: no failure notification"


@pytest.mark.parametrize(
    ("status", "error"),
    [
        # The upload-abort path settles the session itself, then cancels.
        ("cancelled", "Upload aborted."),
        # The expired-upload sweep fails the session, then cancels.
        ("failed", "Upload expired before completion."),
        # A run that finished before the cancel landed keeps its result.
        ("completed", None),
    ],
)
def test_cancel_leaves_a_session_another_actor_already_settled(tmp_path, status, error) -> None:
    service, sessions = _queue(tmp_path, _BlockingPipeline())

    async def scenario() -> dict[str, Any]:
        await service.repository.initialize()
        await sessions.write(
            {"id": "s1", "name": "S", "status": status, "error": error, "createdAt": "2026-01-01T00:00:00Z"}
        )
        job = await service.enqueue("s1", "process_session", {}, auto_start=False)
        await service.cancel(str(job["id"]), REASON)
        return await sessions.read("s1")

    session = asyncio.run(scenario())
    assert session["status"] == status
    assert session.get("error") == error


def test_cancelling_a_waiting_upload_job_leaves_the_session_waiting(tmp_path) -> None:
    service, sessions = _queue(tmp_path, _BlockingPipeline())

    async def scenario() -> dict[str, Any]:
        await service.repository.initialize()
        await sessions.write(
            {"id": "s1", "name": "S", "status": "waiting_for_upload", "createdAt": "2026-01-01T00:00:00Z"}
        )
        job = await service.create_waiting_job("s1", "process_session", {})
        await service.cancel(str(job["id"]), REASON)
        return await sessions.read("s1")

    assert asyncio.run(scenario())["status"] == "waiting_for_upload"


def test_a_cancelled_session_is_not_refused_as_in_flight(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        await _seed(container, tmp_path, status="uploaded")
        started = await container.session_maintenance.start_processing("s1")
        with pytest.raises(AppError) as refused:
            await container.session_maintenance.start_processing("s1")
        assert refused.value.status_code == 409
        await container.jobs.cancel(str(started["job"]["id"]), REASON)
        again = await container.session_maintenance.start_processing("s1")
        assert again["job"]["status"] == "queued"
        await container.shutdown()

    asyncio.run(_run())
