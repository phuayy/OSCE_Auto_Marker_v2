"""What may start on a session while another job is working on it.

A session can have a job working on it that does not own ``session.status``:
``export_clips`` (the user is in the timeline editor while clips are cut) and
``prepare_media`` (the player's poster and playable copy). Admission used to
read ``session.status`` alone, so a Re-run was admitted under a live export:
it wiped ``clipExport`` under the running job, which then crashed on
``None.update``, and an ``auto_crop`` began rewriting the clip list the export
was cutting.

The rule these tests pin: the job rows are the authority on "something is
working on this session". A job that rewrites the session (``process_session``,
``auto_crop``, ``export_clips``) occupies it, and nothing else that rewrites it
may start until that job is finished. ``prepare_media`` only adds the player's
files beside whatever runs, so it blocks nothing and is never destroyed by
what starts beside it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.core.exceptions import AppError
from app.services.container import create_container
from tests.test_session_maintenance import _init, _settings


async def _container(tmp_path: Path):
    container = create_container(_settings(tmp_path))
    await _init(container)

    async def _no_dispatch(_job) -> None:
        return None

    # Queue state only; no handler runs in these tests.
    container.jobs._dispatch = _no_dispatch  # type: ignore[method-assign]
    return container


def _long_session(video: Path, **extra: Any) -> dict[str, Any]:
    session = {
        "id": "long-1",
        "name": "Long recording",
        "status": "cropped",
        "workflow": "long",
        "files": {"video": {"fileName": video.name, "absolutePath": str(video)}},
        "outputs": {
            "videoClips": [
                {
                    "id": "clip-a",
                    "label": "Student A",
                    "isDraft": True,
                    "planId": "plan-1",
                    "exportIndex": 0,
                    "start": 0.0,
                    "end": 300.0,
                    "kind": "session",
                }
            ]
        },
    }
    session.update(extra)
    return session


def _export_record(job_id: str | None) -> dict[str, Any]:
    return {
        "planId": "plan-1",
        "status": "running",
        "scope": "plan",
        "clipIds": None,
        "total": 1,
        "completed": 0,
        "jobId": job_id,
    }


async def _session_with_live_export(container, video: Path) -> dict[str, Any]:
    await container.sessions.write(_long_session(video, clipExport=_export_record(None)))
    job = await container.jobs.enqueue("long-1", "export_clips", {"planId": "plan-1"}, auto_start=False)

    def attach(current: dict[str, Any]) -> None:
        current["clipExport"]["jobId"] = job["id"]

    await container.sessions.update("long-1", attach)
    return job


@pytest.mark.parametrize("door", ["rerun_session", "start_auto_crop", "start_processing"])
def test_a_run_is_refused_while_a_clip_export_job_is_in_progress(tmp_path, door) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        video = tmp_path / "long.mp4"
        video.write_bytes(b"x")
        export_job = await _session_with_live_export(container, video)
        before = await container.sessions.read("long-1")

        with pytest.raises(AppError) as excinfo:
            await getattr(container.session_maintenance, door)("long-1")

        assert excinfo.value.status_code == 409
        assert "clip export" in excinfo.value.message.lower()
        after = await container.sessions.read("long-1")
        # Nothing moved: the export keeps its progress record and the session
        # keeps the status the editor opened it in.
        assert after["clipExport"] == before["clipExport"]
        assert after["status"] == "cropped"
        assert after["outputs"]["videoClips"] == before["outputs"]["videoClips"]
        jobs = await container.jobs.list_jobs("long-1")
        assert [(job["id"], job["taskType"]) for job in jobs] == [(export_job["id"], "export_clips")]

        await container.shutdown()

    asyncio.run(_run())


def test_a_rerun_is_refused_when_an_export_plan_lands_while_it_is_being_admitted(tmp_path) -> None:
    """The export request writes its plan, then enqueues its job. A Re-run that
    read the session just before the plan landed, and checked the job table
    just before the job existed, must still not clear the plan."""

    async def _run() -> None:
        container = await _container(tmp_path)
        video = tmp_path / "long.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_long_session(video))

        original_read = container.sessions.read
        landed: dict[str, bool] = {"plan": False}

        async def read_then_export_plan_lands(session_id: str) -> dict[str, Any]:
            snapshot = await original_read(session_id)
            if not landed["plan"]:
                landed["plan"] = True

                def plan(current: dict[str, Any]) -> None:
                    current["clipExport"] = {**_export_record(None), "status": "queued"}

                await container.sessions.update(session_id, plan)
            return snapshot

        container.sessions.read = read_then_export_plan_lands  # type: ignore[method-assign]

        with pytest.raises(AppError) as excinfo:
            await container.session_maintenance.rerun_session("long-1")
        assert excinfo.value.status_code == 409

        container.sessions.read = original_read  # type: ignore[method-assign]
        after = await container.sessions.read("long-1")
        assert after["clipExport"]["planId"] == "plan-1"
        assert after["status"] == "cropped"
        assert await container.jobs.list_jobs("long-1") == []

        await container.shutdown()

    asyncio.run(_run())


def test_an_export_request_is_refused_while_the_sessions_own_run_is_queued(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        video = tmp_path / "long.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_long_session(video, status="queued"))
        await container.jobs.enqueue("long-1", "auto_crop", {"workflow": "long"}, auto_start=False)
        before = await container.sessions.read("long-1")

        async def duration(_path) -> float:
            return 600.0

        container.media.get_video_duration_seconds = duration  # type: ignore[method-assign]

        with pytest.raises(AppError) as excinfo:
            await container.clips.request_clip_export("long-1", [200.0], [], None)
        assert excinfo.value.status_code == 409

        with pytest.raises(AppError) as recrop_excinfo:
            await container.clips.request_clip_recrop("long-1", "clip-a", 10.0, 250.0)
        assert recrop_excinfo.value.status_code == 409

        after = await container.sessions.read("long-1")
        assert after["outputs"]["videoClips"] == before["outputs"]["videoClips"]
        assert after.get("clipExport") is None
        assert [job["taskType"] for job in await container.jobs.list_jobs("long-1")] == ["auto_crop"]

        await container.shutdown()

    asyncio.run(_run())


def test_an_export_request_is_refused_when_a_rerun_is_admitted_while_it_plans(tmp_path) -> None:
    """The export probes the video's duration between its checks and its plan
    write. A Re-run admitted in that window owns the session; the plan must not
    land on top of it."""

    async def _run() -> None:
        container = await _container(tmp_path)
        video = tmp_path / "long.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_long_session(video))
        before = await container.sessions.read("long-1")

        async def duration_while_a_rerun_lands(_path) -> float:
            await container.session_maintenance.rerun_session("long-1")
            return 600.0

        container.media.get_video_duration_seconds = duration_while_a_rerun_lands  # type: ignore[method-assign]

        with pytest.raises(AppError) as excinfo:
            await container.clips.request_clip_export("long-1", [200.0], [], None)
        assert excinfo.value.status_code == 409

        after = await container.sessions.read("long-1")
        assert after["status"] == "queued"
        assert after["outputs"]["videoClips"] == before["outputs"]["videoClips"]
        assert after.get("clipExport") is None
        assert [job["taskType"] for job in await container.jobs.list_jobs("long-1")] == ["auto_crop"]

        await container.shutdown()

    asyncio.run(_run())


def test_a_rerun_is_admitted_beside_prepare_media_and_keeps_the_playable_copy(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        settings = container.settings
        video = tmp_path / "source.mov"
        video.write_bytes(b"x")
        playback_dir = settings.paths.output_playback_dir / "std-1"
        playback_dir.mkdir(parents=True)
        playback = playback_dir / "std-1-playback.mp4"
        poster = playback_dir / "std-1-poster.jpg"
        playback.write_bytes(b"copy")
        poster.write_bytes(b"jpg")
        await container.sessions.write(
            {
                "id": "std-1",
                "name": "Standard",
                "status": "completed",
                "files": {
                    "video": {
                        "fileName": video.name,
                        "absolutePath": str(video),
                        "playback": {"absolutePath": str(playback)},
                        "poster": {"absolutePath": str(poster)},
                    }
                },
                "outputs": {},
            }
        )
        await container.jobs.enqueue("std-1", "prepare_media", {}, auto_start=False)

        result = await container.session_maintenance.rerun_session("std-1")

        assert result["job"]["taskType"] == "process_session"
        assert (await container.sessions.read("std-1"))["status"] == "queued"
        # The source video is kept by a re-run, and so is what was made from it.
        assert playback.exists()
        assert poster.exists()
        assert sorted(job["taskType"] for job in await container.jobs.list_jobs("std-1")) == [
            "prepare_media",
            "process_session",
        ]

        await container.shutdown()

    asyncio.run(_run())


def test_starting_an_upload_that_waited_to_be_started_reuses_its_waiting_job(tmp_path) -> None:
    """An upload completed with autoProcess off leaves its job waiting for the
    Start button. A waiting job is not one that occupies the session."""

    async def _run() -> None:
        container = await _container(tmp_path)
        video = tmp_path / "upload.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(
            {
                "id": "up-1",
                "name": "Uploaded",
                "status": "uploaded",
                "files": {"video": {"fileName": video.name, "absolutePath": str(video)}},
                "outputs": {},
            }
        )
        waiting = await container.jobs.create_waiting_job("up-1", "process_session", {})
        await container.jobs.enqueue("up-1", "prepare_media", {}, auto_start=False)

        result = await container.session_maintenance.start_processing("up-1")

        assert result["job"]["id"] == waiting["id"]
        assert (await container.sessions.read("up-1"))["status"] == "queued"

        await container.shutdown()

    asyncio.run(_run())


def test_the_queue_never_holds_two_occupying_jobs_for_one_session(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        video = tmp_path / "long.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_long_session(video))
        await container.jobs.enqueue("long-1", "export_clips", {"planId": "plan-1"}, auto_start=False)

        with pytest.raises(AppError) as excinfo:
            await container.jobs.enqueue("long-1", "auto_crop", {}, auto_start=False)
        assert excinfo.value.status_code == 409

        # A side task still queues beside it.
        await container.jobs.enqueue("long-1", "prepare_media", {}, auto_start=False)
        assert sorted(job["taskType"] for job in await container.jobs.list_jobs("long-1")) == [
            "export_clips",
            "prepare_media",
        ]

        await container.shutdown()

    asyncio.run(_run())


def test_a_finished_job_cannot_be_rerun_while_another_occupying_job_runs(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        video = tmp_path / "long.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_long_session(video))
        crop = await container.jobs.enqueue("long-1", "auto_crop", {}, auto_start=False)
        await container.jobs.cancel(crop["id"])
        await container.jobs.enqueue("long-1", "export_clips", {"planId": "plan-1"}, auto_start=False)

        with pytest.raises(AppError) as excinfo:
            await container.jobs.rerun(crop["id"])
        assert excinfo.value.status_code == 409
        assert (await container.jobs.read(crop["id"]))["status"] == "cancelled"

        await container.shutdown()

    asyncio.run(_run())
