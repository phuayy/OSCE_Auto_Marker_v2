"""``assessment_sessions.student_id`` is indexed (revision 0020).

Deleting a student makes the database look for assessments that still name them.
Without an index that reads the whole table, once per deleted student.
"""
from __future__ import annotations

import asyncio

import pytest
from alembic import command
from sqlalchemy import create_engine, insert, inspect, text

from app.database.migration_runner import _build_config, run_database_migrations, to_sync_url
from app.database.models import AssessmentSessionRecord, StudentRecord, utc_now
from app.database.orm import OrmDatabase
from tests.test_last_admin_race import BACKENDS

STUDENTS = 50


@pytest.fixture
def url(tmp_path, request) -> str:
    return to_sync_url(OrmDatabase._normalize_url(request.param(tmp_path) or tmp_path / "app.sqlite3"))


@pytest.fixture
def connect(url):
    engine = create_engine(url)
    yield engine.begin
    engine.dispose()


on_each_backend = pytest.mark.parametrize("url", BACKENDS, indirect=True)


def _add_assessed_students(connection) -> None:
    now = utc_now()
    keys = [str(number) for number in range(STUDENTS)]
    connection.execute(insert(StudentRecord), [
        {"id": key, "external_id": key, "display_name": key, "created_at": now, "updated_at": now} for key in keys
    ])
    connection.execute(insert(AssessmentSessionRecord), [
        {"id": key, "student_id": key, "status": "completed", "created_at": now, "updated_at": now} for key in keys
    ])


def _foreign_key_lookup_plan(connection) -> str:
    """How the database finds the assessments naming one student."""
    lookup = "SELECT 1 FROM assessment_sessions WHERE student_id = '7'"
    if connection.dialect.name == "sqlite":
        return "\n".join(row.detail for row in connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {lookup}"))
    # A table this small is cheaper to scan: ask what it can do, not what it prefers.
    connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
    return "\n".join(connection.exec_driver_sql(f"EXPLAIN {lookup}").scalars())


def _indexed(connection) -> bool:
    return any(index["column_names"] == ["student_id"] for index in inspect(connection).get_indexes("assessment_sessions"))


@on_each_backend
def test_the_foreign_key_lookup_uses_an_index(url, connect) -> None:
    asyncio.run(run_database_migrations(url))
    with connect() as connection:
        plan = _foreign_key_lookup_plan(connection)
    assert "idx_assessment_sessions_student" in plan, plan


@on_each_backend
def test_the_index_comes_and_goes_with_rows_present(url, connect) -> None:
    config = _build_config(url)
    command.upgrade(config, "0019")
    with connect() as connection:
        _add_assessed_students(connection)
        assert not _indexed(connection)
    for step, indexed in ((command.upgrade, True), (command.downgrade, False), (command.upgrade, True)):
        step(config, "0020" if indexed else "0019")
        with connect() as connection:
            assert _indexed(connection) is indexed
            assert connection.scalar(text("SELECT count(*) FROM assessment_sessions")) == STUDENTS
    command.upgrade(config, "head")
    command.check(config)
