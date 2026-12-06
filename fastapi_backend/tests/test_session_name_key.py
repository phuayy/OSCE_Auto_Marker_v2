"""Session-name uniqueness is the database's job: ``sessions.name_key`` is unique."""

from __future__ import annotations

import asyncio

import pytest

from app.core.exceptions import SessionNameConflictError, SessionNotFoundError
from alembic import command
from sqlalchemy import create_engine, event, inspect, text

from app.database.change_tracking import verify_change_tracking
from app.database.migration_runner import _build_config, to_sync_url
from app.database.orm import OrmDatabase
from app.repositories.session_repository import RenameResult, SessionRepository


def _sync_url(path) -> str:
    return to_sync_url(OrmDatabase._normalize_url(path))


def _insert(connection, sid: str, name: str | None, created: str) -> None:
    connection.execute(
        text(
            "INSERT INTO sessions (id, name, status, payload, created_at, updated_at) "
            "VALUES (:id, :name, 'uploaded', '{}', :c, :c)"
        ),
        {"id": sid, "name": name, "c": created},
    )


def test_migration_dedupes_case_duplicates_and_adds_unique_index(tmp_path) -> None:
    path = tmp_path / "old.sqlite3"
    command.upgrade(_build_config(_sync_url(path)), "0017")
    engine = create_engine(_sync_url(path))
    with engine.begin() as c:
        _insert(c, "a", "Run 1", "2026-01-01 00:00:00")
        _insert(c, "b", "run 1", "2026-01-02 00:00:00")
        _insert(c, "c", "RUN  1", "2026-01-03 00:00:00")
        _insert(c, "d", "Other", "2026-01-04 00:00:00")
        _insert(c, "e", None, "2026-01-05 00:00:00")
        _insert(c, "f", "run 1 2", "2026-01-06 00:00:00")  # natural name later rows must not steal
    engine.dispose()

    command.upgrade(_build_config(_sync_url(path)), "head")

    engine = create_engine(_sync_url(path))
    try:
        with engine.connect() as c:
            rows = {r[0]: (r[1], r[2]) for r in c.execute(text("SELECT id, name, name_key FROM sessions"))}
            indexes = {i["name"]: i for i in inspect(c).get_indexes("sessions")}
    finally:
        engine.dispose()
    assert rows["a"] == ("Run 1", "run 1")
    assert rows["b"][0] == "run 1 3" and rows["b"][1] == "run 1 3"
    assert rows["c"][0] == "RUN 1 4" and rows["c"][1] == "run 1 4"
    assert rows["d"] == ("Other", "other")
    assert rows["e"] == (None, None)
    assert rows["f"] == ("run 1 2", "run 1 2")
    assert indexes["uq_sessions_name_key"]["unique"]

    async def triggers() -> None:
        database = OrmDatabase(path)
        try:
            await verify_change_tracking(database.engine)
        finally:
            await database.shutdown()

    asyncio.run(triggers())


def test_migration_downgrade_drops_column_and_index(tmp_path) -> None:
    path = tmp_path / "d.sqlite3"
    cfg = _build_config(_sync_url(path))
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0017")
    engine = create_engine(_sync_url(path))
    try:
        with engine.connect() as c:
            insp = inspect(c)
            assert "name_key" not in {col["name"] for col in insp.get_columns("sessions")}
            assert "uq_sessions_name_key" not in {i["name"] for i in insp.get_indexes("sessions")}
    finally:
        engine.dispose()


async def _repo(path) -> tuple[SessionRepository, OrmDatabase]:
    database = OrmDatabase(path / "s.sqlite3")
    await database.initialize()
    return SessionRepository(database), database


def test_rename_to_taken_key_is_refused_and_row_unchanged(tmp_path) -> None:
    async def run() -> None:
        repo, db = await _repo(tmp_path)
        try:
            await repo.write({"id": "a", "name": "Run 1"})
            await repo.write({"id": "b", "name": "Other"})
            with pytest.raises(SessionNameConflictError):
                await repo.rename("b", "  RUN   1 ")
            assert (await repo.read("b"))["name"] == "Other"
            assert await repo.update_name("b", "Other", "run 1") is False
            assert (await repo.read("b"))["name"] == "Other"
            await repo.rename("b", "Fresh")
            assert await repo.update_name("b", "Fresh", "Fresher") is True
            with pytest.raises(SessionNotFoundError):
                await repo.rename("missing", "Whatever")
        finally:
            await db.engine.dispose()

    asyncio.run(run())


def test_concurrent_renames_to_one_key_exactly_one_wins(tmp_path) -> None:
    async def run() -> None:
        repo_a, db_a = await _repo(tmp_path)
        db_b = OrmDatabase(tmp_path / "s.sqlite3")
        repo_b = SessionRepository(db_b)
        try:
            for sid in ("a", "b"):
                await repo_a.write({"id": sid, "name": f"Start {sid}"})
            results = await asyncio.gather(
                repo_a.rename("a", "Target"), repo_b.rename("b", "TARGET"), return_exceptions=True,
            )
            assert sum(isinstance(r, RenameResult) for r in results) == 1
            assert sum(isinstance(r, SessionNameConflictError) for r in results) == 1
        finally:
            await db_a.engine.dispose()
            await db_b.engine.dispose()

    asyncio.run(run())


def test_rename_and_allocation_never_select_every_name(tmp_path) -> None:
    async def run() -> None:
        repo, db = await _repo(tmp_path)
        try:
            await repo.write({"id": "a", "name": "Run 1"})
            await repo.write({"id": "b", "name": "Other"})
            statements: list[str] = []

            def capture(conn, cursor, statement, *_):
                statements.append(" ".join(statement.split()).lower())

            event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
            await repo.rename("b", "Renamed")
            await repo.update_name("b", "Renamed", "Renamed again")
            await repo.write({"id": "c", "name": "Run 1"}, allocate_name=lambda used: "Run 1" if "run 1" not in used else "Run 1 2")
            event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
            for sql in statements:
                if sql.startswith("select") and "sessions.name" in sql.split(" from ")[0] and " where " not in sql:
                    pytest.fail(f"unfiltered name scan: {sql}")
            assert (await repo.read("c"))["name"] == "Run 1 2"
        finally:
            await db.engine.dispose()

    asyncio.run(run())
