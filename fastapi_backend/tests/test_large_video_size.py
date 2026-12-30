"""A video over 2 GB can be recorded (revision 0021).

``source_videos.size_bytes`` was a 32-bit integer on PostgreSQL. Recordings that
each fit were joined into a 3.7 GB file whose record the database then refused,
so the join failed after all its work was done. SQLite integers are 64-bit,
which is why only PostgreSQL showed it.
"""
from __future__ import annotations

import asyncio

import pytest
from alembic import command
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DataError

from app.database.migration_runner import _build_config, run_database_migrations, to_sync_url
from app.database.models import SessionRecord, VideoRecord, utc_now
from app.database.orm import OrmDatabase
from app.repositories.video_repository import VideoRepository
from tests.test_last_admin_race import BACKENDS

JOINED_BYTES = 3_681_916_878
SMALL_BYTES = 1_462_856_375


@pytest.fixture
def url(tmp_path, request) -> str:
    return to_sync_url(OrmDatabase._normalize_url(request.param(tmp_path) or tmp_path / "app.sqlite3"))


@pytest.fixture
def connect(url):
    engine = create_engine(url)
    yield engine.begin
    engine.dispose()


on_each_backend = pytest.mark.parametrize("url", BACKENDS, indirect=True)


def _add_video(connection, key: str, size_bytes: int) -> None:
    now = utc_now()
    connection.execute(SessionRecord.__table__.insert().values(
        id=key, name=key, name_key=key, status="uploaded", payload={"id": key}, created_at=now, updated_at=now,
    ))
    connection.execute(VideoRecord.__table__.insert().values(
        id=key, session_id=key, original_name="a.mp4", safe_name="a.mp4", size_bytes=size_bytes,
        storage_provider="local", storage_ref_json={}, created_at=now,
    ))


def _sizes(connection) -> dict[str, int]:
    return {row.id: row.size_bytes for row in connection.execute(select(VideoRecord.id, VideoRecord.size_bytes))}


@on_each_backend
def test_a_video_over_two_gigabytes_is_recorded(url, connect) -> None:
    asyncio.run(run_database_migrations(url))
    with connect() as connection:
        _add_video(connection, "s1", SMALL_BYTES)

    async def save() -> dict:
        database = OrmDatabase(url)
        try:
            ref = {"provider": "local", "key": "joined.mp4", "sizeBytes": JOINED_BYTES}
            return await VideoRepository(database).save("s1", ref, original_name="joined.mp4", safe_name="joined.mp4")
        finally:
            await database.engine.dispose()

    assert asyncio.run(save())["sizeBytes"] == JOINED_BYTES
    with connect() as connection:
        assert JOINED_BYTES in _sizes(connection).values()


@on_each_backend
def test_the_wider_column_keeps_the_rows_already_there(url, connect) -> None:
    config = _build_config(url)
    command.upgrade(config, "0020")
    with connect() as connection:
        _add_video(connection, "old", SMALL_BYTES)
    for step, revision in ((command.upgrade, "0021"), (command.downgrade, "0020"), (command.upgrade, "head")):
        step(config, revision)
        with connect() as connection:
            assert _sizes(connection) == {"old": SMALL_BYTES}
    command.check(config)


@pytest.mark.parametrize("url", BACKENDS[1:], indirect=True)
def test_a_downgrade_never_truncates_a_large_size(url, connect) -> None:
    config = _build_config(url)
    command.upgrade(config, "0021")
    with connect() as connection:
        _add_video(connection, "large", JOINED_BYTES)
    with pytest.raises(DataError):
        command.downgrade(config, "0020")
    with connect() as connection:
        assert _sizes(connection) == {"large": JOINED_BYTES}
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0021"
