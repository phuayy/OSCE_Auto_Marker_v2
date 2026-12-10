"""Job timestamps are fixed-width ISO-8601 UTC text, so string order is time order.

The queue orders and compares ``jobs`` timestamps as the TEXT they are stored
as (``JobRecord``). That is only sound when every stored value has one width:
``2026-01-01T00:00:05Z`` sorts *after* ``2026-01-01T00:00:05.750000Z`` (``'Z'``
> ``'.'``), so a whole-second stamp jumped ahead of later jobs in the same
second. ``datetime.isoformat()`` drops the fraction on a whole second, so the
app's own writer produced that shape whenever the clock landed on one.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from alembic import command
from sqlalchemy import create_engine, text

from app.core import utils
from app.core.utils import utc_now_iso
from app.database.change_tracking import verify_change_tracking
from app.database.migration_runner import _build_config, to_sync_url
from app.database.orm import OrmDatabase
from app.repositories.job_repository import JobRepository


def _job(job_id: str, created_at: str, **overrides) -> dict:
    job = {
        "id": job_id,
        "sessionId": f"session-{job_id}",
        "taskType": "process_session",
        "status": "queued",
        "attempts": 0,
        "maxAttempts": 3,
        "createdAt": created_at,
        "queuedAt": created_at,
        "startedAt": None,
        "endedAt": None,
        "error": None,
        "payload": {},
    }
    job.update(overrides)
    return job


# Four jobs in creation order, written the ways a job timestamp has been
# spelled: a whole second (isoformat() on a zero microsecond), the offset form,
# a short fraction, and the full microsecond form utc_now_iso emits.
CHRONOLOGICAL = [
    ("j0", "2026-01-01T00:00:04.900000Z"),
    ("j1", "2026-01-01T00:00:05Z"),
    ("j2", "2026-01-01T00:00:05.25+00:00"),
    ("j3", "2026-01-01T00:00:05.750000Z"),
]
NEWEST_FIRST = [job_id for job_id, _ in reversed(CHRONOLOGICAL)]


def test_utc_now_iso_keeps_the_fraction_on_a_whole_second(monkeypatch) -> None:
    class _WholeSecondClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, 0, 0, 5, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(utils, "datetime", _WholeSecondClock)

    assert utc_now_iso() == "2026-01-01T00:00:05.000000Z"


def test_job_list_is_newest_first_whatever_width_each_stamp_was_written_in(tmp_path) -> None:
    async def scenario() -> tuple[list[str], list[str], list[str]]:
        database = OrmDatabase(tmp_path / "osce_marker.sqlite3")
        repository = JobRepository(database)
        try:
            for job_id, created_at in CHRONOLOGICAL:
                await repository.write(_job(job_id, created_at))
            listed = [job["id"] for job in await repository.read_all()]
            paged: list[str] = []
            after = None
            while rows := await repository.read_page(limit=1, after=after):
                paged.append(rows[0]["id"])
                after = (rows[0]["createdAt"], rows[0]["id"])
            dispatch_order = [job["id"] for job in await repository.list_queued()]
            return listed, paged, dispatch_order
        finally:
            await database.shutdown()

    listed, paged, dispatch_order = asyncio.run(scenario())

    assert listed == NEWEST_FIRST
    assert paged == NEWEST_FIRST
    assert dispatch_order == list(reversed(NEWEST_FIRST))


def test_a_job_reads_back_its_instant_in_the_one_fixed_width_form(tmp_path) -> None:
    async def scenario() -> dict:
        database = OrmDatabase(tmp_path / "osce_marker.sqlite3")
        repository = JobRepository(database)
        try:
            await repository.write(_job("j1", "2026-01-01T00:00:05Z", lockedAt="2026-01-01T08:00:05+08:00"))
            return await repository.read("j1")
        finally:
            await database.shutdown()

    job = asyncio.run(scenario())

    assert job["createdAt"] == "2026-01-01T00:00:05.000000Z"
    assert job["queuedAt"] == "2026-01-01T00:00:05.000000Z"
    assert job["lockedAt"] == "2026-01-01T00:00:05.000000Z"


def _sync_url(path) -> str:
    return to_sync_url(OrmDatabase._normalize_url(path))


def test_migration_rewrites_stored_job_timestamps_to_the_fixed_width_form(tmp_path) -> None:
    path = tmp_path / "old.sqlite3"
    command.upgrade(_build_config(_sync_url(path)), "0018")
    engine = create_engine(_sync_url(path))
    with engine.begin() as connection:
        for job_id, created_at in CHRONOLOGICAL:
            connection.execute(
                text(
                    "INSERT INTO jobs (id, session_id, task_type, status, attempts, max_attempts, "
                    "payload_json, created_at, queued_at, updated_at) "
                    "VALUES (:id, 's', 'process_session', 'queued', 0, 3, '{}', :c, :c, :c)"
                ),
                {"id": job_id, "c": created_at},
            )
        connection.execute(
            text(
                "INSERT INTO job_attempts (job_id, attempt_number, worker_id, status, started_at, ended_at) "
                "VALUES ('j1', 1, 'w', 'failed', '2026-01-01T00:00:05Z', '2026-01-01T00:00:06+00:00')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO job_events (job_id, event_type, message, payload_json, created_at) "
                "VALUES ('j1', 'queued', NULL, '{}', '2026-01-01T00:00:05Z')"
            )
        )
    engine.dispose()

    command.upgrade(_build_config(_sync_url(path)), "head")

    engine = create_engine(_sync_url(path))
    try:
        with engine.connect() as connection:
            newest_first = [row[0] for row in connection.execute(text("SELECT id FROM jobs ORDER BY created_at DESC"))]
            j1 = connection.execute(
                text("SELECT created_at, queued_at, updated_at FROM jobs WHERE id = 'j1'")
            ).one()
            attempt = connection.execute(text("SELECT started_at, ended_at FROM job_attempts")).one()
            event = connection.execute(text("SELECT created_at FROM job_events")).one()
    finally:
        engine.dispose()

    assert newest_first == NEWEST_FIRST
    assert tuple(j1) == ("2026-01-01T00:00:05.000000Z",) * 3
    assert tuple(attempt) == ("2026-01-01T00:00:05.000000Z", "2026-01-01T00:00:06.000000Z")
    assert event[0] == "2026-01-01T00:00:05.000000Z"

    async def triggers() -> None:
        database = OrmDatabase(path)
        try:
            await verify_change_tracking(database.engine)
        finally:
            await database.shutdown()

    asyncio.run(triggers())
