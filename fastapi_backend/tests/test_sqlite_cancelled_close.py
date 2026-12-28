"""A query cancelled again while its connection closes must not leave the close waiting for ever.

aiosqlite's worker thread ends at the first ``stop()``; a second one was queued
for nobody, and whatever awaited it (a shutdown, a test) never returned.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import text

from app.database.orm import OrmDatabase

SLOW = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 3000000) SELECT max(x) FROM c"


@pytest.mark.parametrize("cancels", [1, 2, 3])
def test_every_close_ends_however_often_the_query_is_cancelled(tmp_path: Path, cancels: int) -> None:
    async def run() -> set[asyncio.Task]:
        database = OrmDatabase(tmp_path / "cancel.sqlite3")

        async def query() -> None:
            async with database.engine.connect() as connection:
                await connection.execute(text(SLOW))

        task = asyncio.create_task(query())
        await asyncio.sleep(0.15)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0.02)
        await asyncio.gather(task, return_exceptions=True)
        closing = asyncio.all_tasks() - {asyncio.current_task()}
        stuck = (await asyncio.wait(closing, timeout=10))[1] if closing else set()
        async with database.engine.connect() as connection:  # the database is still usable
            assert (await connection.execute(text("SELECT 1"))).scalar() == 1
        await database.engine.dispose()
        return stuck

    assert not asyncio.run(run())
