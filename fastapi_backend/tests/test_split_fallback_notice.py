"""The clip list itself says that its boundaries are bell sounds standing in for
a person detection that failed, so the notice ends with that list, not with the
steps of whichever run came last."""

from __future__ import annotations

import asyncio

from app.schemas.uploads import CompleteUploadRequest
from tests.fixtures.local_upload import settled
from tests.test_joined_upload import _container, _joined_upload

BELLS = [{"start": 0, "end": 50}, {"start": 50, "end": 100}]


def _flags(container, session) -> list[bool]:
    return [clip["bellFallback"] for clip in container.sessions.public_session(session)["outputs"]["videoClips"]]


def test_the_notice_belongs_to_the_clip_list(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(
            container, bodies=[b"a" * 40], workflow="long", segmentation="person"
        )
        await container.async_uploads.complete(upload_id, CompleteUploadRequest(autoProcess=True))
        await settled(container, session_id)

        async def duration(_path):
            return 100.0

        async def fail(*_args, **_kwargs):
            raise RuntimeError("no weights at D:/models")

        async def person(*_args, **_kwargs):
            return {"clipRanges": BELLS, "source": {"type": "person"}}

        async def bells(*_args, **_kwargs):
            return {"clipRanges": BELLS, "source": {"type": "bells"}}

        async def split(*, persons, sounds) -> None:
            container.media.detect_person_clip_ranges_with_python = persons
            container.clips._run_bell_segmentation = sounds
            jobs = await container.jobs.list_jobs(session_id)
            job = next(j for j in jobs if j["taskType"] == "auto_crop" and j["status"] == "queued")
            while (await container.jobs.repository.read(job["id"]))["status"] == "queued":
                await container.jobs._execute_job(job["id"])

        async def flags() -> list[bool]:
            return _flags(container, await container.sessions.read(session_id))

        container.media.get_video_duration_seconds = duration
        container.jobs._dispatch = lambda _job: asyncio.sleep(0)
        await split(persons=fail, sounds=bells)
        assert await flags() == [True, True]
        public = container.sessions.public_session(await container.sessions.read(session_id))
        assert "D:/models" not in str(public), "the reason may name server paths"

        # A re-run that is cancelled, or fails, leaves this clip list on screen.
        await container.session_maintenance.rerun_session(session_id)
        queued = next(j for j in await container.jobs.list_jobs(session_id) if j["status"] == "queued")
        await container.jobs.cancel(queued["id"], "Cancelled.")
        assert await flags() == [True, True]
        await container.session_maintenance.rerun_session(session_id)
        await split(persons=fail, sounds=fail)
        assert (await container.sessions.read(session_id))["status"] == "failed"
        assert await flags() == [True, True]

        # Moving one boundary leaves the others where the bells put them.
        clip_id = (await container.sessions.read(session_id))["outputs"]["videoClips"][0]["id"]
        await container.clips.request_clip_recrop(session_id, clip_id, 5, 50)
        assert await flags() == [True, True]

        # A split that detected people replaces the list, and the notice with it.
        await container.session_maintenance.rerun_session(session_id)
        await split(persons=person, sounds=fail)
        assert await flags() == [False, False]
        await container.session_maintenance.rerun_session(session_id)
        await split(persons=fail, sounds=bells)
        assert await flags() == [True, True]

        # So do boundaries the user placed and exported.
        exported = await container.clips.request_clip_export(session_id, [40.0], ["Ann", "Ben"])
        assert [clip["bellFallback"] for clip in exported["session"]["outputs"]["videoClips"]] == [False, False]
        assert await flags() == [False, False]
        await container.shutdown()

    asyncio.run(_run())


def test_a_clip_with_no_recorded_source_carries_no_notice(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        clips = [{"id": "a"}, {"id": "b", "source": None}, {"id": "c", "source": {"type": "bells"}}]
        assert _flags(container, {"id": "s", "outputs": {"videoClips": clips}}) == [False, False, False]
        await container.shutdown()

    asyncio.run(_run())
