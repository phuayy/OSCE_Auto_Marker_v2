"""The ``stitch_recording`` job: join an upload's recordings, make the result
the session's video, and hand the session on like an upload of one recording."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import Settings
from app.core.exceptions import AppError, is_retryable_failure
from app.database.orm import OrmDatabase
from app.domain.enums import StitchMethod, TaskType
from app.repositories.job_repository import JobRepository
from app.services.event_service import EventService
from app.services.job_queue_service import JobQueueService
from app.services.recording_stitching import ProgressThrottle, RecordingStitcher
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


class FakeStorage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.objects: dict[str, Path] = {}
        self.deleted: list[str] = []
        self.fail_delete = False

    def add(self, key: str, content: bytes = b"part") -> dict[str, Any]:
        path = self.root / key
        path.write_bytes(content)
        self.objects[key] = path
        return {"key": key, "localPath": str(path), "sizeBytes": len(content)}

    async def materialize(self, ref: dict[str, Any]) -> Path:
        path = self.objects.get(ref["key"])
        if path is None or not path.is_file():
            raise AppError(f"Stored object is missing from local storage: {ref['key']}", status_code=500)
        return path

    async def store_object(self, *, session_id, kind, safe_name, source_path, mime_type) -> dict[str, Any]:
        ref = self.add(f"{session_id}-{kind}-{safe_name}", Path(source_path).read_bytes())
        ref["mimeType"] = mime_type
        Path(source_path).unlink()
        return ref

    async def delete_committed_object(self, ref: dict[str, Any]) -> bool:
        if self.fail_delete:
            raise OSError("bucket unreachable")
        self.deleted.append(ref["key"])
        self.objects.pop(ref["key"], None)
        return True


class FakeVideos:
    def __init__(self) -> None:
        self.saved: list[tuple[str, dict[str, Any], str, str]] = []

    async def save(self, session_id, ref, *, original_name, safe_name) -> None:
        self.saved.append((session_id, ref, original_name, safe_name))


class FakeMedia:
    """Stands in for ``MediaPipeline``: durations from the part's content."""

    def __init__(self, method: str = StitchMethod.COPY, reasons: tuple[str, ...] = ()) -> None:
        self.method, self.reasons = method, reasons
        self.joins = 0
        self.fail_with: Exception | None = None
        self.progress: list[float] = []
        self.probed_names: list[str | None] = []

    async def probe_part_facts(self, path: Path, *, name: str | None = None) -> Any:
        self.probed_names.append(name)
        return SimpleNamespace(name=name or path.name, duration_seconds=float(len(path.read_bytes())))

    async def join_recordings(self, parts, facts, output_dir, *, on_progress=None) -> Any:
        self.joins += 1
        if self.fail_with is not None:
            raise self.fail_with
        for fraction in self.progress:
            await on_progress(fraction)
        out = Path(output_dir) / "joined.mp4"
        out.write_bytes(b"".join(Path(part).read_bytes() for part in parts))
        return SimpleNamespace(path=out, method=self.method, reasons=self.reasons)


class Rig:
    def __init__(self, tmp_path: Path, media: FakeMedia | None = None) -> None:
        self.settings = Settings(
            ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", scorer_python_bin="python",
            root_dir=tmp_path, backend_root=tmp_path, local_job_auto_start=False,
            media_progress_write_interval_seconds=0.0,
        )
        self.sessions = FakeSessions()
        self.jobs = JobQueueService(
            self.settings, JobRepository(OrmDatabase(tmp_path / "osce.sqlite3")),
            EventService(self.settings), self.sessions, storage=None,
        )
        self.started: list[dict[str, Any]] = []

        async def start_job(job: dict[str, Any]) -> None:
            self.started.append(job)

        self.jobs.start_job = start_job  # type: ignore[method-assign]
        (tmp_path / "objects").mkdir()
        self.storage = FakeStorage(tmp_path / "objects")
        self.videos = FakeVideos()
        self.media = media or FakeMedia()
        self.stitcher = RecordingStitcher(
            self.settings, self.sessions, self.storage, self.media, self.videos, self.jobs, self.jobs.repository.database
        )
        self.stitch_job: dict[str, Any] = {}

    async def session(self, *, workflow: str = "standard", contents=(b"aaa", b"bb", b"c")) -> str:
        await self.jobs.repository.initialize()
        parts = []
        for index, content in enumerate(contents, start=1):
            ref = self.storage.add(f"part-{index}.mp4", content)
            parts.append({"originalName": f"GX0{index}.MP4", "fileName": f"part-{index}.mp4",
                          "sizeBytes": len(content), "storageRef": ref})
        self.sessions.rows["s1"] = {
            "id": "s1", "status": "queued", "workflow": workflow,
            "upload": {"id": "u1"}, "files": {"videoParts": parts, "video": None, "caseStudy": {"fileName": "cs.pdf"}},
        }
        self.stitch_job = await self.jobs.enqueue("s1", TaskType.STITCH_RECORDING, {}, auto_start=False)
        self.sessions.rows["s1"]["job"] = self.jobs.public_job(self.stitch_job)
        return "s1"

    def row(self) -> dict[str, Any]:
        return self.sessions.rows["s1"]

    async def active_tasks(self) -> set[str]:
        jobs = await self.jobs.repository.list_for_session("s1")
        return {str(j["taskType"]) for j in jobs if j["status"] == "queued"}


def run(coro) -> None:
    asyncio.run(coro)


def test_joined_copy_becomes_the_sessions_video_and_hands_on(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        await rig.stitcher.stitch_session(sid, {"autoProcess": True})

        row = rig.row()
        video = row["files"]["video"]
        assert video["storageRef"]["key"] == "s1-video-joined.mp4"
        assert video["media"] == {"status": "queued", "error": None}
        assert video["stitch"]["method"] == "copy" and video["stitch"]["reasons"] == []
        assert video["stitch"]["parts"] == [
            {"originalName": "GX01.MP4", "sizeBytes": 3, "durationSeconds": 3.0, "offsetSeconds": 0.0},
            {"originalName": "GX02.MP4", "sizeBytes": 2, "durationSeconds": 2.0, "offsetSeconds": 3.0},
            {"originalName": "GX03.MP4", "sizeBytes": 1, "durationSeconds": 1.0, "offsetSeconds": 5.0},
        ]
        assert "videoParts" not in row["files"]
        assert rig.storage.deleted == ["part-1.mp4", "part-2.mp4", "part-3.mp4"]
        assert row["status"] == "queued"
        assert row["job"]["taskType"] == TaskType.PROCESS_SESSION
        step = row["pipeline"]["steps"]["stitching"]
        assert step["status"] == "completed" and step["metadata"] == {"partCount": 3, "method": "copy"}
        assert rig.videos.saved[0][0] == "s1"
        assert {j["taskType"] for j in rig.started} == {TaskType.PROCESS_SESSION, TaskType.PREPARE_MEDIA}
        assert not (rig.settings.paths.output_stitch_dir / sid).exists()
        # Reasons and errors name a part as the person did, not by its safe name.
        assert rig.media.probed_names == ["GX01.MP4", "GX02.MP4", "GX03.MP4"]

    run(scenario())


def test_a_reencode_is_recorded_with_its_reasons(tmp_path) -> None:
    async def scenario() -> None:
        reasons = ("Part 2 (GX02.MP4) is 1920x1080; part 1 is 1280x720.",)
        rig = Rig(tmp_path, FakeMedia(StitchMethod.REENCODE, reasons))
        sid = await rig.session()
        await rig.stitcher.stitch_session(sid, {})
        stitch = rig.row()["files"]["video"]["stitch"]
        assert stitch["method"] == "reencode" and stitch["reasons"] == list(reasons)

    run(scenario())


def test_auto_process_false_leaves_the_session_uploaded(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        await rig.stitcher.stitch_session(sid, {"autoProcess": False})
        row = rig.row()
        assert row["status"] == "uploaded"
        assert row["job"]["id"] == rig.stitch_job["id"]  # no processing job to point at
        assert [j["taskType"] for j in rig.started] == [TaskType.PREPARE_MEDIA]
        assert await rig.active_tasks() == {TaskType.STITCH_RECORDING, TaskType.PREPARE_MEDIA}

    run(scenario())


def test_a_long_recording_is_handed_to_auto_crop(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session(workflow="long")
        await rig.stitcher.stitch_session(sid, {"autoProcess": True})
        assert rig.row()["job"]["taskType"] == TaskType.AUTO_CROP

    run(scenario())


def test_one_part_is_joined_like_any_other(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session(contents=(b"only",))
        await rig.stitcher.stitch_session(sid, {})
        assert rig.row()["files"]["video"]["stitch"]["parts"][0]["offsetSeconds"] == 0.0

    run(scenario())


def test_the_successors_survive_the_stitch_jobs_own_success_sync(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        await rig.stitcher.stitch_session(sid, {})
        successor = rig.row()["job"]["id"]
        await rig.jobs._sync_session_job({**rig.stitch_job, "status": "succeeded"})
        assert rig.row()["job"]["id"] == successor and rig.row()["status"] == "queued"

    run(scenario())


def test_a_crash_between_the_two_writes_only_finishes_the_cleanup(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        rig.storage.fail_delete = True
        with pytest.raises(OSError):
            await rig.stitcher.stitch_session(sid, {"autoProcess": True})
        row = rig.row()
        assert row["files"]["video"]["stitch"] and len(row["files"]["videoParts"]) == 3
        assert row["pipeline"]["steps"]["stitching"]["status"] == "completed"  # not marked failed
        assert rig.started == []  # jobs start only after both writes

        rig.storage.fail_delete = False
        await rig.stitcher.stitch_session(sid, {"autoProcess": True})
        row = rig.row()
        assert rig.media.joins == 1  # never joined again
        assert "videoParts" not in row["files"]
        assert rig.storage.deleted == ["part-1.mp4", "part-2.mp4", "part-3.mp4"]
        assert len(rig.videos.saved) == 1
        assert sorted(j["taskType"] for j in rig.started) == [TaskType.PREPARE_MEDIA, TaskType.PROCESS_SESSION]
        jobs = await rig.jobs.repository.list_for_session("s1")
        assert sorted(j["taskType"] for j in jobs).count(TaskType.PROCESS_SESSION) == 1

    run(scenario())


def test_a_retry_never_requeues_a_successor_that_already_ran(tmp_path) -> None:
    """After a crash between the writes, a restart's recovery may run the
    successors before the join's retry: the retry starts only what is still
    queued, and a finished run is not queued again."""

    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        rig.storage.fail_delete = True
        with pytest.raises(OSError):
            await rig.stitcher.stitch_session(sid, {"autoProcess": True})
        jobs = {j["taskType"]: j for j in await rig.jobs.repository.list_for_session("s1")}
        claim = await rig.jobs.repository.claim_queued(jobs[TaskType.PROCESS_SESSION]["id"], "w1")
        await rig.jobs.repository.mark_succeeded(jobs[TaskType.PROCESS_SESSION]["id"], lease=claim.lease)

        rig.storage.fail_delete = False
        await rig.stitcher.stitch_session(sid, {"autoProcess": True})

        assert [j["taskType"] for j in rig.started] == [TaskType.PREPARE_MEDIA]
        after = {j["taskType"]: j for j in await rig.jobs.repository.list_for_session("s1")}
        assert after[TaskType.PROCESS_SESSION]["status"] == "succeeded"

    run(scenario())


def test_a_joined_video_the_session_never_recorded_is_deleted(tmp_path) -> None:
    """If (a) cannot land — the session was deleted during the join, another
    job occupies it — nothing would ever point at the stored join, so it goes."""

    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()

        async def refuse(*_args, **_kwargs):
            raise AppError("Another job is running on this session.", status_code=409)

        rig.stitcher._queue_follow_on = refuse  # type: ignore[method-assign]
        with pytest.raises(AppError):
            await rig.stitcher.stitch_session(sid, {})

        assert rig.storage.deleted == ["s1-video-joined.mp4"]
        row = rig.row()
        assert row["files"]["video"] is None and len(row["files"]["videoParts"]) == 3
        assert row["pipeline"]["steps"]["stitching"]["status"] == "failed"

    run(scenario())


def test_a_finished_join_is_a_no_op(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        await rig.stitcher.stitch_session(sid, {})
        rig.started.clear()
        await rig.stitcher.stitch_session(sid, {})
        assert rig.media.joins == 1 and rig.started == []

    run(scenario())


def test_no_recordings_is_a_plain_non_retryable_failure(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        rig.sessions.rows[sid]["files"]["videoParts"] = []
        with pytest.raises(AppError) as failure:
            await rig.stitcher.stitch_session(sid, {})
        assert "no recordings" in failure.value.message and not is_retryable_failure(failure.value)

    run(scenario())


def test_a_part_missing_from_storage_is_named(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        (rig.storage.root / "part-2.mp4").unlink()
        with pytest.raises(AppError) as failure:
            await rig.stitcher.stitch_session(sid, {})
        assert "Recording 2 (GX02.MP4)" in failure.value.message and not is_retryable_failure(failure.value)
        step = rig.row()["pipeline"]["steps"]["stitching"]
        assert step["status"] == "failed" and "GX02.MP4" in step["error"]
        assert rig.row()["files"]["video"] is None and len(rig.row()["files"]["videoParts"]) == 3

    run(scenario())


def test_a_failed_join_fails_the_session_through_the_queue_and_keeps_the_parts(tmp_path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        rig.media.fail_with = AppError("These recordings could not be joined.", status_code=422)
        with pytest.raises(AppError) as raised:
            await rig.stitcher.stitch_session(sid, {})
        failure = raised.value
        assert rig.storage.deleted == [] and rig.started == []
        assert not (rig.settings.paths.output_stitch_dir / sid).exists()

        # The queue's usual path for a non-retryable failure of a status-owning task.
        await rig.jobs._fail_session(sid, failure, "These recordings could not be joined.")
        row = rig.row()
        assert row["status"] == "failed" and row["error"] == "These recordings could not be joined."
        assert row["pipeline"]["steps"]["stitching"]["status"] == "failed"

    run(scenario())


def test_progress_is_written_while_joining_and_throttled(tmp_path) -> None:
    async def scenario() -> None:
        media = FakeMedia()
        media.progress = [0.1, 0.1, 0.5, 1.0]
        rig = Rig(tmp_path, media)
        sid = await rig.session()
        seen: list[Any] = []
        original = rig.sessions.write

        async def spy(session: dict[str, Any]) -> None:
            seen.append(((session.get("pipeline") or {}).get("steps") or {}).get("stitching", {}).get("progress"))
            await original(session)

        rig.sessions.write = spy  # type: ignore[method-assign]
        await rig.stitcher.stitch_session(sid, {})
        readings = [value for value in seen if value is not None]
        assert readings[:3] == [10, 50, 99]

    run(scenario())


def test_progress_throttle_waits_out_its_interval() -> None:
    async def scenario() -> None:
        now = [0.0]
        written: list[float] = []

        async def write(percent: float) -> None:
            written.append(percent)

        throttle = ProgressThrottle(write, interval_seconds=5.0, clock=lambda: now[0])
        await throttle(0.10)
        now[0] = 1.0
        await throttle(0.50)  # inside the interval
        now[0] = 6.0
        await throttle(0.50)
        assert written == [10, 50]

    run(scenario())


def test_the_working_directory_is_owned_by_the_session_so_deleting_it_cleans_up(tmp_path) -> None:
    from app.services.session_artifacts import SessionArtifacts

    settings = Settings(root_dir=tmp_path, backend_root=tmp_path)
    leftover = settings.paths.output_stitch_dir / "s1" / "joined.mp4"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"x")
    assert settings.paths.output_stitch_dir / "s1" in SessionArtifacts(settings).owned_paths({"id": "s1"})


def test_every_door_that_asks_the_queue_refuses_while_the_join_runs(tmp_path) -> None:
    from app.services.session_maintenance_service import SessionMaintenanceService

    async def scenario() -> None:
        rig = Rig(tmp_path)
        sid = await rig.session()
        rig.sessions.rows[sid]["status"] = "failed"
        rig.sessions.rows[sid]["files"]["video"] = {"absolutePath": str(tmp_path / "v.mp4")}
        (tmp_path / "v.mp4").write_bytes(b"x")
        maintenance = SessionMaintenanceService(rig.settings, rig.sessions, None, rig.jobs, None, None)
        with pytest.raises(AppError) as refused:
            await maintenance.rerun_session(sid)
        assert refused.value.status_code == 409 and "Joining recordings" in refused.value.message

    run(scenario())


def test_the_workflow_decides_the_task_type_in_one_place() -> None:
    from app.domain.sessions import task_type_for_workflow

    assert task_type_for_workflow("long") == TaskType.AUTO_CROP
    assert task_type_for_workflow("LONG") == TaskType.AUTO_CROP
    assert task_type_for_workflow("standard") == TaskType.PROCESS_SESSION
    assert task_type_for_workflow(None) == TaskType.PROCESS_SESSION


def test_the_browser_is_told_how_the_video_was_joined(tmp_path) -> None:
    """The workspace explains a joined video from ``files.video.stitch``; the
    record carries names, sizes and times only, nothing from the server's disk."""
    from app.services.container import create_container
    from tests.test_session_maintenance import _settings

    async def scenario() -> None:
        container = create_container(_settings(tmp_path))
        stitch = {
            "method": StitchMethod.COPY,
            "reasons": [],
            "stitchedAt": "2026-12-15T00:00:00.000000Z",
            "parts": [{"originalName": "GX01.MP4", "sizeBytes": 3, "durationSeconds": 3.0, "offsetSeconds": 0.0}],
        }
        session = {"id": "s1", "files": {"video": {"fileName": "joined.mp4", "stitch": stitch}}}
        assert container.sessions.public_session(session)["files"]["video"]["stitch"] == stitch
        await container.shutdown()

    run(scenario())
