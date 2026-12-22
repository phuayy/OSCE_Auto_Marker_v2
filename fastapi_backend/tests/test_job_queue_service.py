from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.database.orm import OrmDatabase
from app.repositories.job_repository import JobRepository
from app.services.event_service import EventService
from app.services.job_queue_service import JobQueueService, compute_retry_backoff_seconds


def _make_service(tmp_path) -> JobQueueService:
    settings = Settings(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", scorer_python_bin="python")
    repository = JobRepository(OrmDatabase(tmp_path / "osce_marker.sqlite3"))
    events = EventService(settings)
    # sessions/storage are unused by the enqueue path under test.
    return JobQueueService(settings, repository, events, sessions=None, storage=None)


# --- L3: retry backoff ------------------------------------------------------

def test_first_attempt_has_no_backoff() -> None:
    assert compute_retry_backoff_seconds(1) == 0.0
    assert compute_retry_backoff_seconds(0) == 0.0


def test_retry_backoff_is_jittered_within_equal_jitter_bounds() -> None:
    # attempt 2 -> ceiling = base*2^0 = 1.0 -> [0.5, 1.0]
    for _ in range(100):
        value = compute_retry_backoff_seconds(2)
        assert 0.5 <= value <= 1.0
    # attempt 4 -> ceiling = base*2^2 = 4.0 -> [2.0, 4.0]
    for _ in range(100):
        value = compute_retry_backoff_seconds(4)
        assert 2.0 <= value <= 4.0


def test_retry_backoff_is_capped() -> None:
    # Large attempt is clamped to cap (30s) -> [15, 30].
    for _ in range(100):
        value = compute_retry_backoff_seconds(50)
        assert 15.0 <= value <= 30.0


# --- L2: enqueue dedup race -------------------------------------------------

def test_backoff_stays_at_the_cap_however_many_attempts_there_were() -> None:
    """The local runner keeps asking through a database outage, so an attempt
    number has no upper limit; 1030 used to overflow a float."""
    for attempt in (1026, 1030, 10**6):
        assert 15.0 <= compute_retry_backoff_seconds(attempt) <= 30.0


def test_concurrent_enqueue_creates_single_active_job(tmp_path) -> None:
    service = _make_service(tmp_path)

    async def scenario() -> None:
        await service.repository.initialize()
        # Fire many concurrent enqueues for the same session+task.
        await asyncio.gather(
            *(
                service.enqueue("session-1", "process_session", {"workflow": "standard"}, auto_start=False)
                for _ in range(8)
            )
        )
        jobs = await service.repository.list_for_session("session-1")
        active = [j for j in jobs if str(j.get("status")) in {"queued", "running", "waiting_for_upload"}]
        assert len(active) == 1

    asyncio.run(scenario())


def test_concurrent_create_waiting_job_is_deduplicated(tmp_path) -> None:
    service = _make_service(tmp_path)

    async def scenario() -> None:
        await service.repository.initialize()
        await asyncio.gather(
            *(service.create_waiting_job("session-2", "auto_crop", {"workflow": "long"}) for _ in range(8))
        )
        jobs = await service.repository.list_for_session("session-2")
        assert len(jobs) == 1

    asyncio.run(scenario())


# --- unscoped job listing is paginated, not unbounded -----------------------


def test_list_jobs_page_pages_through_every_job_with_no_duplicates_or_gaps(tmp_path) -> None:
    service = _make_service(tmp_path)

    async def scenario() -> None:
        await service.repository.initialize()
        for index in range(5):
            await service.enqueue(
                f"session-{index}", "process_session", {"workflow": "standard"}, auto_start=False
            )

        seen: list[str] = []
        cursor = None
        for _ in range(10):  # generous bound; five jobs need at most three pages of two
            page = await service.list_jobs_page(limit=2, cursor=cursor)
            seen.extend(job["id"] for job in page["jobs"])
            cursor = page["nextCursor"]
            if cursor is None:
                break

        assert len(seen) == 5
        assert len(set(seen)) == 5  # no row repeated across pages

    asyncio.run(scenario())


def test_list_jobs_page_rejects_a_limit_outside_the_bounds(tmp_path) -> None:
    service = _make_service(tmp_path)

    async def scenario() -> None:
        await service.repository.initialize()
        try:
            await service.list_jobs_page(limit=0)
            assert False, "expected ValueError"
        except ValueError as error:
            assert "between 1 and 200" in str(error)

    asyncio.run(scenario())


def test_list_jobs_page_rejects_a_malformed_cursor(tmp_path) -> None:
    service = _make_service(tmp_path)

    async def scenario() -> None:
        await service.repository.initialize()
        try:
            await service.list_jobs_page(cursor="not-a-real-cursor")
            assert False, "expected ValueError"
        except ValueError as error:
            assert "Invalid job cursor" in str(error)

    asyncio.run(scenario())
