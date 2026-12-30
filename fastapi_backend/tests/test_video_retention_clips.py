"""Video retention covers a long recording's clips, not only its upload.

A long recording's exported clips are cut from its video: the same faces and
voices, and most of the disk. The sweep used to delete the upload and leave
every MP4 under ``clips/<session>/`` on disk, so a recording past its retention
window kept nearly all of its footage, and a clip of it could still be assessed.

The purge now takes the recording's whole footage. A clip child's video *is*
one of those clips, so the sweep claims the child's video record the same way
it claims the upload (``purgedAt``): nothing ever deletes a clip that a child
record still names as a live video, and every path that would start work on a
claimed video refuses it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.core.exceptions import AppError
from app.domain.sessions import IN_FLIGHT_STATUSES
from tests.test_video_retention_in_use import (
    OLD,
    _StorageThatRequestsWorkMeanwhile,
    _container,
    _seed_old_session,
)

PARENT = "old-long"
PLAN = "plan-2"


def _clip_dir(container, session_id: str = PARENT) -> Path:
    return container.settings.paths.output_clips_dir / session_id


def _write_clip(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"clip footage")
    return path


async def _seed_long_recording(container, tmp_path: Path, **fields) -> dict[str, Path]:
    """A long recording past retention, split into two clips under plan-2.

    Also on disk, as a real deployment leaves them: a superseded plan's
    directory and a pre-plan clip under its flat legacy name.
    """
    clips_root = _clip_dir(container)
    clip_1 = _write_clip(clips_root / PLAN / "clip-1.mp4")
    clip_2 = _write_clip(clips_root / PLAN / "clip-2.mp4")
    superseded = _write_clip(clips_root / "plan-1" / "clip-1.mp4")
    legacy = _write_clip(clips_root / f"{PARENT}-clip-1.mp4")
    case_study = tmp_path / "case.pdf"
    case_study.write_bytes(b"%PDF-1.4")
    clips = [
        {
            "id": f"c{index}",
            "label": f"Student {index}",
            "kind": "session",
            "start": float(index * 100),
            "end": float(index * 100 + 90),
            "planId": PLAN,
            "exportIndex": index - 1,
            "fileName": path.name,
            "absolutePath": str(path),
            "url": f"/media/clips/{PARENT}/{PLAN}/{path.name}",
            "isDraft": False,
        }
        for index, path in ((1, clip_1), (2, clip_2))
    ]
    video = await _seed_old_session(
        container,
        tmp_path,
        PARENT,
        status="cropped",
        workflow="long",
        outputs={"videoClips": clips},
        **fields,
    )
    session = await container.sessions.read(PARENT)

    def add_case_study(current):
        current["files"]["caseStudy"] = {"fileName": "case.pdf", "absolutePath": str(case_study)}
        return None

    await container.sessions.update(PARENT, add_case_study)
    assert session["outputs"]["videoClips"]
    return {"video": video, "clip_1": clip_1, "clip_2": clip_2, "superseded": superseded, "legacy": legacy}


async def _seed_clip_child(container, tmp_path: Path, clip: Path, *, child_id: str = "child-1", **fields) -> Path:
    """A finished assessment of clip c1: its video is the parent's clip MP4."""
    scores = tmp_path / f"{child_id}-scores.json"
    scores.write_text("{}", encoding="utf-8")
    child = {
        "id": child_id,
        "name": f"{child_id} assessment",
        "status": "completed",
        "createdAt": OLD,
        "parentSessionId": PARENT,
        "clipSource": {"clipId": "c1", "label": "Student 1", "planId": PLAN, "fileName": clip.name, "revision": 0},
        "files": {"video": {"fileName": clip.name, "absolutePath": str(clip), "url": f"/media/clips/{PARENT}/{PLAN}/{clip.name}"}},
        "outputs": {"scores": {"absolutePath": str(scores)}},
    }
    child.update(fields)
    await container.sessions.write(child)
    return scores


def test_purging_a_long_recording_deletes_every_clip_cut_from_it(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        files = await _seed_long_recording(container, tmp_path)

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 1
        for name, path in files.items():
            assert not path.exists(), f"retention left the recording's {name} footage on disk"
        assert not _clip_dir(container).exists()
        reloaded = await container.sessions.read(PARENT)
        assert reloaded["files"]["video"]["absolutePath"] is None
        # The clip list stays — labels and ranges are the record of the split —
        # but no clip names a file any more.
        clips = reloaded["outputs"]["videoClips"]
        assert [clip["label"] for clip in clips] == ["Student 1", "Student 2"]
        assert [(clip["start"], clip["end"]) for clip in clips] == [(100.0, 190.0), (200.0, 290.0)]
        assert all(clip.get("absolutePath") is None and clip.get("url") is None for clip in clips)
        # Done is done: the next sweep finds nothing.
        assert await container.session_maintenance.run_video_retention_sweep() == 0
        await container.shutdown()

    asyncio.run(_run())


def test_a_clip_childs_video_is_retired_with_the_recording_and_its_marks_kept(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        files = await _seed_long_recording(container, tmp_path)
        scores = await _seed_clip_child(container, tmp_path, files["clip_1"])

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 1
        assert not files["clip_1"].exists()
        child = await container.sessions.read("child-1")
        # Never a live record pointing at a deleted file: the child says its
        # video went under the policy, the way the recording does.
        assert child["files"]["video"]["absolutePath"] is None
        assert child["files"]["video"]["purgedAt"]
        assert child["status"] == "completed"
        assert child["outputs"]["scores"]["absolutePath"] == str(scores)
        assert scores.exists()
        with pytest.raises(AppError) as excinfo:
            await container.session_maintenance.rerun_session("child-1")
        assert excinfo.value.status_code == 409
        await container.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize("busy", ["child_in_flight", "child_job_active"])
def test_a_recording_whose_clip_child_is_busy_keeps_all_its_footage(tmp_path, busy) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        files = await _seed_long_recording(container, tmp_path)
        if busy == "child_in_flight":
            await _seed_clip_child(container, tmp_path, files["clip_1"], status="processing")
        else:
            await _seed_clip_child(container, tmp_path, files["clip_1"])
            await container.jobs.enqueue("child-1", "prepare_media", {})

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 0
        for name, path in files.items():
            assert path.exists(), f"retention deleted the {name} footage while a clip child was using it"
        parent = await container.sessions.read(PARENT)
        child = await container.sessions.read("child-1")
        assert parent["files"]["video"]["absolutePath"] == str(files["video"])
        assert not parent["files"]["video"].get("purgedAt")
        assert child["files"]["video"]["absolutePath"] == str(files["clip_1"])
        assert not child["files"]["video"].get("purgedAt")
        await container.shutdown()

    asyncio.run(_run())


def test_assessing_a_clip_of_a_purged_recording_is_refused_by_the_policy(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        await _seed_long_recording(container, tmp_path)
        assert await container.session_maintenance.run_video_retention_sweep() == 1

        with pytest.raises(AppError) as excinfo:
            await container.clips.assess_clip(PARENT, "c1")

        assert excinfo.value.status_code == 409
        assert "retention" in str(excinfo.value).lower()
        assert await container.sessions.list_child_ids(PARENT) == []
        await container.shutdown()

    asyncio.run(_run())


def test_a_clip_assessment_created_while_the_recording_is_purged_is_never_queued(tmp_path) -> None:
    """The assessment reads the recording, then creates the child. A purge that
    lands between the two must not leave a queued child pointing at a clip the
    purge has just deleted."""

    async def _run() -> None:
        container = await _container(tmp_path)
        await _seed_long_recording(container, tmp_path)
        create_named = container.sessions.create_named

        async def create_after_the_sweep(session: dict, **options) -> None:
            await container.session_maintenance.run_video_retention_sweep()
            await create_named(session, **options)

        container.sessions.create_named = create_after_the_sweep  # type: ignore[method-assign]

        with pytest.raises(AppError) as excinfo:
            await container.clips.assess_clip(PARENT, "c1")

        assert excinfo.value.status_code == 409
        for child_id in await container.sessions.list_child_ids(PARENT):
            child = await container.sessions.read(child_id)
            assert child["status"] not in IN_FLIGHT_STATUSES
            assert await container.jobs.list_jobs(child_id) == []
        await container.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize(
    "start",
    [
        pytest.param(lambda c: c.clips.assess_clip(PARENT, "c1"), id="assess_clip"),
        pytest.param(lambda c: c.session_maintenance.rerun_session("child-1"), id="rerun_child"),
        pytest.param(lambda c: c.session_maintenance.request_media_preparation("child-1"), id="prepare_child_media"),
    ],
)
def test_work_on_a_clip_child_requested_while_the_recording_is_purged_is_refused(tmp_path, start) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        files = await _seed_long_recording(
            container, tmp_path, video={"storageRef": {"provider": "gcs", "bucket": "b", "key": "k"}}
        )
        await _seed_clip_child(container, tmp_path, files["clip_1"])
        storage = _StorageThatRequestsWorkMeanwhile(lambda: start(container))
        container.session_maintenance.storage = storage

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 1
        assert not files["clip_1"].exists()
        assert not storage.admitted, "work was admitted against a clip being deleted"
        assert isinstance(storage.refusal, AppError)
        assert storage.refusal.status_code == 409
        child = await container.sessions.read("child-1")
        assert child["status"] == "completed"
        assert child["files"]["video"]["purgedAt"]
        assert await container.jobs.list_jobs("child-1") == []
        await container.shutdown()

    asyncio.run(_run())


def test_a_recording_purged_before_clips_were_covered_is_finished_by_the_next_sweep(tmp_path) -> None:
    """A deployment that ran the old sweep holds recordings whose upload is
    gone and whose clips are not. The next sweep deletes those clips once."""

    async def _run() -> None:
        container = await _container(tmp_path)
        files = await _seed_long_recording(container, tmp_path)

        def purged_by_the_old_sweep(current):
            video = current["files"]["video"]
            video.update({"absolutePath": None, "url": None, "purgedAt": "2026-01-01T00:00:00Z"})
            return None

        await container.sessions.update(PARENT, purged_by_the_old_sweep)
        files["video"].unlink()

        purged = await container.session_maintenance.run_video_retention_sweep()

        assert purged == 1
        assert not _clip_dir(container).exists()
        reloaded = await container.sessions.read(PARENT)
        assert all(clip.get("absolutePath") is None for clip in reloaded["outputs"]["videoClips"])
        assert reloaded["files"]["video"]["purgedAt"] == "2026-01-01T00:00:00Z"
        assert await container.session_maintenance.run_video_retention_sweep() == 0
        await container.shutdown()

    asyncio.run(_run())


def test_a_clip_re_assessment_racing_the_purge_never_un_retires_the_childs_video(tmp_path) -> None:
    """Re-assessing a clip whose child finished points the child at the clip's
    current cut, then re-runs it. A purge that lands after the request read
    the recording must not be undone by that repointing: the child keeps its
    ``purgedAt`` and the request is refused."""

    async def _run() -> None:
        container = await _container(tmp_path)
        files = await _seed_long_recording(container, tmp_path)
        await _seed_clip_child(container, tmp_path, files["clip_1"])
        find_clip_children = container.sessions.repository.find_clip_children

        async def find_after_the_sweep(parent_id: str, clip_id: str):
            await container.session_maintenance.run_video_retention_sweep()
            return await find_clip_children(parent_id, clip_id)

        container.sessions.repository.find_clip_children = find_after_the_sweep  # type: ignore[method-assign]

        with pytest.raises(AppError) as excinfo:
            await container.clips.assess_clip(PARENT, "c1")

        assert excinfo.value.status_code == 409
        child = await container.sessions.read("child-1")
        assert child["files"]["video"]["purgedAt"]
        assert child["files"]["video"]["absolutePath"] is None
        assert child["status"] == "completed"
        assert await container.jobs.list_jobs("child-1") == []
        await container.shutdown()

    asyncio.run(_run())
