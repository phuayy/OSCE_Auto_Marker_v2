"""A job that hands its session on: ``stitch_recording`` queues the successors
while it still occupies the session, and finishing afterwards does not take the
session's job record back from them."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pytest

from app.core.config import Settings
from app.core.exceptions import AppError
from app.database.orm import OrmDatabase
from app.domain.enums import TaskType
from app.repositories.job_repository import JobRepository
from app.services.event_service import EventService
from app.services.job_queue_service import JobQueueService
from app.services.job_tasks import get_task_spec, occupies_session, session_busy_message
from tests.fixtures.session_store import SessionUpdateMixin


class FakeSessions(SessionUpdateMixin):
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def read(self, session_id: str) -> dict[str, Any]:
        if session_id not in self.rows:
            raise FileNotFoundError(session_id)
        return copy.deepcopy(self.rows[session_id])

    async def write(self, session: dict[str, Any]) -> None:
        self.rows[str(session["id"])] = copy.deepcopy(session)


def _service(tmp_path) -> tuple[JobQueueService, FakeSessions]:
    settings = Settings(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", scorer_python_bin="python")
    sessions = FakeSessions()
    service = JobQueueService(
        settings, JobRepository(OrmDatabase(tmp_path / "osce.sqlite3")), EventService(settings), sessions, storage=None
    )
    return service, sessions


def test_stitch_recording_is_a_status_owning_occupying_main_lane_task() -> None:
    spec = get_task_spec(TaskType.STITCH_RECORDING)
    assert spec.owns_session_status and spec.mirrors_session_job and spec.occupies_session
    assert spec.activity == "Joining recordings"
    assert spec.lane == "main"


def test_the_stitch_job_may_queue_its_successors_but_nothing_else_may(tmp_path) -> None:
    async def scenario() -> None:
        service, _ = _service(tmp_path)
        await service.repository.initialize()
        await service.enqueue("s1", TaskType.STITCH_RECORDING, {}, auto_start=False)

        # Every door still refuses while the join runs.
        for task in (TaskType.PROCESS_SESSION, TaskType.AUTO_CROP, TaskType.EXPORT_CLIPS):
            with pytest.raises(AppError) as refused:
                await service.enqueue("s1", task, {}, auto_start=False)
            assert refused.value.status_code == 409
            assert session_busy_message(TaskType.STITCH_RECORDING) in refused.value.message
        with pytest.raises(AppError):
            await service.ensure_session_unoccupied("s1")

        # The job handing the session on is the one exception.
        await service.ensure_session_unoccupied("s1", handoff_from=TaskType.STITCH_RECORDING)
        main = await service.enqueue(
            "s1", TaskType.PROCESS_SESSION, {}, auto_start=False, handoff_from=TaskType.STITCH_RECORDING
        )
        assert main["taskType"] == TaskType.PROCESS_SESSION

    asyncio.run(scenario())


def test_the_exception_covers_only_the_named_task_type(tmp_path) -> None:
    async def scenario() -> None:
        service, _ = _service(tmp_path)
        await service.repository.initialize()
        await service.enqueue("s1", TaskType.EXPORT_CLIPS, {}, auto_start=False)
        assert occupies_session(TaskType.EXPORT_CLIPS)
        with pytest.raises(AppError):
            await service.enqueue(
                "s1", TaskType.PROCESS_SESSION, {}, auto_start=False, handoff_from=TaskType.STITCH_RECORDING
            )

    asyncio.run(scenario())


JOINED = {"files": {"video": {"fileName": "joined.mp4", "stitch": {"method": "copy"}}}}


@pytest.mark.parametrize("status", ["queued", "running", "succeeded", "cancelled"])
def test_once_handed_on_the_stitch_job_never_takes_the_session_back(tmp_path, status) -> None:
    """A retry, or a manual rerun, of a join that is already the session's video
    must not pull the session (status or job record) back from its successor."""

    async def scenario() -> None:
        service, sessions = _service(tmp_path)
        await service.repository.initialize()
        sessions.rows["s1"] = {"id": "s1", "status": "queued", **copy.deepcopy(JOINED)}
        stitch = await service.enqueue("s1", TaskType.STITCH_RECORDING, {}, auto_start=False)
        successor = await service.enqueue(
            "s1", TaskType.PROCESS_SESSION, {}, auto_start=False, handoff_from=TaskType.STITCH_RECORDING
        )
        sessions.rows["s1"]["job"] = service.public_job(successor)

        await service._sync_session_job({**stitch, "status": status})

        assert sessions.rows["s1"]["job"]["id"] == successor["id"]
        assert sessions.rows["s1"]["status"] == "queued"

    asyncio.run(scenario())


def test_handed_on_without_a_successor_keeps_only_its_own_record_current(tmp_path) -> None:
    """``autoProcess`` off: the stitch job stays ``session.job``, and its rerun
    refreshes that record without moving an ``uploaded`` session in flight."""

    async def scenario() -> None:
        service, sessions = _service(tmp_path)
        await service.repository.initialize()
        sessions.rows["s1"] = {"id": "s1", "status": "uploaded", **copy.deepcopy(JOINED)}
        stitch = await service.enqueue("s1", TaskType.STITCH_RECORDING, {}, auto_start=False)
        sessions.rows["s1"]["job"] = service.public_job(stitch)

        for status in ("running", "succeeded"):
            await service._sync_session_job({**stitch, "status": status})
            assert sessions.rows["s1"]["job"]["status"] == status
            assert sessions.rows["s1"]["status"] == "uploaded"

    asyncio.run(scenario())


def test_a_failure_after_the_hand_off_does_not_fail_the_session(tmp_path) -> None:
    async def scenario() -> None:
        service, sessions = _service(tmp_path)
        sessions.rows["s1"] = {"id": "s1", "status": "queued", **copy.deepcopy(JOINED)}
        error = AppError("bucket unreachable", status_code=503)

        await service._fail_session("s1", error, "bucket unreachable", task_type=TaskType.STITCH_RECORDING)
        assert sessions.rows["s1"]["status"] == "queued"

        # Before the hand-off the join's failure is the session's.
        sessions.rows["s1"]["files"] = {"video": None, "videoParts": [{"fileName": "a.mp4"}]}
        await service._fail_session("s1", error, "bucket unreachable", task_type=TaskType.STITCH_RECORDING)
        assert sessions.rows["s1"]["status"] == "failed"

    asyncio.run(scenario())


def test_a_cancelled_job_the_session_no_longer_points_at_is_not_mirrored(tmp_path) -> None:
    async def scenario() -> None:
        service, sessions = _service(tmp_path)
        await service.repository.initialize()
        sessions.rows["s1"] = {"id": "s1", "status": "queued"}
        older = await service.enqueue("s1", TaskType.PROCESS_SESSION, {}, auto_start=False)
        await service.repository.mark_cancelled(older["id"], "cancelled")
        newer = await service.enqueue("s1", TaskType.PROCESS_SESSION, {}, auto_start=False)
        sessions.rows["s1"]["job"] = service.public_job(newer)

        await service._sync_session_job({**older, "status": "cancelled"})

        assert sessions.rows["s1"]["job"]["id"] == newer["id"]
        assert sessions.rows["s1"]["status"] == "queued"

    asyncio.run(scenario())


def test_a_succeeded_job_the_session_still_points_at_is_mirrored(tmp_path) -> None:
    async def scenario() -> None:
        service, sessions = _service(tmp_path)
        await service.repository.initialize()
        sessions.rows["s1"] = {"id": "s1", "status": "uploaded"}
        stitch = await service.enqueue("s1", TaskType.STITCH_RECORDING, {}, auto_start=False)
        sessions.rows["s1"]["job"] = service.public_job(stitch)

        await service._sync_session_job({**stitch, "status": "succeeded"})

        assert sessions.rows["s1"]["job"]["status"] == "succeeded"
        assert sessions.rows["s1"]["status"] == "uploaded"

    asyncio.run(scenario())
