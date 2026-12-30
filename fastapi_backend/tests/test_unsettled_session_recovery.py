"""A job's end that never reached its session is settled without a restart.

The queue ends a job's row in one commit and settles the session (or the
record a clip export or a video conversion keeps on it) in a later one. A
database error between the two left the row terminal and the session
"processing": it could not be opened or re-run until the API restarted. Only
the boot sweep repaired that. The periodic reaper runs the same sweep now, so
these tests drive the reaper loop itself, one whole pass at a time.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from app.core.exceptions import AppError
from app.core.utils import fixed_utc_iso
from app.database.models import JobRecord, SessionRecord
from tests.test_session_maintenance_failures import _container, _seed

NO_SPEECH = "The recording has no speech."


class Outage:
    """The database failing one kind of write from the instant a job's row is
    terminal until :meth:`end`: the job's event log, or the session."""

    def __init__(self, container, monkeypatch, failing: str) -> None:
        self._on = False
        jobs = container.jobs.repository

        def starts_after(name: str, ended=lambda _result: True) -> None:
            real = getattr(jobs, name)

            async def wrapped(*args, **kwargs):
                result = await real(*args, **kwargs)
                self._on = self._on or ended(result)
                return result

            monkeypatch.setattr(jobs, name, wrapped)

        starts_after("mark_cancelled")
        starts_after("mark_failed")
        starts_after("claim_queued", lambda claim: claim.exhausted)

        target, name = (jobs, "append_event") if failing == "events" else (container.sessions.repository, "write")
        real_write = getattr(target, name)

        async def write(*args, **kwargs):
            if self._on:
                raise OperationalError("COMMIT", {}, Exception("database is locked"))
            return await real_write(*args, **kwargs)

        monkeypatch.setattr(target, name, write)

    def end(self) -> None:
        self._on = False


async def _sweep(container) -> None:
    """One whole pass of the periodic reaper loop."""
    second_pass = asyncio.Event()
    repository = container.jobs.repository
    real, passes = repository.list_stale_running, 0

    async def first_read_of_a_pass(*args, **kwargs):
        nonlocal passes
        passes += 1
        if passes == 2:
            second_pass.set()
            await asyncio.Event().wait()
        return await real(*args, **kwargs)

    repository.list_stale_running = first_read_of_a_pass
    container.jobs.settings = replace(
        # No auto start: the pass must judge the rows as they are, not run them.
        container.jobs.settings, job_reaper_interval_seconds=0, local_job_auto_start=False
    )
    loop = asyncio.create_task(container.jobs.stale_job_reaper_loop())
    try:
        await asyncio.wait_for(second_pass.wait(), 20)
    finally:
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        repository.list_stale_running = real


async def _an_hour_passes(container) -> None:
    """Nothing has written these sessions or jobs for an hour."""
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    async with container.orm_database.transaction() as db:
        await db.execute(update(SessionRecord).values(updated_at=past))
        await db.execute(update(JobRecord).values(updated_at=fixed_utc_iso(past)))


async def _failure_notices(container) -> list[str]:
    rows = await container.notifications.repository.list_rows(200, viewer_id="nobody")
    return [row["body"] for row in rows if row["eventType"] == "session.failed"]


async def _running_session(container, tmp_path, *, attempts: int = 0) -> str:
    """Session s1 re-run, its job queued; returns the job's id."""
    await _seed(container, tmp_path, status="failed")
    job_id = (await container.session_maintenance.rerun_session("s1"))["job"]["id"]
    if attempts:
        async with container.orm_database.transaction() as db:
            await db.execute(update(JobRecord).values(attempts=attempts))
    return job_id


def _handler_fails(container, monkeypatch, *, meanwhile=None) -> None:
    async def fail(*_args, **_kwargs):
        if meanwhile is not None:
            await meanwhile()
        raise AppError(NO_SPEECH, status_code=422)

    monkeypatch.setattr(container.pipeline, "process_session_by_id", fail)


def _run(scenario) -> Any:
    return asyncio.run(asyncio.wait_for(scenario(), 60))


# --- the three windows ---------------------------------------------------------


@pytest.mark.parametrize("failing", ["events", "sessions"])
@pytest.mark.parametrize("window", ["cancelled", "failed", "exhausted"])
def test_a_job_end_the_database_kept_from_its_session_is_settled_by_the_reaper(
    tmp_path, monkeypatch, window, failing
) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        job_id = await _running_session(container, tmp_path, attempts=3 if window == "exhausted" else 0)
        outage = Outage(container, monkeypatch, failing)

        async def cancel() -> None:
            await container.jobs.cancel(job_id, "Stopped by Dr M.")

        if window == "cancelled":
            _handler_fails(container, monkeypatch, meanwhile=cancel)
        else:
            _handler_fails(container, monkeypatch)
        with contextlib.suppress(OperationalError):
            await container.jobs.run_job(job_id)
        outage.end()

        job = await container.jobs.read(job_id)
        assert job["status"] == ("cancelled" if window == "cancelled" else "failed")
        assert (await container.sessions.read("s1"))["status"] in {"queued", "processing"}, "the window was not hit"

        await _an_hour_passes(container)
        await _sweep(container)

        settled = await container.sessions.read("s1")
        assert settled["status"] == job["status"]
        assert settled["error"] == job["error"]
        notices = await _failure_notices(container)
        if window == "cancelled":
            assert settled["error"] == "Stopped by Dr M."
            assert notices == []
        else:
            assert len(notices) == 1 and job["error"] in notices[0]

        await _an_hour_passes(container)
        before = await container.sessions.read("s1")
        await _sweep(container)
        assert await container.sessions.read("s1") == before, "a second sweep must change nothing"
        assert await _failure_notices(container) == notices, "a second sweep must announce nothing"

        again = await container.session_maintenance.rerun_session("s1")
        assert again["session"]["status"] == "queued"
        assert again["job"]["id"] != job_id
        await container.shutdown()

    _run(scenario)


# --- the records an export and a conversion keep -------------------------------


async def _live_export(container, tmp_path) -> str:
    await _seed(container, tmp_path, status="cropped")
    job = await container.jobs.enqueue("s1", "export_clips", {}, auto_start=False)

    def plan(session: dict[str, Any]) -> None:
        session["clipExport"] = {"planId": "p", "status": "running", "completed": 1, "total": 3, "jobId": job["id"]}

    await container.sessions.update("s1", plan)
    return job["id"]


@pytest.mark.parametrize("failing", ["events", "sessions"])
def test_a_cancelled_export_that_left_its_record_running_is_ended_as_cancelled(
    tmp_path, monkeypatch, failing
) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        job_id = await _live_export(container, tmp_path)
        outage = Outage(container, monkeypatch, failing)
        with contextlib.suppress(OperationalError):
            await container.jobs.cancel(job_id, "Stopped by Dr M.")
        outage.end()
        assert (await container.sessions.read("s1"))["clipExport"]["status"] == "running", "the window was not hit"

        await _an_hour_passes(container)
        await _sweep(container)

        session = await container.sessions.read("s1")
        assert session["clipExport"]["status"] == "failed"
        assert session["clipExport"]["error"] == "Export was cancelled."
        assert session["status"] == "cropped"
        assert await _failure_notices(container) == []
        # The session is free again: another job may take it.
        assert (await container.session_maintenance.rerun_session("s1"))["session"]["status"] == "queued"
        await container.shutdown()

    _run(scenario)


@pytest.mark.parametrize("failing", ["events", "sessions"])
def test_a_failed_export_that_left_its_record_running_is_announced_once(tmp_path, monkeypatch, failing) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        job_id = await _live_export(container, tmp_path)

        async def fail(*_args, **_kwargs):
            raise AppError("The video is unreadable.", status_code=422)

        monkeypatch.setattr(container.clips, "export_clips_by_id", fail)
        outage = Outage(container, monkeypatch, failing)
        with contextlib.suppress(OperationalError):
            await container.jobs.run_job(job_id)
        outage.end()

        for _ in range(2):
            await _an_hour_passes(container)
            await _sweep(container)

        export = (await container.sessions.read("s1"))["clipExport"]
        assert (export["status"], export["error"]) == ("failed", "The video is unreadable.")
        assert len(await _failure_notices(container)) == 1
        await container.shutdown()

    _run(scenario)


@pytest.mark.parametrize("failing", ["events", "sessions"])
def test_a_cancelled_conversion_that_left_its_record_pending_is_ended_as_cancelled(
    tmp_path, monkeypatch, failing
) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        await _seed(container, tmp_path)
        job_id = (await container.session_maintenance.request_media_preparation("s1"))["job"]["id"]
        outage = Outage(container, monkeypatch, failing)
        with contextlib.suppress(OperationalError):
            await container.jobs.cancel(job_id, "Stopped by Dr M.")
        outage.end()

        await _an_hour_passes(container)
        await _sweep(container)

        session = await container.sessions.read("s1")
        media = session["files"]["video"]["media"]
        assert (media["status"], media["error"]) == ("failed", "Conversion was cancelled.")
        assert session["status"] == "completed"
        # "Try again" works.
        assert (await container.session_maintenance.request_media_preparation("s1"))["job"]["id"] != job_id
        await container.shutdown()

    _run(scenario)


# --- what a live sweep must leave alone ----------------------------------------


class _ProcessDied(BaseException):
    """The process going away mid-request: no ``except Exception`` runs."""


async def _admitted_without_a_job(container, monkeypatch) -> None:
    async def die(*_args, **_kwargs):
        raise _ProcessDied

    with monkeypatch.context() as patch:
        patch.setattr(container.jobs, "enqueue", die)
        with pytest.raises(_ProcessDied):
            await container.session_maintenance.rerun_session("s1")


def test_a_fresh_admission_is_left_alone_until_it_has_stood_for_the_timeout(tmp_path, monkeypatch) -> None:
    """Between admission and enqueue a session says ``queued`` with no job.
    The one from the run before is not this run's: its outcome is not used."""

    async def scenario() -> None:
        container = await _container(tmp_path)
        job_id = await _running_session(container, tmp_path)
        _handler_fails(container, monkeypatch)
        await container.jobs.run_job(job_id)
        assert len(await _failure_notices(container)) == 1

        await _an_hour_passes(container)
        await _admitted_without_a_job(container, monkeypatch)
        await _sweep(container)
        assert (await container.sessions.read("s1"))["status"] == "queued"

        await _an_hour_passes(container)
        await _sweep(container)
        session = await container.sessions.read("s1")
        assert session["status"] == "failed"
        assert "no job remains" in session["error"]
        assert "server restart" not in session["error"]
        assert NO_SPEECH not in session["error"]
        assert len(await _failure_notices(container)) == 2
        await container.shutdown()

    _run(scenario)


@pytest.mark.parametrize("claimed", ["export", "conversion"])
def test_a_fresh_export_plan_or_conversion_request_is_left_alone(tmp_path, claimed) -> None:
    """Both write their record first and queue their job after."""

    def record(session: dict[str, Any]) -> dict[str, Any]:
        return session["clipExport"] if claimed == "export" else session["files"]["video"]["media"]

    async def scenario() -> None:
        container = await _container(tmp_path)
        await _seed(container, tmp_path, status="cropped")

        def claim(session: dict[str, Any]) -> None:
            if claimed == "export":
                session["clipExport"] = {"planId": "p", "status": "queued", "jobId": None}
            else:
                session["files"]["video"]["media"] = {"status": "queued"}

        await container.sessions.update("s1", claim)
        before = await container.sessions.read("s1")
        await _sweep(container)
        assert await container.sessions.read("s1") == before

        await _an_hour_passes(container)
        await _sweep(container)
        ended = record(await container.sessions.read("s1"))
        assert ended["status"] == "failed"
        assert ended["error"] and "server restart" not in ended["error"]
        assert await _failure_notices(container) == []
        await container.shutdown()

    _run(scenario)


def test_a_conversion_asked_for_again_is_not_settled_by_the_one_before(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        await _seed(container, tmp_path)
        request = container.session_maintenance.request_media_preparation
        await container.jobs.cancel((await request("s1"))["job"]["id"], "Stopped by Dr M.")

        async def die(*_args, **_kwargs):
            raise _ProcessDied

        monkeypatch.setattr(container.jobs, "enqueue", die)
        with pytest.raises(_ProcessDied):
            await request("s1")
        await _an_hour_passes(container)
        await _sweep(container)

        media = (await container.sessions.read("s1"))["files"]["video"]["media"]
        assert media["status"] == "failed"
        assert "cancelled" not in media["error"]
        await container.shutdown()

    _run(scenario)


def test_a_job_that_ended_a_moment_ago_is_left_to_the_run_that_ended_it(tmp_path, monkeypatch) -> None:
    """A long step writes nothing to the session, so its age says nothing
    about the job: a sweep between the row's end and the session's must not
    settle and announce what the runner is about to."""

    async def scenario() -> None:
        container = await _container(tmp_path)
        job_id = await _running_session(container, tmp_path)
        _handler_fails(container, monkeypatch, meanwhile=lambda: _an_hour_passes(container))
        real = container.jobs.repository.mark_failed

        async def then_the_reaper_passes(*args, **kwargs):
            failed = await real(*args, **kwargs)
            await _sweep(container)
            return failed

        monkeypatch.setattr(container.jobs.repository, "mark_failed", then_the_reaper_passes)
        await container.jobs.run_job(job_id)

        session = await container.sessions.read("s1")
        assert (session["status"], session["error"]) == ("failed", NO_SPEECH)
        assert len(await _failure_notices(container)) == 1
        await container.shutdown()

    _run(scenario)


def _just_before_the_sweeps_write(container, monkeypatch, interleave) -> asyncio.Event:
    """Run ``interleave`` between the sweep's judgement and its first write;
    the event says that moment came."""
    repository = container.sessions.repository
    real, came = repository.write, asyncio.Event()

    async def write(*args, **kwargs):
        monkeypatch.setattr(repository, "write", real)
        await interleave()
        came.set()
        return await real(*args, **kwargs)

    monkeypatch.setattr(repository, "write", write)
    return came


@pytest.mark.parametrize("job_queued", [True, False])
@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_a_run_admitted_between_the_scan_and_the_write_survives(tmp_path, monkeypatch, outcome, job_queued) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        job_id = await _running_session(container, tmp_path)
        repository = container.jobs.repository
        if outcome == "cancelled":
            await repository.mark_cancelled(job_id, "Stopped by Dr M.")
        else:
            claim = await repository.claim_queued(job_id, "worker")
            await repository.mark_failed(job_id, NO_SPEECH, lease=claim.lease)
        await _an_hour_passes(container)

        async def another_worker_settles_it_and_the_user_reruns_it() -> None:
            def settle(session: dict[str, Any]) -> None:
                session["status"] = outcome

            await container.sessions.update("s1", settle)
            if job_queued:
                await container.session_maintenance.rerun_session("s1")
            else:
                await _admitted_without_a_job(container, monkeypatch)

        came = _just_before_the_sweeps_write(
            container, monkeypatch, another_worker_settles_it_and_the_user_reruns_it
        )
        await _sweep(container)

        assert came.is_set()
        session = await container.sessions.read("s1")
        assert (session["status"], session["error"]) == ("queued", None)
        assert await _failure_notices(container) == []
        await container.shutdown()

    _run(scenario)


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_an_export_planned_between_the_scan_and_the_write_survives(tmp_path, monkeypatch, outcome) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        job_id = await _live_export(container, tmp_path)
        repository = container.jobs.repository
        if outcome == "cancelled":
            await repository.mark_cancelled(job_id, "Stopped by Dr M.")
        else:
            claim = await repository.claim_queued(job_id, "worker")
            await repository.mark_failed(job_id, "The video is unreadable.", lease=claim.lease)
        await _an_hour_passes(container)
        planned = {"planId": "newer", "status": "queued", "jobId": None}

        async def a_new_export_is_planned() -> None:
            await container.sessions.update("s1", lambda session: session.update(clipExport=dict(planned)))

        came = _just_before_the_sweeps_write(container, monkeypatch, a_new_export_is_planned)
        await _sweep(container)

        assert came.is_set()
        assert (await container.sessions.read("s1"))["clipExport"] == planned
        assert await _failure_notices(container) == []
        await container.shutdown()

    _run(scenario)


@pytest.mark.parametrize("backend", ["local", "hatchet"])
def test_a_job_queued_or_running_for_long_keeps_its_session(tmp_path, backend) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        container.jobs.settings = replace(container.jobs.settings, job_queue_backend=backend)
        for session_id in ("waiting", "running"):
            await _seed(container, tmp_path, session_id, status="failed")
            await container.session_maintenance.rerun_session(session_id)
        running = (await container.jobs.list_jobs("running"))[0]
        await _an_hour_passes(container)
        # Its heartbeat is fresh: the reaper has nothing to requeue.
        await container.jobs.repository.claim_queued(running["id"], "another-worker")

        await _sweep(container)

        for session_id in ("waiting", "running"):
            assert (await container.sessions.read(session_id))["status"] == "queued"
        assert await _failure_notices(container) == []
        await container.shutdown()

    _run(scenario)


def test_a_hatchet_worker_settles_a_lost_end_too(tmp_path) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        container.jobs.settings = replace(container.jobs.settings, job_queue_backend="hatchet")
        job_id = await _running_session(container, tmp_path)
        await container.jobs.repository.mark_cancelled(job_id, "Stopped by Dr M.")
        await _an_hour_passes(container)
        await _sweep(container)
        session = await container.sessions.read("s1")
        assert (session["status"], session["error"]) == ("cancelled", "Stopped by Dr M.")
        await container.shutdown()

    _run(scenario)


def test_a_join_that_failed_after_handing_its_session_on_does_not_settle_it(tmp_path) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        await _seed(container, tmp_path, status="queued")
        repository = container.jobs.repository
        join = await container.jobs.enqueue("s1", "stitch_recording", {}, auto_start=False)
        claim = await repository.claim_queued(join["id"], "worker")
        successor = await container.jobs.enqueue(
            "s1", "process_session", {}, auto_start=False, handoff_from="stitch_recording"
        )
        await repository.mark_failed(join["id"], "Could not delete a part.", lease=claim.lease)

        def handed_on(session: dict[str, Any]) -> None:
            session["files"]["video"]["stitch"] = {"method": "copy"}
            session["job"] = container.jobs.public_job(successor)

        await container.sessions.update("s1", handed_on)
        await _an_hour_passes(container)
        await _sweep(container)
        assert (await container.sessions.read("s1"))["status"] == "queued"

        # Once the successor is over, it is the successor that speaks.
        await repository.mark_cancelled(successor["id"], "Stopped by Dr M.")
        await _an_hour_passes(container)
        await _sweep(container)
        session = await container.sessions.read("s1")
        assert (session["status"], session["error"]) == ("cancelled", "Stopped by Dr M.")
        assert await _failure_notices(container) == []
        await container.shutdown()

    _run(scenario)


# --- the same sweep at startup -------------------------------------------------


def test_a_restart_settles_from_the_job_row_too(tmp_path, monkeypatch) -> None:
    """At boot no run can be alive, so nothing has to stand for the timeout."""

    async def scenario() -> None:
        container = await _container(tmp_path)
        job_id = await _running_session(container, tmp_path)
        await container.jobs.repository.mark_cancelled(job_id, "Stopped by Dr M.")
        await container.jobs.startup(dispatch_queued=False)
        session = await container.sessions.read("s1")
        assert (session["status"], session["error"]) == ("cancelled", "Stopped by Dr M.")
        assert await _failure_notices(container) == []
        await container.shutdown()

    _run(scenario)


def test_one_session_that_cannot_be_settled_does_not_stop_the_rest(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        for session_id in ("s1", "s2"):
            await _seed(container, tmp_path, session_id, status="failed")
            job = (await container.session_maintenance.rerun_session(session_id))["job"]
            await container.jobs.repository.mark_cancelled(job["id"], "Stopped by Dr M.")
        await _an_hour_passes(container)

        real, broken = container.sessions.repository.write, []

        async def write(session, *args, **kwargs):
            if not broken:
                broken.append(session["id"])
            if session["id"] in broken:
                raise OperationalError("COMMIT", {}, Exception("disk I/O error"))
            return await real(session, *args, **kwargs)

        monkeypatch.setattr(container.sessions.repository, "write", write)
        await _sweep(container)
        monkeypatch.setattr(container.sessions.repository, "write", real)
        statuses = sorted([(await container.sessions.read(sid))["status"] for sid in ("s1", "s2")])
        assert statuses == ["cancelled", "queued"]

        await _sweep(container)
        assert (await container.sessions.read(broken[0]))["status"] == "cancelled"
        await container.shutdown()

    _run(scenario)
