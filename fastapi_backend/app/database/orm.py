from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

from sqlalchemy import text
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.database.db_url import normalize_database_url
from app.database.migration_runner import migrate_engine, verify_database_revision


# Without an explicit timeout the engine falls back to sqlite3's 5 s default,
# and a writer that has to wait longer than that surfaces a transient
# "database is locked" instead of waiting its turn. SQLite serialises writers,
# and this process has several — the pipeline, the queue, an export job and a
# user renaming things in the browser — so waiting is the normal case, not a
# sign of trouble. (This used to also have to cover a second connection layer
# for the jobs queue, which set the same PRAGMA of its own; that layer is gone.)
_SQLITE_BUSY_TIMEOUT_SECONDS = 30


def configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        mode = cursor.fetchone()[0]
        if mode not in {"wal", "memory"}:
            raise RuntimeError(f"SQLite could not enable WAL (journal_mode={mode}).")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA foreign_keys")
        if cursor.fetchone()[0] != 1:
            raise RuntimeError("SQLite foreign-key enforcement could not be enabled.")
    finally:
        cursor.close()


def stop_sqlite_worker_once(dbapi_connection, _connection_record) -> None:
    """Make every ``stop()`` of one aiosqlite connection the same stop.

    A cancel that lands while SQLAlchemy is closing a cancelled query's
    connection stops it a second time. aiosqlite's worker thread ends at the
    first stop, so the future of the second is never answered and the close
    that awaits it never returns: a shutdown or a CI run then hangs. Still so
    in SQLAlchemy 2.0.59 with aiosqlite 0.22.1.
    """
    connection = dbapi_connection.driver_connection
    stop = connection.stop
    stopped: list[asyncio.Future | None] = []

    def stop_once() -> asyncio.Future | None:
        if not stopped:
            stopped.append(stop())
        return stopped[0]

    connection.stop = stop_once


class OrmDatabase:
    def __init__(self, database_url_or_path: Path | str, *, auto_migrate: bool = True) -> None:
        self.url = self._normalize_url(database_url_or_path)
        self.engine: AsyncEngine = create_async_engine(
            self.url,
            pool_pre_ping=True,
            connect_args=self._connect_args(self.url),
            future=True,
        )
        if self.engine.dialect.name == "sqlite":
            event.listen(self.engine.sync_engine, "connect", stop_sqlite_worker_once)
            event.listen(self.engine.sync_engine, "connect", configure_sqlite_connection)
        self._auto_migrate = auto_migrate
        self._initialize_lock = asyncio.Lock()
        self.session_factory = async_sessionmaker(
            self.engine,
            expire_on_commit=False,
            autoflush=False,
        )
        self._initialized = False
        self._unit: ContextVar[tuple[asyncio.Task, AsyncSession] | None] = ContextVar("database_unit", default=None)

    def _current_unit(self) -> AsyncSession | None:
        unit = self._unit.get()
        return unit[1] if unit is not None and unit[0] is asyncio.current_task() else None

    @asynccontextmanager
    async def unit_of_work(self) -> AsyncIterator[AsyncSession]:
        current = self._current_unit()
        if current is not None:
            yield current
            return
        await self.initialize()
        async with self.session_factory() as session, session.begin():
            await self.ensure_write_locked(session)
            token = self._unit.set((asyncio.current_task(), session))
            try:
                yield session
                await session.flush()
            finally:
                self._unit.reset(token)

    async def ensure_write_locked(self, session: AsyncSession) -> None:
        """Take SQLite's exclusive write lock now, instead of whenever the
        first write statement happens to run.

        SQLite's default ``BEGIN`` is deferred: in WAL mode, a transaction
        that reads before it writes takes only a read snapshot on that first
        statement, and if another connection commits before this one's later
        write, the write fails with ``SQLITE_BUSY_SNAPSHOT`` instead of
        waiting its turn — ``busy_timeout`` only retries lock contention, not
        a stale snapshot. Issuing ``BEGIN IMMEDIATE`` up front avoids that by
        taking the write lock before anything is read.

        Idempotent (checks ``session.info["write_locked"]``) so a
        ``transaction()`` call that needs this can call it unconditionally,
        whether it opened its own session or joined a caller's
        ``unit_of_work()`` that already took the lock. A no-op on PostgreSQL,
        whose MVCC has no equivalent snapshot-upgrade failure for this case —
        row-level locking on the later ``UPDATE`` is enough.
        """
        if self.engine.dialect.name != "sqlite":
            return
        if session.info.get("write_locked"):
            return
        await session.execute(text("BEGIN IMMEDIATE"))
        session.info["write_locked"] = True

    async def initialize(self, *, migrate: bool | None = None) -> None:
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            should_migrate = self._auto_migrate if migrate is None else migrate
            if should_migrate:
                await migrate_engine(self.engine)
            else:
                await verify_database_revision(self.engine)
            self._initialized = True

    async def shutdown(self) -> None:
        await self.engine.dispose()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        current = self._current_unit()
        if current is not None:
            yield current
            return
        await self.initialize()
        async with self.session_factory() as session:
            try:
                yield session
            finally:
                await session.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        current = self._current_unit()
        if current is not None:
            yield current
            await current.flush()
            return
        await self.initialize()
        async with self.session_factory() as session:
            try:
                async with session.begin():
                    yield session
            finally:
                await session.close()

    @asynccontextmanager
    async def read_snapshot(self) -> AsyncIterator[AsyncSession]:
        """A read-only transaction whose every query sees one consistent
        snapshot — for a job that reads the same rows more than once (an export
        that learns its columns, then writes its rows) and must not see a
        commit land between the passes.

        Unlike ``unit_of_work`` it takes no write lock and is not joined by
        other repository calls: the session is passed explicitly. SQLite (WAL)
        pins its snapshot at the first read of an explicit ``BEGIN`` and never
        blocks a writer for it; PostgreSQL gets ``REPEATABLE READ``. Always
        rolled back — nothing here writes.
        """
        await self.initialize()
        async with self.session_factory() as session:
            try:
                if self.engine.dialect.name == "sqlite":
                    await session.execute(text("BEGIN"))
                else:
                    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                yield session
            finally:
                await session.rollback()

    @classmethod
    def _normalize_url(cls, database_url_or_path: Path | str) -> str:
        # Delegates to app.database.db_url, the one normaliser every consumer
        # of the configured database URL shares (alembic/env.py,
        # scripts/deploy_check.py, scripts/backup_database.py,
        # scripts/check_database.py, scripts/reset_db.py) — kept as a
        # classmethod here rather than removed, since every one of those call
        # sites (and most of this test suite) spells it OrmDatabase._normalize_url.
        return normalize_database_url(database_url_or_path)

    @staticmethod
    def _connect_args(url: str) -> dict[str, object]:
        if url.startswith("postgresql+psycopg://"):
            return {"prepare_threshold": None}
        if url.startswith("sqlite"):
            return {"timeout": _SQLITE_BUSY_TIMEOUT_SECONDS}
        return {}
