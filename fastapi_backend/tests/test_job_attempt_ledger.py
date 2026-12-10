"""Startup recovery closes the attempt it interrupts (L2).

``job_attempts`` is the history of a job's runs: one row per claim, closed
when that run ends. Every way a run ends closes its row — a finish, a retried
failure, a lease-fenced requeue, Hatchet's retry preparation — except the
bulk requeue at API startup, which moved the job back to ``queued`` and left
the killed run's attempt ``running`` with no end, for ever. The next claim
then opened a second attempt beside it, so the ledger said two runs were
executing one job at once.
"""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import select

from app.database.models import JobAttemptRecord
from app.database.orm import OrmDatabase
from app.repositories.job_repository import JobRepository


def _queued_job(job_id: str = "job-1", *, attempts: int = 0, max_attempts: int = 3) -> dict[str, Any]:
    return {
        "id": job_id,
        "sessionId": "session-1",
        "taskType": "process_session",
        "status": "queued",
        "attempts": attempts,
        "maxAttempts": max_attempts,
        "createdAt": "2026-01-01T00:00:00Z",
        "queuedAt": "2026-01-01T00:00:01Z",
        "startedAt": None,
        "endedAt": None,
        "error": None,
        "payload": {"workflow": "standard"},
    }


async def _attempts(database: OrmDatabase, job_id: str = "job-1") -> list[tuple[int, str | None, str, bool]]:
    """``(attempt_number, worker_id, status, ended)`` for each attempt, oldest first."""
    async with database.session() as db:
        rows = (
            await db.scalars(
                select(JobAttemptRecord)
                .where(JobAttemptRecord.job_id == job_id)
                .order_by(JobAttemptRecord.attempt_number, JobAttemptRecord.id)
            )
        ).all()
    return [(row.attempt_number, row.worker_id, row.status, row.ended_at is not None) for row in rows]


def test_a_restart_closes_the_attempt_it_interrupted(tmp_path) -> None:
    async def scenario() -> list[tuple[int, str | None, str, bool]]:
        database = OrmDatabase(tmp_path / "osce_marker.sqlite3")
        repository = JobRepository(database)
        await repository.write(_queued_job())
        assert (await repository.claim_queued("job-1", "worker-1")).claimed

        await repository.recover_interrupted_jobs()  # the API restarts mid-run

        claim = await repository.claim_queued("job-1", "worker-2")
        assert claim.claimed
        assert await repository.mark_succeeded("job-1", lease=claim.lease) is not None
        ledger = await _attempts(database)
        await database.shutdown()
        return ledger

    assert asyncio.run(scenario()) == [
        (1, "worker-1", "interrupted", True),
        (2, "worker-2", "succeeded", True),
    ]


def test_a_recovered_job_leaves_no_attempt_open_while_it_waits(tmp_path) -> None:
    """Between the restart and the next claim nothing is executing the job,
    so nothing in the ledger may say otherwise."""

    async def scenario() -> tuple[list[dict[str, Any]], list[tuple[int, str | None, str, bool]]]:
        database = OrmDatabase(tmp_path / "osce_marker.sqlite3")
        repository = JobRepository(database)
        await repository.write(_queued_job())
        assert (await repository.claim_queued("job-1", "worker-1")).claimed

        recovered = await repository.recover_interrupted_jobs()
        ledger = await _attempts(database)
        await database.shutdown()
        return recovered, ledger

    recovered, ledger = asyncio.run(scenario())
    assert [job["status"] for job in recovered] == ["queued"]
    assert ledger == [(1, "worker-1", "interrupted", True)]


def test_an_exhausted_job_recovered_at_boot_ends_its_last_attempt(tmp_path) -> None:
    """The last allowed attempt is interrupted; the next claim finds nothing
    left to try and fails the job. Its final attempt must not stay open."""

    async def scenario() -> tuple[str, list[tuple[int, str | None, str, bool]]]:
        database = OrmDatabase(tmp_path / "osce_marker.sqlite3")
        repository = JobRepository(database)
        await repository.write(_queued_job(max_attempts=1))
        assert (await repository.claim_queued("job-1", "worker-1")).claimed

        await repository.recover_interrupted_jobs()
        verdict = await repository.claim_queued("job-1", "worker-2")
        ledger = await _attempts(database)
        await database.shutdown()
        return verdict.outcome, ledger

    outcome, ledger = asyncio.run(scenario())
    assert outcome == "exhausted"
    assert ledger == [(1, "worker-1", "interrupted", True)]


def test_recovery_closes_an_attempt_an_earlier_restart_left_open(tmp_path) -> None:
    """A database upgraded from before this fix already holds open attempts
    for jobs no run is executing (queued again, or finished since). Recovery
    runs only when no run is alive anywhere, so it closes every one of them."""

    async def scenario() -> list[tuple[int, str | None, str, bool]]:
        database = OrmDatabase(tmp_path / "osce_marker.sqlite3")
        repository = JobRepository(database)
        await repository.write(_queued_job(attempts=1))
        async with database.transaction() as db:
            db.add(
                JobAttemptRecord(
                    job_id="job-1",
                    attempt_number=1,
                    worker_id="worker-0",
                    status="running",
                    started_at="2026-01-01T00:00:02Z",
                )
            )

        await repository.recover_interrupted_jobs()
        ledger = await _attempts(database)
        await database.shutdown()
        return ledger

    assert asyncio.run(scenario()) == [(1, "worker-0", "interrupted", True)]
