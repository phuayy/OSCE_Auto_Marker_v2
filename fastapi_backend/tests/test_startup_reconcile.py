"""Which job rows keep a session in flight across a restart.

At boot the queue fails every session that says a job is working on it
(``queued``/``processing``) when no job row can still move it, so the card
offers Re-run instead of "Processing…" forever. Only a job that drives the
session's status can move it: a queued or running ``process_session`` or
``auto_crop``. The boot sweep used to count any job row that was not finished,
so a ``prepare_media`` (queued beside every upload) or ``export_clips`` job
hid a session whose own run was gone, and so did the run's own job still
``waiting_for_upload`` when a Start died between admitting the session and
queueing that job. Neither ever writes ``session.status``, so the session
stayed in flight until both the side job finished and another restart came.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.services.container import create_container
from tests.test_session_maintenance import _init, _settings

RESTART_ERROR = "interrupted by a server restart"


async def _boot(tmp_path: Path):
    """A container over ``tmp_path``'s storage whose queue runs no handler."""
    container = create_container(_settings(tmp_path))
    await _init(container)

    async def _no_dispatch(_job) -> None:
        return None

    container.jobs._dispatch = _no_dispatch  # type: ignore[method-assign]
    return container


async def _restart(container, tmp_path: Path):
    """Stop ``container`` and boot the queue again the way the API does."""
    await container.shutdown()
    rebooted = await _boot(tmp_path)
    await rebooted.jobs.startup(dispatch_queued=False, recover_interrupted=True)
    return rebooted


def _session(session_id: str, status: str, video: Path) -> dict[str, Any]:
    return {
        "id": session_id,
        "name": session_id,
        "status": status,
        "createdAt": "2026-01-01T00:00:00Z",
        "files": {"video": {"fileName": video.name, "absolutePath": str(video)}},
        "outputs": {},
    }


async def _job(container, session_id: str, task_type: str, status: str) -> dict[str, Any]:
    job = await container.jobs.enqueue(session_id, task_type, {}, auto_start=False)
    if status != "queued":
        # What a process that died mid-run leaves behind.
        job["status"] = status
        await container.jobs.repository.write(job)
    return job


@pytest.mark.parametrize(
    ("session_status", "side_task", "side_status"),
    [
        ("queued", "prepare_media", "queued"),
        ("processing", "prepare_media", "running"),
        ("queued", "export_clips", "queued"),
    ],
)
def test_a_side_task_does_not_keep_a_session_whose_own_run_is_gone(
    tmp_path, session_status, side_task, side_status
) -> None:
    async def _run() -> None:
        container = await _boot(tmp_path)
        video = tmp_path / "video.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_session("lost", session_status, video))
        side_job = await _job(container, "lost", side_task, side_status)

        container = await _restart(container, tmp_path)

        session = await container.sessions.read("lost")
        assert session["status"] == "failed"
        assert RESTART_ERROR in str(session["error"])
        # The side task is left to finish its own work.
        jobs = await container.jobs.list_jobs("lost")
        assert [(job["id"], job["status"]) for job in jobs] == [(side_job["id"], "queued")]
        await container.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("session_status", "own_task", "own_status"),
    [
        ("queued", "process_session", "queued"),
        ("processing", "auto_crop", "running"),
    ],
)
def test_a_session_whose_own_run_survived_the_restart_is_kept(
    tmp_path, session_status, own_task, own_status
) -> None:
    async def _run() -> None:
        container = await _boot(tmp_path)
        video = tmp_path / "video.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_session("alive", session_status, video))
        await _job(container, "alive", own_task, own_status)
        await _job(container, "alive", "prepare_media", "queued")

        container = await _restart(container, tmp_path)

        session = await container.sessions.read("alive")
        assert session["status"] == session_status
        assert not session.get("error")
        await container.shutdown()

    asyncio.run(_run())


class _ProcessDied(BaseException):
    """The API process going away mid-request: no ``except Exception`` runs."""


def test_a_start_that_died_before_its_job_was_queued_is_handed_back_after_a_restart(tmp_path) -> None:
    """An upload completed with auto-process off keeps its run's job
    ``waiting_for_upload`` until Start. Start admits the session (``queued``)
    and then queues that job; a process that dies in between leaves the
    session claiming a run whose job was never dispatched and never will be."""

    async def _run() -> None:
        container = await _boot(tmp_path)
        video = tmp_path / "video.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_session("waited", "uploaded", video))
        waiting = await container.jobs.create_waiting_job("waited", "process_session", {"uploadId": "u-1"})

        async def _die(*_args, **_kwargs):
            raise _ProcessDied

        container.jobs.enqueue = _die  # type: ignore[method-assign]
        with pytest.raises(_ProcessDied):
            await container.session_maintenance.start_processing("waited")
        assert (await container.sessions.read("waited"))["status"] == "queued"

        container = await _restart(container, tmp_path)

        session = await container.sessions.read("waited")
        assert session["status"] == "failed"
        assert RESTART_ERROR in str(session["error"])
        # Handed back: Re-run is admitted and picks up the job the upload left.
        result = await container.session_maintenance.rerun_session("waited")
        assert result["job"]["id"] == waiting["id"]
        assert result["job"]["status"] == "queued"
        assert (await container.sessions.read("waited"))["status"] == "queued"
        await container.shutdown()

    asyncio.run(_run())


def _commit_assembly(container, session_id: str):
    """What ``AsyncUploadService._commit_assembled`` writes, in one transaction:
    the run's job (which waited for the upload until now) and ``prepare_media``
    queued, then the session ``queued`` with its media record ``queued``."""

    async def commit() -> None:
        async with container.orm_database.unit_of_work():
            await container.jobs.enqueue(session_id, "process_session", {"uploadId": "u-1"}, auto_start=False)
            await container.jobs.enqueue(session_id, "prepare_media", {"uploadId": "u-1"}, auto_start=False)

            def to_queued(session: dict[str, Any]) -> None:
                session["status"] = "queued"
                session["files"]["video"]["media"] = {"status": "queued", "error": None}

            await container.sessions.update(session_id, to_queued)

    return commit


# The boot sweeps' reads: each sweep reads the session list once and the job
# rows once (sessions, media, then exports), so the commit can precede any of six.
SWEEP_READS = 6


@pytest.mark.parametrize("commit_before_read", range(1, SWEEP_READS + 1))
def test_an_upload_assembly_that_commits_during_the_boot_sweep_is_kept(tmp_path, commit_before_read) -> None:
    """Upload recovery resumes an interrupted assembly as a background task
    that keeps running while the queue's boot sweeps do, so its commit can land
    before any read they make. The commit queues the run's job and
    ``prepare_media`` and moves the session from ``assembling`` to ``queued``
    with its media ``queued``. A sweep that read the jobs before the sessions
    would see a session (or its media) claiming a job the jobs it read lack,
    and fail a run, or a conversion, that is about to start."""

    async def _run() -> None:
        container = await _boot(tmp_path)
        video = tmp_path / "video.mp4"
        video.write_bytes(b"x")
        await container.sessions.write(_session("assembling", "assembling", video))
        await container.jobs.create_waiting_job("assembling", "process_session", {"uploadId": "u-1"})
        await container.shutdown()

        rebooted = await _boot(tmp_path)
        commit = _commit_assembly(rebooted, "assembling")
        reads = 0

        def _assembly_commits_before(read):
            async def _read(*args, **kwargs):
                nonlocal reads
                reads += 1
                if reads == commit_before_read:
                    await commit()
                return await read(*args, **kwargs)

            return _read

        rebooted.sessions.list_sessions = _assembly_commits_before(rebooted.sessions.list_sessions)  # type: ignore[method-assign]
        repository = rebooted.jobs.repository
        repository.in_progress_session_ids = _assembly_commits_before(repository.in_progress_session_ids)  # type: ignore[method-assign]
        await rebooted.jobs.startup(dispatch_queued=False, recover_interrupted=True)

        assert reads == SWEEP_READS
        session = await rebooted.sessions.read("assembling")
        assert session["status"] == "queued"
        assert not session.get("error")
        assert session["files"]["video"]["media"]["status"] == "queued"
        await rebooted.shutdown()

    asyncio.run(_run())
