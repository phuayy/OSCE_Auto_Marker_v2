from __future__ import annotations

import asyncio
import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.json_utils import read_json_file
from app.core.utils import fixed_utc_iso, normalize_utc_iso, utc_now_iso
from app.database.models import JobAttemptRecord, JobEventRecord, JobRecord, SessionRecord
from app.database.orm import OrmDatabase
from app.domain.sessions import ensure_source_video_kept
from app.domain.jobs import (
    ACTIVE_JOB_STATUSES,
    IN_PROGRESS_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    JobStatus,
)


# Attempt rows are closed with the same status word the job ended on, except an
# attempt cut short by a restart, which is neither a success nor a failure of
# the work itself.
ATTEMPT_INTERRUPTED = "interrupted"
ATTEMPT_RUNNING = "running"
INTERRUPTED_BY_RESTART = "Interrupted by a server restart."

# Where a job's payload records the engine run it was handed to (Hatchet's run
# id, when it was dispatched, which task). ``LEGACY_DISPATCH_RUN_ID_KEY`` is the
# flat spelling older rows carry; both are stripped together.
DISPATCH_PAYLOAD_KEY = "hatchet"
LEGACY_DISPATCH_RUN_ID_KEY = "hatchetRunId"


@dataclass(frozen=True)
class JobClaim:
    """Outcome of trying to take a queued job for execution.

    ``claimed``    — ``job`` is now ``running`` under ``lease``, minted for this
                     one claim; every later owner write (heartbeat, finish,
                     interruption requeue) presents it, so the row belongs to
                     this run and not merely to this worker process.
    ``not_queued`` — the row is no longer queued (it was cancelled, or it
                     already finished); ``job`` is the current row.
    ``held``       — the row is ``running`` under another worker: a second
                     engine run for the same job lost the claim to the live one.
                     Not a failure and not retryable — the holder owns the job.
    ``exhausted``  — the row was queued but had no attempts left, so it has just
                     been marked ``failed``; ``job`` is that failed row. The caller
                     owns the consequence: a session waiting on this job must be
                     failed too, or it sits in flight forever.
    """

    outcome: str
    job: dict[str, Any]
    lease: str | None = None

    @property
    def claimed(self) -> bool:
        return self.outcome == "claimed"

    @property
    def exhausted(self) -> bool:
        return self.outcome == "exhausted"

    @property
    def held(self) -> bool:
        return self.outcome == "held"


class JobRepository:
    """The queue's storage, on the same SQLAlchemy engine as everything else.

    This layer used to run on a second, raw-SQL connection pool of its own
    (``app/database/connection.py``) with its schema written out by hand in
    ``app/database/schema.py``. One database with two pools and two schema
    sources meant Alembic had to be told to ignore half of it, ``alembic check``
    could not detect drift there, and a PostgreSQL deployment opened two sets of
    connections for one application. The tables are ordinary models now
    (``JobRecord`` and friends); the SQL below is the same SQL, expressed once.

    Two properties the queue depends on and that survived the move verbatim:

    * **A claim is a conditional update, not a read-then-write.** Whoever's
      ``UPDATE ... WHERE status = 'queued'`` matches a row owns the job; a
      second worker's matches nothing. That is what makes the claim atomic on
      SQLite and PostgreSQL alike without either a lock table or
      ``SELECT FOR UPDATE``.
    * **Timestamps are fixed-width ISO-8601 UTC text**
      (``YYYY-MM-DDTHH:MM:SS.ffffffZ``, ``app.core.utils.fixed_utc_iso``).
      They are compared and ordered as strings and travel to the browser
      as-is, which is sound only because every value has the one width;
      see ``JobRecord``.

    Every method here that reads a row and then writes it back inside the same
    ``transaction()`` calls :meth:`OrmDatabase.ensure_write_locked` as its
    first statement. On SQLite in WAL mode, ``transaction()``'s ``BEGIN`` is
    deferred: an unlocked first statement — a read — takes only a snapshot,
    and if another connection commits before this one's later write, that
    write fails with ``SQLITE_BUSY_SNAPSHOT`` instead of waiting its turn
    (``busy_timeout`` only retries lock contention, not a stale snapshot).
    ``ensure_write_locked`` takes the write lock up front instead (a no-op on
    PostgreSQL, and idempotent if this ``transaction()`` turns out to be
    nested inside a caller's ``unit_of_work()`` that already took it), so every
    read that follows is already looking at the version it is about to update.
    This is deliberately ``transaction()`` plus an explicit lock rather than
    ``unit_of_work()`` itself: unlike ``transaction()``, a *nested*
    ``unit_of_work()`` call does not flush before returning, and this
    repository's callers (``JobQueueService.create_waiting_job`` chief among
    them) rely on one repository call's write being flushed — visible to the
    next statement on this session — before the next repository call runs, in
    a schema with no ORM ``relationship()`` wiring between these tables to let
    SQLAlchemy infer that insert order on its own. A method that only ever
    executes a single conditional ``UPDATE`` with no prior read
    (``touch_heartbeat``) has nothing to protect and takes no lock.
    """

    def __init__(self, database: OrmDatabase | Path, legacy_jobs_dir: Path | None = None) -> None:
        if isinstance(database, OrmDatabase):
            self.database = database
            self.legacy_jobs_dir = legacy_jobs_dir
        else:
            # Legacy call shape: a jobs directory of JSON files, with the
            # database beside it at the layout's usual place.
            self.database = OrmDatabase(database.parent / "database" / "osce_marker.sqlite3")
            self.legacy_jobs_dir = database

    async def initialize(self) -> None:
        await self.database.initialize()
        await self.migrate_legacy_jobs()

    async def migrate_legacy_jobs(self) -> int:
        if self.legacy_jobs_dir is None or not self.legacy_jobs_dir.exists():
            return 0

        migrated = 0
        for path in self.legacy_jobs_dir.glob("*.json"):
            payload = await asyncio.to_thread(read_json_file, path)
            if not isinstance(payload, dict) or not payload.get("id"):
                continue
            if await self.exists(str(payload["id"])):
                continue
            await self.write(payload)
            migrated += 1
        return migrated

    # --- reads ---------------------------------------------------------------

    async def exists(self, job_id: str) -> bool:
        async with self.database.session() as db:
            found = await db.scalar(select(JobRecord.id).where(JobRecord.id == job_id))
            return found is not None

    async def read(self, job_id: str) -> dict[str, Any]:
        async with self.database.session() as db:
            return _to_job_dict(await self._require(db, job_id))

    async def read_all(self) -> list[dict[str, Any]]:
        async with self.database.session() as db:
            rows = await db.scalars(select(JobRecord).order_by(JobRecord.created_at.desc()))
            return [_to_job_dict(row) for row in rows]

    async def read_page(
        self, *, limit: int, after: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """The same rows as :meth:`read_all`, newest first, keyset-paginated.

        ``read_all`` is unbounded and only ever safe for a single session's own
        jobs (``list_for_session``, naturally small) or internal recovery. The
        unscoped job list grows for the life of the deployment, so the HTTP
        listing pages through here instead — the same ``(sortKey, id)``
        contract as the session index (see ``app/core/pagination_cursor.py``),
        with ``id`` as the tiebreak so two jobs created in the same instant
        still produce a total order across pages.

        ``created_at`` is compared as the TEXT it is stored as (see the module
        docstring), not parsed into a datetime, so a page boundary can never
        drift from the exact string a row was written with.
        """
        statement = select(JobRecord).order_by(JobRecord.created_at.desc(), JobRecord.id.desc())
        if after is not None:
            created_at, job_id = after
            statement = statement.where(or_(
                JobRecord.created_at < created_at,
                and_(JobRecord.created_at == created_at, JobRecord.id < job_id),
            ))
        statement = statement.limit(limit)
        async with self.database.session() as db:
            rows = await db.scalars(statement)
            return [_to_job_dict(row) for row in rows]

    async def list_for_session(self, session_id: str) -> list[dict[str, Any]]:
        async with self.database.session() as db:
            rows = await db.scalars(
                select(JobRecord)
                .where(JobRecord.session_id == session_id)
                .order_by(JobRecord.created_at.desc())
            )
            return [_to_job_dict(row) for row in rows]

    async def list_queued(self, *, untouched_for_seconds: int | None = None) -> list[dict[str, Any]]:
        """Queued jobs in dispatch order; with ``untouched_for_seconds``, only
        the rows nothing has written for that long."""
        statement = _queued_in_order()
        if untouched_for_seconds is not None:
            statement = statement.where(JobRecord.updated_at < _iso_seconds_ago(untouched_for_seconds))
        async with self.database.session() as db:
            return [_to_job_dict(row) for row in await db.scalars(statement)]

    async def find_active(self, session_id: str, task_type: str) -> dict[str, Any] | None:
        async with self.database.session() as db:
            row = await db.scalar(
                select(JobRecord)
                .where(
                    JobRecord.session_id == session_id,
                    JobRecord.task_type == task_type,
                    JobRecord.status.in_(sorted(ACTIVE_JOB_STATUSES)),
                )
                .order_by(JobRecord.created_at.desc())
                .limit(1)
            )
            return _to_job_dict(row) if row is not None else None

    async def find_in_progress(self, session_id: str, task_types: Collection[str]) -> dict[str, Any] | None:
        """The newest queued or running job of one of ``task_types`` for a session.

        Queued or running only: a job still waiting for its upload is not
        working on the session, and ``enqueue`` adopts it rather than refusing.
        """
        async with self.database.session() as db:
            row = await db.scalar(
                select(JobRecord)
                .where(
                    JobRecord.session_id == session_id,
                    JobRecord.task_type.in_(sorted(task_types)),
                    JobRecord.status.in_(sorted(IN_PROGRESS_JOB_STATUSES)),
                )
                .order_by(JobRecord.created_at.desc())
                .limit(1)
            )
            return _to_job_dict(row) if row is not None else None

    async def in_progress_session_ids(self, task_types: Collection[str]) -> set[str]:
        """Sessions with a queued or running job of one of ``task_types``."""
        async with self.database.session() as db:
            rows = await db.scalars(
                select(JobRecord.session_id)
                .where(
                    JobRecord.task_type.in_(sorted(task_types)),
                    JobRecord.status.in_(sorted(IN_PROGRESS_JOB_STATUSES)),
                )
                .distinct()
            )
            return {str(session_id) for session_id in rows}

    async def count_in_statuses(self, statuses: frozenset[str]) -> int:
        async with self.database.session() as db:
            count = await db.scalar(
                select(func.count()).select_from(JobRecord).where(JobRecord.status.in_(sorted(statuses)))
            )
            return int(count or 0)

    # --- writes --------------------------------------------------------------

    async def write(self, job: dict[str, Any]) -> None:
        """Insert the job, or replace every column of an existing one.

        ``merge`` rather than a dialect-specific upsert: the statement has to
        work on both backends, and this is not a hot path (enqueue, and the
        one-off legacy import).

        This is a whole-row write from the caller's snapshot, so it is only
        safe where nothing else can be writing the row: creating one, or
        (re)queuing inside ``JobQueueService``'s enqueue critical section,
        where ``find_active`` has just proven no worker holds it. Once a job
        is queued it belongs to whichever worker's ``claim_queued`` matches
        first, and a ``merge()`` of a pre-claim snapshot would silently put the
        row back to ``queued`` with no lock — undoing that claim. Anything
        that edits a job after it has been handed out goes through a
        column-scoped, predicated update instead (:meth:`record_dispatch`,
        :meth:`clear_dispatch_if_queued`, :meth:`rerun`).
        """
        columns = _columns_from_job_dict(job)
        # merge() reads the row by primary key before writing it — read then
        # write, so this takes the write lock up front (see the class
        # docstring) even though write() itself never inspects the read.
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            await db.merge(JobRecord(**columns))

    async def delete_for_session(self, session_id: str) -> int:
        """Delete every job for a session plus its attempt/event rows.

        Keep the explicit child-first deletion on both backends. Runtime SQLite
        connections now enforce foreign keys as PostgreSQL does; cascades also
        protect writes that bypass this repository.
        """
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            job_ids = list(
                await db.scalars(select(JobRecord.id).where(JobRecord.session_id == session_id))
            )
            if not job_ids:
                return 0
            for model in (JobAttemptRecord, JobEventRecord):
                await db.execute(
                    delete(model)
                    .where(model.job_id.in_(job_ids))
                    .execution_options(synchronize_session=False)
                )
            await db.execute(
                delete(JobRecord)
                .where(JobRecord.session_id == session_id)
                .execution_options(synchronize_session=False)
            )
            return len(job_ids)

    async def recover_interrupted_jobs(self) -> list[dict[str, Any]]:
        """Requeue everything a stopped process left ``running``, then return the
        whole queue in dispatch order.

        The attempts those runs held are closed as ``interrupted`` in the same
        transaction, so the ledger never shows a killed run beside the next
        claim's. Every open attempt is closed, not only those of the jobs
        requeued here: recovery runs only where no run can be alive (API role,
        local backend, before dispatch), so an open attempt is always a dead
        run's, including one an earlier build's restart left behind.
        """
        now = utc_now_iso()
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            await db.execute(
                update(JobAttemptRecord)
                .where(JobAttemptRecord.ended_at.is_(None))
                .values(status=ATTEMPT_INTERRUPTED, ended_at=now, error=INTERRUPTED_BY_RESTART)
                .execution_options(synchronize_session=False)
            )
            await db.execute(
                update(JobRecord)
                .where(JobRecord.status == JobStatus.RUNNING)
                .values(
                    status=JobStatus.QUEUED,
                    queued_at=func.coalesce(JobRecord.queued_at, now),
                    started_at=None,
                    ended_at=None,
                    requeued_at=now,
                    locked_by=None,
                    locked_at=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            return [_to_job_dict(row) for row in await db.scalars(_queued_in_order())]

    async def requeue_interrupted_job(
        self, job_id: str, reason: str, *, lease: str | None, stale_after_seconds: int | None = None
    ) -> dict[str, Any]:
        """Return a ``running`` row to ``queued`` — only while ``lease`` still holds it.

        The caller names the claim it is ending (``None`` for a row locked by
        nobody). A row re-claimed since — by another process, or by another run
        in this one — holds a different lease and is left alone, and its open
        attempt with it.

        ``stale_after_seconds`` is for a caller that is not the holder (the
        stale-job reaper): the heartbeat must still be older than that when the
        ``UPDATE`` runs, so a heartbeat the live run wrote after the caller's
        scan keeps the row. The run ending its own claim passes nothing.
        """
        now = utc_now_iso()
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            row = await self._require(db, job_id)
            if row.status == JobStatus.RUNNING:
                attempt_number = int(row.attempts or 0)
                conditions = [
                    JobRecord.id == job_id,
                    JobRecord.status == JobStatus.RUNNING,
                    JobRecord.locked_by == lease,
                ]
                if stale_after_seconds is not None:
                    conditions.append(JobRecord.locked_at < _iso_seconds_ago(stale_after_seconds))
                result = await db.execute(
                    update(JobRecord)
                    .where(*conditions)
                    .values(
                        status=JobStatus.QUEUED,
                        queued_at=func.coalesce(JobRecord.queued_at, now),
                        started_at=None,
                        ended_at=None,
                        requeued_at=now,
                        locked_by=None,
                        locked_at=None,
                        error=reason,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount == 1:
                    await self._close_open_attempt(
                        db, job_id, attempt_number, status=ATTEMPT_INTERRUPTED, ended_at=now, error=reason
                    )
                await db.refresh(row)
            return _to_job_dict(row)

    async def requeue_failed_run(self, job_id: str, error: str, *, lease: str) -> dict[str, Any] | None:
        """End the attempt ``lease`` holds as failed and queue the job's next one,
        in one write.

        For a failure that will be retried. Recording ``failed`` first and
        requeueing second left a window in which the row looked final to
        everyone else, and another run's retry preparation could take it.
        Fenced like :meth:`_finish`: ``None`` when this run no longer owns the
        row, and nothing changes.
        """
        now = utc_now_iso()
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            row = await self._require(db, job_id)
            attempt_number = int(row.attempts or 0)
            result = await db.execute(
                update(JobRecord)
                .where(
                    JobRecord.id == job_id,
                    JobRecord.status == JobStatus.RUNNING,
                    JobRecord.locked_by == lease,
                )
                .values(
                    status=JobStatus.QUEUED,
                    queued_at=now,
                    started_at=None,
                    ended_at=None,
                    requeued_at=now,
                    locked_by=None,
                    locked_at=None,
                    error=error,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                return None
            if attempt_number > 0:
                await self._close_open_attempt(
                    db, job_id, attempt_number, status=JobStatus.FAILED, ended_at=now, error=error
                )
            await db.refresh(row)
            return _to_job_dict(row)

    async def prepare_retry_attempt(
        self, job_id: str, reason: str, *, stale_after_seconds: int
    ) -> dict[str, Any]:
        """Return a dead run's ``running`` row to ``queued`` for the next attempt.

        A ``failed`` row is final and left alone: a failure that will be
        retried never lands there (:meth:`requeue_failed_run`), so ``failed``
        means no retry follows, and a duplicate run must not revive it.

        A ``running`` row is only requeued when it is provably not alive: its
        heartbeat is older than ``stale_after_seconds`` (the reaper's own
        staleness rule, see :meth:`list_stale_running`). A *fresh* row is a
        live run, whichever process holds it — another worker's, or this
        retrying run's own process, which may be executing the job in another
        slot — and requeuing it would execute the pipeline twice. The rule is
        part of the ``UPDATE``'s predicate, so it is judged at write time, not
        on a snapshot.
        """
        now = utc_now_iso()
        cutoff = _iso_seconds_ago(stale_after_seconds)
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            row = await self._require(db, job_id)
            attempts = int(row.attempts or 0)
            result = await db.execute(
                update(JobRecord)
                .where(
                    JobRecord.id == job_id,
                    JobRecord.attempts < JobRecord.max_attempts,
                    JobRecord.status == JobStatus.RUNNING,
                    JobRecord.locked_at < cutoff,
                )
                .values(
                    status=JobStatus.QUEUED,
                    queued_at=now,
                    started_at=None,
                    ended_at=None,
                    requeued_at=now,
                    locked_by=None,
                    locked_at=None,
                    error=reason,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount == 1 and attempts > 0:
                await self._close_open_attempt(
                    db, job_id, attempts, status=ATTEMPT_INTERRUPTED, ended_at=now, error=reason
                )
            await db.refresh(row)
            return _to_job_dict(row)

    async def claim_queued(self, job_id: str, worker_id: str) -> JobClaim:
        """Take a queued job for ``worker_id``, under a lease minted for this claim.

        The lease (``<worker_id>/<hex>``) is what ``locked_by`` holds, so the
        row belongs to this one run: a second run in the same process gets a
        different lease and cannot act as its owner.
        """
        lease = f"{worker_id}/{uuid4().hex}"
        now = utc_now_iso()
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            row = await self._require(db, job_id)
            if row.status != JobStatus.QUEUED:
                return _unclaimed(row)

            if int(row.attempts or 0) >= int(row.max_attempts or 1):
                # Queued with nothing left to try: the row can never run, so it
                # is failed here and the caller is told, because the session
                # waiting on it has to be failed too.
                await db.execute(
                    update(JobRecord)
                    .where(JobRecord.id == job_id, JobRecord.status == JobStatus.QUEUED)
                    .values(
                        status=JobStatus.FAILED,
                        ended_at=now,
                        error="Maximum retry attempts reached.",
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                await db.refresh(row)
                outcome = "exhausted" if row.status == JobStatus.FAILED else "not_queued"
                return JobClaim(outcome, _to_job_dict(row))

            next_attempt = int(row.attempts or 0) + 1
            # The predicate is the lock: exactly one concurrent claimer's UPDATE
            # matches a queued row, and every other one matches nothing.
            result = await db.execute(
                update(JobRecord)
                .where(JobRecord.id == job_id, JobRecord.status == JobStatus.QUEUED)
                .values(
                    status=JobStatus.RUNNING,
                    attempts=next_attempt,
                    started_at=now,
                    ended_at=None,
                    error=None,
                    locked_by=lease,
                    locked_at=now,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            await db.refresh(row)
            if (
                result.rowcount != 1
                or row.status != JobStatus.RUNNING
                or str(row.locked_by or "") != lease
            ):
                return _unclaimed(row)

            db.add(
                JobAttemptRecord(
                    job_id=job_id,
                    attempt_number=next_attempt,
                    worker_id=worker_id,
                    status=ATTEMPT_RUNNING,
                    started_at=now,
                )
            )
            return JobClaim("claimed", _to_job_dict(row), lease)

    async def touch_heartbeat(self, job_id: str, lease: str) -> bool:
        """Refresh ``locked_at`` for a job the run holding ``lease`` is still
        executing. Returns whether the row still matched — a job cancelled or
        reclaimed out from under a stale heartbeat loop should stop quietly,
        not keep touching a row it no longer owns.

        The conditional UPDATE (status + locked_by) is the same shape
        :meth:`claim_queued` uses to make its own write safe without a lock:
        whoever's predicate matches is the only writer that mattered.
        """
        now = utc_now_iso()
        async with self.database.transaction() as db:
            result = await db.execute(
                update(JobRecord)
                .where(
                    JobRecord.id == job_id,
                    JobRecord.status == JobStatus.RUNNING,
                    JobRecord.locked_by == lease,
                )
                .values(locked_at=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
        return result.rowcount == 1

    async def list_stale_running(self, older_than_seconds: int) -> list[dict[str, Any]]:
        """Rows claimed as ``running`` whose heartbeat has gone quiet for
        longer than ``older_than_seconds`` — evidence the worker that claimed
        them is gone (crashed task, dead process), not merely that the step
        is taking a while: a live worker refreshes ``locked_at`` continuously
        while it runs (see ``JobQueueService._heartbeat_loop``), so a stale
        timestamp here only happens once that stopped.
        """
        cutoff = _iso_seconds_ago(older_than_seconds)
        async with self.database.session() as db:
            rows = await db.scalars(
                select(JobRecord).where(
                    JobRecord.status == JobStatus.RUNNING,
                    JobRecord.locked_at < cutoff,
                )
            )
            return [_to_job_dict(row) for row in rows]

    async def record_dispatch(self, job_id: str, dispatch: dict[str, Any]) -> dict[str, Any] | None:
        """Attach the engine run this job was just handed to — and change
        nothing else.

        The dispatcher learns the run id only after the engine has accepted
        the run, and by then a worker may already have claimed the row. The
        ``UPDATE`` here sets ``payload_json`` (and ``updated_at``) only, so it
        cannot undo a claim: status, lock and attempts stay whatever the
        worker wrote. It deliberately does *not* require ``status = 'queued'``
        — a claimed job still wants its run id on record so ``cancel`` can
        abort the engine run later. Returns the row as it now stands, or
        ``None`` when the row is gone (purged mid-dispatch); a ``merge()``
        would have re-inserted it.
        """
        now = utc_now_iso()
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            row = await db.get(JobRecord, job_id)
            if row is None:
                return None
            payload = _load_json(str(row.payload_json or "{}"))
            _strip_dispatch(payload)
            payload[DISPATCH_PAYLOAD_KEY] = dict(dispatch)
            await db.execute(
                update(JobRecord)
                .where(JobRecord.id == job_id)
                .values(payload_json=_dump_json(payload), updated_at=now)
                .execution_options(synchronize_session=False)
            )
            await db.refresh(row)
            return _to_job_dict(row)

    async def clear_dispatch_if_queued(self, job_id: str) -> dict[str, Any] | None:
        """Drop a queued job's dispatch metadata so it can be handed to the
        engine again.

        Callers (the stale-dispatch sweep, the stale-job reaper) decided from
        a snapshot that this row is queued and its dispatch is dead. The
        predicate re-checks that at write time: a row a worker has claimed
        since is that worker's, its metadata names the run that is actually
        executing it, and clearing it would invite a duplicate dispatch.
        Returns the refreshed row when it is still queued (whether or not
        there was anything to strip), ``None`` when it is not — in which case
        nothing was written and the caller must not dispatch.
        """
        now = utc_now_iso()
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            row = await self._require(db, job_id)
            if row.status != JobStatus.QUEUED:
                return None
            payload = _load_json(str(row.payload_json or "{}"))
            if not _strip_dispatch(payload):
                return _to_job_dict(row)
            result = await db.execute(
                update(JobRecord)
                .where(JobRecord.id == job_id, JobRecord.status == JobStatus.QUEUED)
                .values(payload_json=_dump_json(payload), updated_at=now)
                .execution_options(synchronize_session=False)
            )
            await db.refresh(row)
            if result.rowcount != 1 or row.status != JobStatus.QUEUED:
                return None
            return _to_job_dict(row)

    async def rerun(
        self,
        job_id: str,
        *,
        reset_attempts: bool = True,
        occupying_task_types: Collection[str] = (),
    ) -> dict[str, Any]:
        """Return a finished job to ``queued`` for a fresh start.

        Only a terminal row may be rerun: requeueing a ``queued`` one is what
        creates a second engine run for a job that already has one, and a
        ``running`` one is being executed. A different active job for the same
        session and task type also refuses it — the one-active-job-per-session
        rule ``enqueue`` keeps. Both checks run under the write lock, in the
        same transaction as the requeue.

        Any dispatch metadata is stripped in the same transaction: a rerun is
        by definition a new engine run, and doing it here (rather than a
        second whole-row write from the caller) leaves no window in which a
        claim could land between the requeue and the strip.

        A rerun queues work on the session's source video, so it is refused
        once the retention sweep has claimed that video
        (``ensure_source_video_kept``), like every other admission. The
        session row is locked for the check (``FOR UPDATE`` on PostgreSQL,
        the write lock on SQLite), so the sweep's claim write either lands
        first and is seen here, or waits for this requeue to commit and then
        finds the job active (``purge_expired_video``'s job check).
        """
        now = utc_now_iso()
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            row = await self._require(db, job_id)
            if row.status in ACTIVE_JOB_STATUSES:
                raise AppError(f"Job is already {row.status}; only a finished job can be rerun.", status_code=409)
            session_payload = await db.scalar(
                select(SessionRecord.payload).where(SessionRecord.id == row.session_id).with_for_update()
            )
            ensure_source_video_kept(session_payload or {})
            # A job that occupies its session is also refused while any other
            # occupying job is queued or running for it (app.services.job_tasks).
            blocking_types = {row.task_type}
            if row.task_type in occupying_task_types:
                blocking_types |= set(occupying_task_types)
            sibling = await db.scalar(
                select(JobRecord.task_type)
                .where(
                    JobRecord.session_id == row.session_id,
                    JobRecord.task_type.in_(sorted(blocking_types)),
                    JobRecord.id != job_id,
                    JobRecord.status.in_(sorted(ACTIVE_JOB_STATUSES)),
                )
                .limit(1)
            )
            if sibling is not None:
                raise AppError(
                    f"Another {sibling} job for this session is already in progress.", status_code=409
                )
            payload = _load_json(str(row.payload_json or "{}"))
            if _strip_dispatch(payload):
                row.payload_json = _dump_json(payload)
            row.status = JobStatus.QUEUED
            row.attempts = 0 if reset_attempts else int(row.attempts or 0)
            row.queued_at = now
            row.started_at = None
            row.ended_at = None
            row.requeued_at = now
            row.locked_by = None
            row.locked_at = None
            row.error = None
            row.updated_at = now
            return _to_job_dict(row)

    async def mark_succeeded(self, job_id: str, *, lease: str) -> dict[str, Any] | None:
        """Finish a job the run holding ``lease`` ran to the end; ``None`` when
        that run no longer owns it (see :meth:`_finish`)."""
        return await self._finish(job_id, JobStatus.SUCCEEDED, None, lease=lease)

    async def mark_failed(self, job_id: str, error: str, *, lease: str) -> dict[str, Any] | None:
        return await self._finish(job_id, JobStatus.FAILED, error or "Job failed.", lease=lease)

    async def mark_cancelled(self, job_id: str, reason: str) -> dict[str, Any]:
        """Cancel comes from the API, not from a worker, so it is never fenced."""
        job = await self._finish(job_id, JobStatus.CANCELLED, reason or "Job cancelled.")
        assert job is not None
        return job

    async def append_event(
        self,
        job_id: str,
        event_type: str,
        message: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        async with self.database.transaction() as db:
            db.add(
                JobEventRecord(
                    job_id=job_id,
                    event_type=event_type,
                    message=message,
                    payload_json=_dump_json(payload or {}),
                    created_at=utc_now_iso(),
                )
            )

    # --- internals -----------------------------------------------------------

    async def _finish(
        self, job_id: str, status: str, error: str | None, *, lease: str | None = None
    ) -> dict[str, Any] | None:
        """Move a job to a terminal status — unless it is already at one.

        First writer wins: a job the user cancelled must stay cancelled even if
        the engine run it could not fully abort (see ``_cancel_hatchet_run``)
        reports success or failure afterwards, and a job already finished must
        not have its outcome silently replaced by a stray late call. The
        predicate on the ``UPDATE`` is what makes that atomic rather than a
        check-then-write race: whichever caller's statement matches a
        non-terminal row is the one whose outcome sticks.

        With ``lease`` (an executing run reporting its own outcome) the
        predicate also demands ``status = 'running'`` and ``locked_by =
        lease``: a run whose row was requeued and claimed by another run — in
        another process or this one — no longer owns it, and finishing it would end work somebody else is
        doing. Such a call changes nothing and returns ``None``, so the caller
        can tell "my outcome was recorded" from "the row is not mine" and avoid
        announcing one it did not write.
        """
        now = utc_now_iso()
        async with self.database.transaction() as db:
            await self.database.ensure_write_locked(db)
            row = await self._require(db, job_id)
            if row.status in TERMINAL_JOB_STATUSES:
                return None if lease is not None else _to_job_dict(row)

            conditions = [JobRecord.id == job_id, JobRecord.status.notin_(sorted(TERMINAL_JOB_STATUSES))]
            if lease is not None:
                conditions += [JobRecord.status == JobStatus.RUNNING, JobRecord.locked_by == lease]
            attempt_number = int(row.attempts or 0)
            result = await db.execute(
                update(JobRecord)
                .where(*conditions)
                .values(
                    status=status,
                    ended_at=now,
                    error=error,
                    locked_by=None,
                    locked_at=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            await db.refresh(row)
            if result.rowcount != 1:
                return None if lease is not None else _to_job_dict(row)
            if attempt_number > 0:
                await self._close_open_attempt(
                    db, job_id, attempt_number, status=status, ended_at=now, error=error
                )
            return _to_job_dict(row)

    @staticmethod
    async def _require(db: AsyncSession, job_id: str) -> JobRecord:
        row = await db.get(JobRecord, job_id)
        if row is None:
            raise FileNotFoundError(f"Job not found: {job_id}")
        return row

    @staticmethod
    async def _close_open_attempt(
        db: AsyncSession,
        job_id: str,
        attempt_number: int,
        *,
        status: str,
        ended_at: str,
        error: str | None,
    ) -> None:
        """End the attempt row this job is currently on, if it is still open.

        ``ended_at IS NULL`` keeps this idempotent: an attempt already closed by
        whoever got here first is left exactly as it was recorded.
        """
        await db.execute(
            update(JobAttemptRecord)
            .where(
                JobAttemptRecord.job_id == job_id,
                JobAttemptRecord.attempt_number == attempt_number,
                JobAttemptRecord.ended_at.is_(None),
            )
            .values(status=status, ended_at=ended_at, error=error)
            .execution_options(synchronize_session=False)
        )


def _unclaimed(row: JobRecord) -> JobClaim:
    """The verdict for a claim that did not take: ``held`` when a worker is
    running the row, ``not_queued`` for every other state."""
    return JobClaim("held" if row.status == JobStatus.RUNNING else "not_queued", _to_job_dict(row))


def _iso_seconds_ago(seconds: int) -> str:
    """A UTC timestamp ``seconds`` in the past, in the one fixed-width form
    every stored job timestamp has (see the module docstring), so comparing it
    with ``locked_at`` as strings compares instants."""
    return fixed_utc_iso(datetime.now(timezone.utc) - timedelta(seconds=seconds))


def _queued_in_order():
    """Queued jobs oldest-first — the order a dispatcher should take them in."""
    return (
        select(JobRecord)
        .where(JobRecord.status == JobStatus.QUEUED)
        .order_by(JobRecord.queued_at.asc(), JobRecord.created_at.asc())
    )


def _to_job_dict(row: JobRecord) -> dict[str, Any]:
    """The camelCase job document the rest of the application passes around."""
    return {
        "id": str(row.id),
        "sessionId": str(row.session_id),
        "taskType": str(row.task_type),
        "status": str(row.status),
        "attempts": int(row.attempts or 0),
        "maxAttempts": int(row.max_attempts or 3),
        "createdAt": str(row.created_at or ""),
        "queuedAt": str(row.queued_at) if row.queued_at else None,
        "startedAt": str(row.started_at) if row.started_at else None,
        "endedAt": str(row.ended_at) if row.ended_at else None,
        "requeuedAt": str(row.requeued_at) if row.requeued_at else None,
        "lockedBy": str(row.locked_by) if row.locked_by else None,
        "lockedAt": str(row.locked_at) if row.locked_at else None,
        "updatedAt": str(row.updated_at or ""),
        "error": str(row.error) if row.error else None,
        "payload": _load_json(str(row.payload_json or "{}")),
    }


def _columns_from_job_dict(job: dict[str, Any]) -> dict[str, Any]:
    """Column values for one job, defaulting the fields a caller may omit.

    Every timestamp is rewritten in the fixed-width form (``normalize_utc_iso``)
    whatever width or offset the caller's document spelled it in, a legacy job
    file included; a value that is not a timestamp counts as absent.
    """
    updated_at = normalize_utc_iso(job.get("updatedAt")) or utc_now_iso()
    created_at = normalize_utc_iso(job.get("createdAt")) or updated_at
    payload = job.get("payload")
    return {
        "id": str(job["id"]),
        "session_id": str(job["sessionId"]),
        "task_type": str(job["taskType"]),
        "status": str(job["status"]),
        "attempts": int(job.get("attempts") or 0),
        "max_attempts": int(job.get("maxAttempts") or 3),
        "payload_json": _dump_json(payload if isinstance(payload, dict) else {}),
        "error": str(job["error"]) if job.get("error") else None,
        "created_at": created_at,
        "queued_at": normalize_utc_iso(job.get("queuedAt")),
        "started_at": normalize_utc_iso(job.get("startedAt")),
        "ended_at": normalize_utc_iso(job.get("endedAt")),
        "requeued_at": normalize_utc_iso(job.get("requeuedAt")),
        "locked_by": str(job["lockedBy"]) if job.get("lockedBy") else None,
        "locked_at": normalize_utc_iso(job.get("lockedAt")),
        "updated_at": updated_at,
    }


def _strip_dispatch(payload: dict[str, Any]) -> bool:
    """Remove every dispatch-metadata key from ``payload`` in place; True if
    there was anything to remove."""
    removed = False
    for key in (DISPATCH_PAYLOAD_KEY, LEGACY_DISPATCH_RUN_ID_KEY):
        removed |= payload.pop(key, None) is not None
    return removed


def _dump_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _load_json(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else {}
    except json.JSONDecodeError:
        return {}


__all__ = [
    "DISPATCH_PAYLOAD_KEY",
    "LEGACY_DISPATCH_RUN_ID_KEY",
    "JobClaim",
    "JobRepository",
]
