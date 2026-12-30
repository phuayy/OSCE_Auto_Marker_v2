"""A job's failure is announced once, by the queue, when no retry follows.

``auto_crop`` and ``export_clips`` used to fail on their own: each attempt that
raised wrote ``failed`` (the session's status for an auto-crop, the
``clipExport`` record for an export) and emitted ``session.failed`` before
re-raising. The queue then retried, so an attempt that the next one recovered
was announced as a failure (feed and webhook), and one real failure was
announced once per attempt. The queue alone knows whether a retry follows:
``auto_crop`` leaves the session and its notification to ``_fail_session``;
``export_clips`` ends its record and notifies through
``JobTaskSpec.on_final_failure``.

A cancelled export used to keep ``clipExport.status = "running"`` for ever
("Exporting 1/3…" and a disabled Export button): a cancel raises
``CancelledError``, which the handler's ``except Exception`` never saw, and the
task had no ``abandon``. It now ends ``failed`` with "Export was cancelled."
and no failure notification, because a cancel is not a failure.
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.resources import ResourceLease
from app.database.orm import OrmDatabase
from app.domain.enums import ClipExportStatus, TaskType
from app.pipeline.media import MediaPipeline
from app.repositories.job_repository import JobRepository
from app.services import job_queue_service as jqs
from app.services.clip_service import ClipService
from app.services.event_service import EventService
from app.services.job_queue_service import JobQueueService
from tests.fixtures.session_store import SessionUpdateMixin
from tests.test_routes import build_test_client


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(jqs, "compute_retry_backoff_seconds", lambda *a, **k: 0.0)


# --- export_clips, through the real local queue and the real ClipService ------


class _Sessions(SessionUpdateMixin):
    def __init__(self, initial):
        self.current = copy.deepcopy(initial)
        self.export_statuses: list[str] = []

    async def read(self, session_id):
        if session_id != self.current["id"]:
            raise FileNotFoundError(session_id)
        return copy.deepcopy(self.current)

    async def write(self, session):
        self.export_statuses.append(str((session.get("clipExport") or {}).get("status")))
        self.current = copy.deepcopy(session)

    def public_session(self, s):
        return copy.deepcopy(s)

    async def list_child_ids(self, _):
        return []


class _Storage:
    async def prepare_session_sources(self, session):
        return session


class _Notifications:
    def __init__(self):
        self.emitted: list[tuple[str, str]] = []

    async def emit(self, kind, title, body, **kw):
        self.emitted.append((getattr(kind, "value", str(kind)), title))


class _Media(MediaPipeline):
    def __init__(self, settings, *, block: asyncio.Event | None = None, fail_times: int = 0):
        super().__init__(settings, None, None, None, gpu=ResourceLease.unbounded())
        self.block = block
        self.fail_times = fail_times
        self.calls = 0

    async def get_video_duration_seconds(self, _p):
        return 600.0

    async def crop_video_segment(self, *, input_path, start_seconds, end_seconds, output_path):
        self.calls += 1
        if self.block is not None and self.calls == 2:
            await self.block.wait()
        if self.calls <= self.fail_times:
            raise RuntimeError("ffmpeg: transient I/O error")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"clip")
        return True


class _Pipeline:
    @staticmethod
    def now_iso():
        return "2026-01-01T00:00:00Z"


def _export_harness(tmp_path: Path, **media_kwargs):
    settings = Settings(
        root_dir=tmp_path, backend_root=tmp_path, auto_crop_min_clip_seconds=1.0,
        job_queue_backend="local", playback_copy_enabled=False,
    )
    video = tmp_path / "rec.mp4"
    video.write_bytes(b"v")
    sessions = _Sessions({
        "id": "sess-1", "name": "Long", "status": "cropped", "workflow": "long",
        "files": {"video": {"absolutePath": str(video)}}, "outputs": {},
    })
    jobs = JobQueueService(settings, JobRepository(OrmDatabase(tmp_path / "q.sqlite3")),
                           EventService(settings), sessions, _Storage())
    notifications = _Notifications()
    media = _Media(settings, **media_kwargs)
    clips = ClipService(sessions, EventService(settings), media, _Pipeline(), jobs=jobs, notifications=notifications)
    jobs.bind_handlers(pipeline=_Pipeline(), clips=clips)
    return jobs, clips, sessions, media, notifications


async def _settle(jobs, job_id: str) -> dict:
    for _ in range(500):
        row = await jobs.read(job_id)
        if row["status"] in {"succeeded", "failed", "cancelled"} and not jobs._tasks:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} never settled: {row['status']}")


def _failure_notices(notifications) -> list[tuple[str, str]]:
    return [n for n in notifications.emitted if n[0] == "session.failed"]


def test_an_export_attempt_that_is_retried_is_not_announced_as_failed(tmp_path) -> None:
    async def scenario():
        jobs, clips, sessions, _media, notifications = _export_harness(tmp_path, fail_times=1)
        await jobs.repository.initialize()
        await clips.request_clip_export("sess-1", [200.0, 400.0], [], None)
        row = await _settle(jobs, str(sessions.current["clipExport"]["jobId"]))
        assert row["status"] == "succeeded"
        assert ClipExportStatus.FAILED not in sessions.export_statuses
        assert _failure_notices(notifications) == []
        assert sessions.current["clipExport"]["status"] == ClipExportStatus.COMPLETED

    asyncio.run(scenario())


def test_a_final_export_failure_ends_the_record_and_is_announced_once(tmp_path) -> None:
    async def scenario():
        jobs, clips, sessions, _media, notifications = _export_harness(tmp_path, fail_times=999)
        await jobs.repository.initialize()
        await clips.request_clip_export("sess-1", [200.0, 400.0], [], None)
        row = await _settle(jobs, str(sessions.current["clipExport"]["jobId"]))
        assert row["status"] == "failed"
        assert int(row["attempts"]) > 1
        record = sessions.current["clipExport"]
        assert record["status"] == ClipExportStatus.FAILED
        assert "transient I/O error" in str(record["error"])
        assert record["phase"] is None
        assert _failure_notices(notifications) == [("session.failed", "Clip export failed")]
        # The session keeps its status and its clip list.
        assert sessions.current["status"] == "cropped"

    asyncio.run(scenario())


def test_a_cancelled_export_does_not_stay_running_for_ever(tmp_path) -> None:
    async def scenario():
        block = asyncio.Event()
        jobs, clips, sessions, media, notifications = _export_harness(tmp_path, block=block)
        await jobs.repository.initialize()
        await clips.request_clip_export("sess-1", [200.0, 400.0], [], None)
        job_id = str(sessions.current["clipExport"]["jobId"])
        for _ in range(200):
            if media.calls >= 2:
                break
            await asyncio.sleep(0.01)
        await jobs.cancel(job_id, "Job cancelled by API request.")
        await asyncio.sleep(0.1)
        await jobs.ensure_session_unoccupied("sess-1")
        record = sessions.current["clipExport"]
        assert record["status"] == ClipExportStatus.FAILED
        assert record["error"] == "Export was cancelled."
        assert _failure_notices(notifications) == []

    asyncio.run(scenario())


# --- auto_crop, through the real container ------------------------------------


def _long_session(container, tmp_path: Path) -> str:
    video = tmp_path / "rec.mp4"
    video.write_bytes(b"\x00" * 64)
    session_id = str(uuid4())
    asyncio.run(container.sessions.create_named({
        "id": session_id, "name": f"Long {session_id[:6]}", "status": "queued", "workflow": "long",
        "segmentation": "bells",
        "files": {"video": {"fileName": "rec.mp4", "absolutePath": str(video), "originalName": "rec.mp4"}},
        "outputs": {}, "pipeline": {},
    }))
    return session_id


def _run_auto_crop(container, session_id: str, monkeypatch, failures: int):
    calls = {"n": 0}

    async def flaky_duration(_path):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise RuntimeError("ffprobe crashed (transient)")
        return 120.0

    async def bells(*_a, **_k):
        return {"clipRanges": [{"start": 0.0, "end": 60.0}, {"start": 60.0, "end": 120.0}], "source": {"detector": "bells"}}

    monkeypatch.setattr(container.clips.media, "get_video_duration_seconds", flaky_duration)
    monkeypatch.setattr(container.clips, "_run_segmentation", bells)

    async def scenario():
        job = await container.jobs.enqueue(session_id, TaskType.AUTO_CROP, {"workflow": "long", "segmentation": "bells"})
        row = await _settle(container.jobs, str(job["id"]))
        feed = await container.notifications.repository.list_rows(200, viewer_id="nobody")
        session = await container.sessions.read(session_id)
        return row, [n for n in feed if n["sessionId"] == session_id], session

    return asyncio.run(scenario())


def test_an_auto_crop_attempt_that_is_retried_is_not_announced_as_failed(tmp_path, monkeypatch) -> None:
    container = build_test_client(tmp_path).app.state.container
    session_id = _long_session(container, tmp_path)
    row, feed, session = _run_auto_crop(container, session_id, monkeypatch, failures=1)
    assert row["status"] == "succeeded"
    assert [n for n in feed if n["eventType"] == "session.failed"] == []
    assert session["status"] == "cropped"


def test_a_final_auto_crop_failure_is_announced_once(tmp_path, monkeypatch) -> None:
    container = build_test_client(tmp_path).app.state.container
    session_id = _long_session(container, tmp_path)
    row, feed, session = _run_auto_crop(container, session_id, monkeypatch, failures=999)
    assert row["status"] == "failed"
    assert int(row["attempts"]) > 1
    assert len([n for n in feed if n["eventType"] == "session.failed"]) == 1
    assert session["status"] == "failed"
    assert "ffprobe crashed" in str(session["error"])


# --- an export record no job will run -----------------------------------------


@pytest.mark.parametrize("old_job_status", [None, "cancelled"])
def test_startup_ends_an_export_record_that_no_job_will_run(tmp_path, old_job_status) -> None:
    """A crash between the plan write and the enqueue (or a cancel recorded by a
    build that did not end the record) leaves ``clipExport`` live with nothing to
    move it: the editor shows "Exporting…" and the video cannot be purged."""

    async def scenario():
        jobs, _clips, sessions, _media, notifications = _export_harness(tmp_path)

        async def list_sessions():
            record = sessions.current.get("clipExport") or {}
            return [{"id": "sess-1", "status": "cropped", "clipExportStatus": record.get("status"), "media": None}]

        sessions.list_sessions = list_sessions
        await jobs.repository.initialize()
        if old_job_status:
            await jobs.repository.write({
                "id": "j", "sessionId": "sess-1", "taskType": "export_clips", "status": old_job_status,
                "attempts": 1, "maxAttempts": 3, "createdAt": "2026-01-01T00:00:00.000000Z", "payload": {},
            })
        sessions.current["clipExport"] = {"planId": "p", "status": "running", "completed": 1, "total": 2,
                                          "jobId": "j" if old_job_status else None}
        await jobs.startup(dispatch_queued=False)
        assert sessions.current["clipExport"]["status"] == ClipExportStatus.FAILED
        assert _failure_notices(notifications) == []

    asyncio.run(scenario())


def test_startup_leaves_the_record_of_a_queued_export_alone(tmp_path) -> None:
    async def scenario():
        jobs, _clips, sessions, _media, _notifications = _export_harness(tmp_path)

        async def list_sessions():
            return [{"id": "sess-1", "status": "cropped", "clipExportStatus": "running", "media": None}]

        sessions.list_sessions = list_sessions
        await jobs.repository.initialize()
        await jobs.repository.write({
            "id": "j", "sessionId": "sess-1", "taskType": "export_clips", "status": "running",
            "attempts": 1, "maxAttempts": 3, "createdAt": "2026-01-01T00:00:00.000000Z", "payload": {},
        })
        sessions.current["clipExport"] = {"planId": "p", "status": "running", "jobId": "j"}
        await jobs.startup(dispatch_queued=False)
        assert sessions.current["clipExport"]["status"] == "running"

    asyncio.run(scenario())


def test_an_export_exhausted_at_claim_ends_its_record_and_is_announced_once(tmp_path) -> None:
    async def scenario():
        jobs, _clips, sessions, _media, notifications = _export_harness(tmp_path)
        await jobs.repository.initialize()
        await jobs.repository.write({
            "id": "j", "sessionId": "sess-1", "taskType": "export_clips", "status": "queued",
            "attempts": 3, "maxAttempts": 3, "createdAt": "2026-01-01T00:00:00.000000Z", "payload": {},
        })
        sessions.current["clipExport"] = {"planId": "p", "status": "running", "jobId": "j"}
        await jobs.run_job("j")
        await jobs.run_job("j")
        assert sessions.current["clipExport"]["status"] == ClipExportStatus.FAILED
        assert _failure_notices(notifications) == [("session.failed", "Clip export failed")]

    asyncio.run(scenario())
