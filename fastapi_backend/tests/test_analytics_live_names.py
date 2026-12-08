"""Analytics shows the live session name, never a stale scoring-time snapshot."""

from __future__ import annotations

import asyncio

from sqlalchemy import text

from app.core.config import Settings
from app.database.orm import OrmDatabase
from app.repositories.assessment_repository import AssessmentRepository
from app.repositories.session_repository import SessionRepository
from app.services.assessment_service import AssessmentService
from app.services.session_service import SessionService
from tests.test_orm_persistence import _scored_session


async def _setup(tmp_path):
    database = OrmDatabase(tmp_path / "app.sqlite3")
    sessions = SessionRepository(database)
    service = AssessmentService(AssessmentRepository(database))
    await database.initialize()
    return database, sessions, service


async def _score(sessions, service, payload) -> None:
    await sessions.write(payload)
    await service.record_session_results(payload)


async def _raw_rename(database, session_id: str, name: str) -> None:
    async with database.transaction() as db:
        await db.execute(text("UPDATE sessions SET name = :n WHERE id = :i"), {"n": name, "i": session_id})


def test_live_name_wins_over_snapshot_when_cascade_is_bypassed(tmp_path) -> None:
    async def run() -> None:
        database, sessions, service = await _setup(tmp_path)
        await _score(sessions, service, _scored_session("s1", "Asthma 1", workflow="standard"))
        await _raw_rename(database, "s1", "Asthma renamed")
        (row,) = await service.list_result_rows()
        assert row["sessionName"] == "Asthma renamed"
        assert row["rootSessionName"] == "Asthma renamed"
        assert row["studentName"] == "Asthma renamed"
        await database.shutdown()

    asyncio.run(run())


def test_explicit_student_name_is_not_replaced(tmp_path) -> None:
    async def run() -> None:
        database, sessions, service = await _setup(tmp_path)
        await _score(sessions, service, _scored_session("s1", "Asthma 1", workflow="standard"))
        async with database.transaction() as db:
            await db.execute(text("UPDATE students SET display_name = 'Alice'"))
        await _raw_rename(database, "s1", "Asthma renamed")
        (row,) = await service.list_result_rows()
        assert row["sessionName"] == "Asthma renamed"
        assert row["studentName"] == "Alice"
        await database.shutdown()

    asyncio.run(run())


def test_deleted_session_falls_back_to_snapshot(tmp_path) -> None:
    async def run() -> None:
        database, sessions, service = await _setup(tmp_path)
        await _score(sessions, service, _scored_session("s1", "Asthma 1", workflow="standard"))
        async with database.transaction() as db:
            await db.execute(text("DELETE FROM sessions WHERE id = 's1'"))
        (row,) = await service.list_result_rows()
        assert row["sessionName"] == "Asthma 1"
        assert row["rootSessionName"] == "Asthma 1"
        assert row["studentName"] == "Asthma 1"
        await database.shutdown()

    asyncio.run(run())


def test_clip_child_shows_child_and_parent_live_names(tmp_path) -> None:
    async def run() -> None:
        database, sessions, service = await _setup(tmp_path)
        await sessions.write({"id": "rec", "name": "Run 1", "status": "cropped", "workflow": "long", "outputs": {}})
        child = _scored_session(
            "kid", "Run 1 - Clip 1", parentSessionId="rec",
            clipSource={"clipId": "c1", "label": "Clip 1", "workflow": "long"},
        )
        await _score(sessions, service, child)
        await _raw_rename(database, "kid", "Student Zed")
        await _raw_rename(database, "rec", "Run 9")
        (row,) = await service.list_result_rows()
        assert row["sessionName"] == "Student Zed"
        assert row["studentName"] == "Student Zed"
        assert row["rootSessionName"] == "Run 9"
        await database.shutdown()

    asyncio.run(run())


def test_real_rename_updates_all_three_fields_without_a_rerun(tmp_path) -> None:
    async def run() -> None:
        database, sessions, service = await _setup(tmp_path)
        settings = Settings(
            root_dir=tmp_path, backend_root=tmp_path, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", scorer_python_bin="python",
        )
        await _score(sessions, service, _scored_session("s1", "Asthma 1", workflow="standard"))
        await SessionService(settings, sessions).rename_session("s1", "Brand new")
        (row,) = await service.list_result_rows()
        assert (row["sessionName"], row["rootSessionName"], row["studentName"]) == ("Brand new",) * 3
        await database.shutdown()

    asyncio.run(run())
