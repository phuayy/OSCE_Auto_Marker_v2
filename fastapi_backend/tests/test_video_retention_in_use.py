"""The video-retention sweep never deletes a source video something is using.

``purge_expired_video`` used to read the session, delete the file, and only
then record ``purgedAt``. Nothing in that sequence asked whether a run was
reading the video, and nothing stopped a run being admitted between the read
and the delete: an old recording that was re-run, or whose clips were being
exported, lost its source mid-job.

The purge is now admitted the way a run is: one ``SessionService.update``
mutator claims the video (``purgedAt``) only when nothing is using it, and
every path that queues work on the source refuses a claimed video inside its
own admission write. Whichever write lands first wins; the other sees it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.core.exceptions import AppError
from app.services.container import create_container
from tests.test_session_maintenance import _init, _settings_with_retention

OLD = "2020-01-01T00:00:00Z"


async def _container(tmp_path: Path):
    container = create_container(_settings_with_retention(tmp_path, retention_days=365))
    await _init(container)

    async def _noop_dispatch(_job) -> None:
        return None

    container.jobs._dispatch = _noop_dispatch  # type: ignore[method-assign]
    return container


async def _seed_old_session(container, tmp_path: Path, session_id: str, **fields) -> Path:
    video = tmp_path / f"{session_id}.mp4"
    video.write_text("x", encoding="utf-8")
    video_record = {"fileName": video.name, "absolutePath": str(video), "url": f"/media/{video.name}"}
    video_record.update(fields.pop("video", {}))
    session = {
        "id": session_id,
        "name": f"Session {session_id}",
        "status": "completed",
        "createdAt": OLD,
        "files": {"video": video_record},
        "outputs": {},
    }
    session.update(fields)
    await container.sessions.write(session)
    return video


async def _assert_video_kept(container, session_id: str, video: Path) -> None:
    assert video.exists(), "retention deleted a source video that was in use"
    reloaded = await container.sessions.read(session_id)
    assert reloaded["files"]["video"]["absolutePath"] == str(video)
    assert not reloaded["files"]["video"].get("purgedAt")


@pytest.mark.parametrize("status", ["queued", "processing"])
def test_sweep_keeps_the_video_of_a_session_whose_run_is_in_flight(tmp_path, status) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        video = await _seed_old_session(container, tmp_path, "old-rerun", status=status)

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 0
        await _assert_video_kept(container, "old-rerun", video)
        await container.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize("export_status", ["queued", "running"])
def test_sweep_keeps_the_video_while_its_clips_are_being_exported(tmp_path, export_status) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        video = await _seed_old_session(
            container,
            tmp_path,
            "old-long",
            status="cropped",
            workflow="long",
            clipExport={"planId": "p1", "status": export_status, "scope": "plan", "total": 3, "completed": 1},
        )

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 0
        await _assert_video_kept(container, "old-long", video)
        await container.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize("media_status", ["queued", "running"])
def test_sweep_keeps_the_video_while_a_playable_copy_is_being_made(tmp_path, media_status) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        video = await _seed_old_session(
            container, tmp_path, "old-hevc", video={"media": {"status": media_status, "error": None}}
        )

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 0
        await _assert_video_kept(container, "old-hevc", video)
        await container.shutdown()

    asyncio.run(_run())


def test_sweep_keeps_the_video_while_a_job_for_the_session_is_still_active(tmp_path) -> None:
    """The job row is the authority, not the session's own record: an export
    whose first attempt failed reads ``clipExport.status == failed`` while its
    retry waits in the queue, and that retry will cut from this video."""

    async def _run() -> None:
        container = await _container(tmp_path)
        video = await _seed_old_session(
            container,
            tmp_path,
            "old-retry",
            status="cropped",
            workflow="long",
            clipExport={"planId": "p1", "status": "failed", "scope": "plan", "error": "transient"},
        )
        await container.jobs.enqueue("old-retry", "export_clips", {"planId": "p1", "scope": "plan"})

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 0
        await _assert_video_kept(container, "old-retry", video)
        await container.shutdown()

    asyncio.run(_run())


class _StorageThatRequestsWorkMeanwhile:
    """``delete_committed_object`` is a network call on GCS: real time in which
    a request can land. This double runs one such request in that window."""

    def __init__(self, admit) -> None:
        self.admit = admit
        self.refusal: Exception | None = None
        self.admitted = False

    async def delete_committed_object(self, _storage_ref: dict) -> bool:
        try:
            await self.admit()
            self.admitted = True
        except AppError as error:
            self.refusal = error
        return True


@pytest.mark.parametrize(
    "start",
    [
        pytest.param(lambda c, sid: c.session_maintenance.start_processing(sid), id="start_processing"),
        pytest.param(lambda c, sid: c.session_maintenance.rerun_session(sid), id="rerun_session"),
        pytest.param(lambda c, sid: c.session_maintenance.request_media_preparation(sid), id="prepare_media"),
    ],
)
def test_work_requested_while_the_video_is_being_purged_is_refused(tmp_path, start) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        session_id = "old-uploaded"
        video = await _seed_old_session(
            container,
            tmp_path,
            session_id,
            status="uploaded",
            video={"storageRef": {"provider": "gcs", "bucket": "b", "key": "k"}},
        )
        storage = _StorageThatRequestsWorkMeanwhile(lambda: start(container, session_id))
        container.session_maintenance.storage = storage

        purged = await container.session_maintenance.run_video_retention_sweep()

        # The purge won, so the work must have been refused: never a queued
        # run, or a queued side task, pointed at a video that is now gone.
        assert purged == 1
        assert not video.exists()
        assert not storage.admitted, "work was admitted against a video being deleted"
        assert isinstance(storage.refusal, AppError)
        assert storage.refusal.status_code == 409
        reloaded = await container.sessions.read(session_id)
        assert reloaded["status"] == "uploaded"
        assert reloaded["files"]["video"]["purgedAt"]
        assert await container.jobs.list_jobs(session_id) == []
        await container.shutdown()

    asyncio.run(_run())


def test_a_clip_export_whose_plan_lands_after_the_purge_is_refused(tmp_path) -> None:
    """The export reads the session, probes the video, then writes its plan.
    A purge that commits in between must stop the plan write — not leave an
    ``export_clips`` job queued against a deleted source."""

    async def _run() -> None:
        container = await _container(tmp_path)
        session_id = "old-split"
        video = await _seed_old_session(container, tmp_path, session_id, status="cropped", workflow="long")

        async def duration_while_the_sweep_runs(_path) -> float:
            await container.session_maintenance.run_video_retention_sweep()
            return 600.0

        container.media.get_video_duration_seconds = duration_while_the_sweep_runs  # type: ignore[method-assign]

        with pytest.raises(AppError) as excinfo:
            await container.clips.request_clip_export(session_id, [300.0], ["A", "B"])

        assert excinfo.value.status_code == 409
        assert not video.exists()
        reloaded = await container.sessions.read(session_id)
        assert not reloaded.get("clipExport")
        assert await container.jobs.list_jobs(session_id) == []
        await container.shutdown()

    asyncio.run(_run())


def test_a_purge_interrupted_after_its_claim_is_finished_by_the_next_sweep(tmp_path) -> None:
    """A process killed between claiming the video and deleting it leaves
    ``purgedAt`` set beside a file still on disk. The next sweep finishes the
    job, and nothing can start a run on that video meanwhile."""

    async def _run() -> None:
        container = await _container(tmp_path)
        session_id = "old-half-purged"
        video = await _seed_old_session(
            container, tmp_path, session_id, video={"purgedAt": "2026-01-01T00:00:00Z"}
        )

        with pytest.raises(AppError) as excinfo:
            await container.session_maintenance.start_processing(session_id)
        assert excinfo.value.status_code == 409

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 1
        assert not video.exists()
        reloaded = await container.sessions.read(session_id)
        assert reloaded["files"]["video"]["absolutePath"] is None
        assert reloaded["files"]["video"]["purgedAt"] == "2026-01-01T00:00:00Z"
        await container.shutdown()

    asyncio.run(_run())
