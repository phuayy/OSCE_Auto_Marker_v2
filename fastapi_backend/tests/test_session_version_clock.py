"""The session's concurrency token must move on every write, whatever the clock.

The token is the row's ``updated_at``. CPython 3.12 on Windows (the pinned
interpreter of the portable and self-hosted builds) reads a clock that ticks
every 15.6 ms, so two writes inside one tick used to stamp the same instant:
a writer holding the token from *before* the first write still matched, and
its stale document silently replaced the other writer's change. These tests
freeze the clock outright, the worst case of a coarse one, and require every
write path (whole-document write, ``SessionService.update``, rename, the
startup name backfill) to leave a token no earlier reader holds.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

import app.repositories.session_repository as session_repository
from app.core.config import Settings
from app.core.exceptions import StaleSessionError
from app.database.orm import OrmDatabase
from app.repositories.session_repository import LOADED_VERSION_KEY, SessionRepository
from app.services.session_service import SessionService

FROZEN = datetime(2026, 12, 22, 9, 30, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def frozen_clock(monkeypatch):
    monkeypatch.setattr(session_repository, "utc_now", lambda: FROZEN)


def _repo(tmp_path) -> SessionRepository:
    return SessionRepository(OrmDatabase(tmp_path / "s.sqlite3"))


def _seed() -> dict:
    return {
        "id": "s1", "name": "Case", "status": "processing",
        "createdAt": "2026-01-01T00:00:00Z", "pipeline": {"steps": {}},
    }


def test_a_stale_write_in_the_same_clock_tick_is_refused(tmp_path, frozen_clock) -> None:
    repo = _repo(tmp_path)

    async def scenario() -> None:
        await repo.write(_seed())
        editor = await repo.read("s1")
        worker = await repo.read("s1")
        worker["status"] = "completed"
        await repo.write(worker)
        editor["name"] = "Renamed"
        with pytest.raises(StaleSessionError):
            await repo.write(editor)
        assert (await repo.read("s1"))["status"] == "completed"

    asyncio.run(scenario())


def test_every_write_leaves_a_strictly_later_token(tmp_path, frozen_clock) -> None:
    repo = _repo(tmp_path)

    async def scenario() -> None:
        await repo.write(_seed())
        tokens = []
        for _ in range(5):
            loaded = await repo.read("s1")
            tokens.append(loaded[LOADED_VERSION_KEY])
            await repo.write(loaded)
        tokens.append((await repo.read("s1"))[LOADED_VERSION_KEY])
        assert tokens == sorted(set(tokens)), tokens

    asyncio.run(scenario())


def test_two_concurrent_updates_both_land_on_a_frozen_clock(tmp_path, frozen_clock) -> None:
    service = SessionService(Settings(root_dir=tmp_path, backend_root=tmp_path), _repo(tmp_path))

    async def scenario() -> None:
        await service.repository.write(_seed())

        def mark(step):
            return lambda s: s["pipeline"]["steps"].__setitem__(step, {"status": "completed"})

        await asyncio.gather(
            service.update("s1", mark("content_scoring")),
            service.update("s1", mark("communication_scoring")),
        )
        steps = (await service.repository.read("s1"))["pipeline"]["steps"]
        assert set(steps) == {"content_scoring", "communication_scoring"}

    asyncio.run(scenario())


def test_a_rename_in_the_same_tick_makes_an_earlier_reader_stale(tmp_path, frozen_clock) -> None:
    repo = _repo(tmp_path)

    async def scenario() -> None:
        await repo.write(_seed())
        stale = await repo.read("s1")
        await repo.rename("s1", "Renamed")
        stale["status"] = "completed"
        with pytest.raises(StaleSessionError):
            await repo.write(stale)
        assert (await repo.read("s1"))["name"] == "Renamed"

    asyncio.run(scenario())


def test_a_name_backfill_in_the_same_tick_makes_an_earlier_reader_stale(tmp_path, frozen_clock) -> None:
    repo = _repo(tmp_path)

    async def scenario() -> None:
        await repo.write(_seed())
        stale = await repo.read("s1")
        assert await repo.update_name("s1", "Case", "Backfilled")
        stale["status"] = "completed"
        with pytest.raises(StaleSessionError):
            await repo.write(stale)

    asyncio.run(scenario())
