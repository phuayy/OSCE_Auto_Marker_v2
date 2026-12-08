"""``POST /api/jobs/{id}/rerun`` respects the video-retention claim (F1).

Every door that queues work on a session's source video refuses one the
retention sweep has claimed (``files.video.purgedAt``) inside its own
admission write. A job rerun is such a door: it used to requeue the row with
no look at the video, so a rerun of a purged session's job moved it back to
``queued`` and the run then failed on a missing source, and a rerun landing
while the sweep was deleting the file ran against a video being removed.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.core.exceptions import AppError
from tests.test_video_retention_in_use import (
    OLD,
    _container,
    _seed_old_session,
    _StorageThatRequestsWorkMeanwhile,
)


async def _finished_job(container, session_id: str, task_type: str) -> str:
    job = await container.jobs.enqueue(session_id, task_type, {}, auto_start=False)
    claim = await container.jobs.repository.claim_queued(str(job["id"]), "worker-1")
    await container.jobs.repository.mark_succeeded(str(job["id"]), lease=claim.lease)
    return str(job["id"])


@pytest.mark.parametrize("task_type", ["process_session", "auto_crop", "prepare_media"])
def test_rerunning_a_job_of_a_purged_session_is_refused(tmp_path: Path, task_type: str) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        session_id = "old-purged"
        await _seed_old_session(
            container, tmp_path, session_id, status="completed", video={"absolutePath": None, "purgedAt": OLD}
        )
        job_id = await _finished_job(container, session_id, task_type)

        with pytest.raises(AppError) as refused:
            await container.jobs.rerun(job_id)

        assert refused.value.status_code == 409
        assert (await container.jobs.repository.read(job_id))["status"] == "succeeded"
        assert (await container.sessions.read(session_id))["status"] == "completed"
        await container.shutdown()

    asyncio.run(_run())


def test_a_job_rerun_landing_while_the_video_is_deleted_is_refused(tmp_path: Path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        session_id = "old-done"
        video = await _seed_old_session(
            container,
            tmp_path,
            session_id,
            status="completed",
            video={"storageRef": {"provider": "gcs", "bucket": "b", "key": "k"}},
        )
        job_id = await _finished_job(container, session_id, "process_session")
        storage = _StorageThatRequestsWorkMeanwhile(lambda: container.jobs.rerun(job_id))
        container.session_maintenance.storage = storage

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 1
        assert not video.exists()
        assert not storage.admitted, "a job was requeued against a video being deleted"
        assert isinstance(storage.refusal, AppError) and storage.refusal.status_code == 409
        assert (await container.jobs.repository.read(job_id))["status"] == "succeeded"
        assert (await container.sessions.read(session_id))["status"] == "completed"
        await container.shutdown()

    asyncio.run(_run())


def test_rerunning_a_job_of_a_session_whose_video_is_kept_still_works(tmp_path: Path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        session_id = "fresh"
        await _seed_old_session(container, tmp_path, session_id, status="completed")
        job_id = await _finished_job(container, session_id, "process_session")

        rerun = await container.jobs.rerun(job_id)

        assert rerun["status"] == "queued"
        await container.shutdown()

    asyncio.run(_run())
