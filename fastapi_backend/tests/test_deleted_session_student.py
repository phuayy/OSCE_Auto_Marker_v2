"""Deleting a session removes the student's name with it.

``students`` keeps one row per scored session, named after the student. No
delete ever removed it, so the name outlived the session in the database and in
every backup. A re-run keeps the row: its id is what Analytics filters by.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from sqlalchemy import event, func, inspect, insert, select, text

from app.core.config import Settings
from app.core.exceptions import AppError, SessionDeletedError
from app.database.models import AssessmentSessionRecord, SessionRecord, StudentRecord, utc_now
from app.database.orm import OrmDatabase
from app.repositories.assessment_repository import AssessmentRepository
from app.services.container import ContainerRole, create_container
from tests.test_last_admin_race import BACKENDS
from tests.test_repository_write_races import hold_commits
from tests.test_routes import build_test_client

NAME = "Zebediah Q Student"
RESULTS = [{"resultType": "content", "scoreTotal": 1, "scoreMax": 2, "criteria": [{"label": "Washes hands"}]}]


async def _container(tmp_path, database_url: str = "", **overrides):
    container = create_container(
        Settings(
            root_dir=tmp_path, backend_root=tmp_path, auth_bcrypt_rounds=4, default_admin_password="admin",
            ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", scorer_python_bin="python",
            app_database_url=database_url, database_url="", **overrides,
        )
    )
    await container.artifacts.ensure_storage_layout()
    return container


async def _scored(container, session_id: str, **fields) -> dict:
    await container.sessions.write(
        {"id": session_id, "name": f"{NAME} {session_id}", "status": "completed", "outputs": {}, **fields}
    )
    session = await container.sessions.read(session_id)
    await container.assessments.repository.upsert_assessment(session=session, results=RESULTS)
    return session


async def _students(container) -> dict[str, str]:
    async with container.orm_database.session() as db:
        return {row.external_id: row.id for row in await db.scalars(select(StudentRecord))}


async def _tables_naming_the_student(container) -> list[str]:
    async with container.orm_database.engine.connect() as connection:
        tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
        return [
            table
            for table in tables
            if any(NAME in repr(tuple(row)) for row in await connection.execute(text(f'SELECT * FROM "{table}"')))
        ]


@pytest.mark.parametrize("door", ["single", "bulk"])
def test_no_table_names_the_student_after_the_delete(tmp_path, door) -> None:
    client = build_test_client(tmp_path, local_job_auto_start=False)
    container = client.app.state.container

    async def recording_with_two_clips() -> None:
        await _scored(container, "other")
        await container.sessions.write({"id": "rec", "name": f"{NAME} rec", "status": "cropped", "workflow": "long"})
        await _scored(container, "clip-a", parentSessionId="rec")
        await _scored(container, "clip-b", parentSessionId="rec")

    asyncio.run(recording_with_two_clips())
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    if door == "single":
        assert client.delete("/api/sessions/rec", headers=headers).status_code == 200
        assert asyncio.run(_students(container)).keys() == {"other"}
        assert client.delete("/api/sessions/other", headers=headers).status_code == 200
    else:
        body = {"action": "delete", "sessionIds": ["rec", "other"]}
        assert client.post("/api/sessions/bulk", headers=headers, json=body).json()["summary"]["ok"] == 2
    assert asyncio.run(_tables_naming_the_student(container)) == []


def test_a_rerun_keeps_the_student_and_a_later_delete_still_removes_it(tmp_path) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        session = await _scored(container, "s1")
        before = await _students(container)
        # What a re-run and a re-score do first; the run then fails.
        await container.assessments.delete_session_results("s1")
        assert await _students(container) == before
        await container.assessments.repository.upsert_assessment(session=session, results=RESULTS)
        assert await _students(container) == before
        await container.assessments.delete_session_results("s1")
        await container.session_maintenance.delete_session("s1")
        assert await _students(container) == {}

    asyncio.run(scenario())


def test_a_student_another_assessment_names_is_kept(tmp_path) -> None:
    async def scenario() -> None:
        repository = (await _container(tmp_path)).assessments.repository
        for session_id in ("s1", "s2"):
            await repository.upsert_assessment(session={"id": session_id, "studentId": "stu"}, results=RESULTS)
        await repository.delete_for_session("s1")
        await repository.delete_student_of({"id": "s1", "studentId": "stu"})
        assert [row["sessionId"] for row in await repository.list_result_rows()] == ["s2"]
        await repository.delete_for_session("s2")
        await repository.delete_student_of({"id": "s2", "studentId": "stu"})
        async with repository.database.session() as db:
            assert await db.scalar(select(StudentRecord)) is None

    asyncio.run(scenario())


def test_a_delete_that_fails_at_the_student_removes_nothing(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        await _scored(container, "s1")

        async def fails(_session) -> None:
            raise RuntimeError("database is gone")

        monkeypatch.setattr(container.assessments.repository, "delete_student_of", fails)
        with pytest.raises(AppError, match="did not complete"):
            await container.session_maintenance.delete_session("s1")
        assert (await container.sessions.read("s1"))["id"] == "s1"
        assert len(await container.assessments.list_result_rows()) == 1
        monkeypatch.undo()
        await container.session_maintenance.delete_session("s1")
        assert await _tables_naming_the_student(container) == []

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("first", ["marks", "delete"])
def test_a_run_storing_its_marks_during_the_delete_leaves_no_name(tmp_path, backend, first) -> None:
    """Another process still scoring the session (a Hatchet worker the cancel
    did not reach) stores its marks while the delete is running."""
    url = backend(tmp_path)

    async def scenario() -> None:
        api, worker = await _container(tmp_path, url), await _container(tmp_path, url)
        await api.sessions.write({"id": "s1", "name": NAME, "status": "processing", "outputs": {}})
        await worker.orm_database.initialize()
        session = await worker.sessions.read("s1")
        hold_commits(api.orm_database, worker.orm_database)

        async def store() -> None:
            if first == "delete":
                await asyncio.sleep(0.05)
            await worker.assessments.repository.upsert_assessment(session=session, results=RESULTS)

        async def delete() -> None:
            if first == "marks":
                await asyncio.sleep(0.05)
            await api.session_maintenance.delete_session("s1")

        stored, deleted = await asyncio.wait_for(asyncio.gather(store(), delete(), return_exceptions=True), timeout=30)
        assert deleted is None, deleted
        assert stored is None or isinstance(stored, SessionDeletedError), stored
        assert await _tables_naming_the_student(api) == []

    asyncio.run(scenario())


def test_marks_arriving_after_the_delete_are_refused(tmp_path) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path)
        session = await _scored(container, "s1")
        await container.session_maintenance.delete_session("s1")
        with pytest.raises(SessionDeletedError):
            await container.assessments.repository.upsert_assessment(session=session, results=RESULTS)
        assert await _tables_naming_the_student(container) == []

    asyncio.run(scenario())


def test_startup_removes_only_students_with_neither_a_session_nor_an_assessment(tmp_path) -> None:
    async def scenario() -> None:
        container = await _container(tmp_path, transcription_prefetch_models=False)
        await _scored(container, "scored")
        await _scored(container, "rerunning")
        await container.assessments.delete_session_results("rerunning")
        async with container.orm_database.transaction() as db:
            now = utc_now()
            for key in ("left-behind", "assessed-only"):
                db.add(StudentRecord(id=key, external_id=key, display_name=NAME, created_at=now, updated_at=now))
            await db.flush()
            db.add(AssessmentSessionRecord(id="gone", student_id="assessed-only", status="completed"))
        try:
            await container.startup(role=ContainerRole.API, dispatch_queued_jobs=False)
            assert (await _students(container)).keys() == {"scored", "rerunning", "assessed-only"}
        finally:
            await container.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", BACKENDS)
def test_marks_stored_for_the_same_student_during_the_delete_keep_the_student(tmp_path, backend) -> None:
    """The delete waits for those marks but cannot see them in the snapshot it
    started from: only the foreign key knows the student is named again."""
    url = backend(tmp_path) or tmp_path / "shared.sqlite3"

    async def scenario() -> None:
        api, worker = (AssessmentRepository(OrmDatabase(url)) for _ in range(2))
        await api.upsert_assessment(session={"id": "s1", "studentId": "stu"}, results=RESULTS)
        # As a re-run that then failed leaves it: a student, no assessment.
        await api.delete_for_session("s1")

        async with worker.database.unit_of_work():
            await worker.upsert_assessment(session={"id": "s2", "studentId": "stu"}, results=RESULTS)
            deleting = asyncio.create_task(api.delete_student_of({"id": "s1", "studentId": "stu"}))
            await asyncio.sleep(0.3)  # until the delete waits for these marks to commit
        await asyncio.wait_for(deleting, timeout=30)
        assert [row["sessionId"] for row in await api.list_result_rows()] == ["s2"]
        for repository in (api, worker):
            await repository.database.shutdown()

    asyncio.run(scenario())


async def _with_assessed_students(url, students: int, left_behind: int = 0) -> tuple[OrmDatabase, Callable[[], int]]:
    """A database with one session, assessment and student each, and how many
    instructions SQLite has run on it since (counted by tens)."""
    database = OrmDatabase(url)
    await database.initialize()
    await database.shutdown()
    database, steps = OrmDatabase(url), 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    if database.engine.dialect.name == "sqlite":
        event.listen(
            database.engine.sync_engine, "connect",
            lambda connection, _record: connection.run_async(lambda raw: raw.set_progress_handler(count, 10)),
        )
    kept = [str(number) for number in range(students)]
    gone = [f"gone-{number}" for number in range(left_behind)]
    now = utc_now()
    async with database.transaction() as db:
        await db.execute(insert(StudentRecord), [
            {"id": f"S{key}", "external_id": key, "display_name": NAME, "created_at": now, "updated_at": now}
            for key in kept + gone
        ])
        await db.execute(insert(SessionRecord), [
            {"id": key, "status": "completed", "payload": {}, "created_at": now, "updated_at": now} for key in kept
        ])
        await db.execute(insert(AssessmentSessionRecord), [
            {"id": key, "student_id": f"S{key}", "status": "completed", "created_at": now, "updated_at": now}
            for key in kept
        ])
    seeded = steps
    return database, lambda: steps - seeded


def test_a_delete_does_no_more_work_when_more_students_are_assessed(tmp_path) -> None:
    async def delete(students: int) -> int:
        database, spent = await _with_assessed_students(tmp_path / f"{students}.sqlite3", students)
        repository = AssessmentRepository(database)
        assert await repository.delete_for_session("7")
        await repository.delete_student_of({"id": "7"})
        work = spent()
        async with database.session() as db:
            assert await db.scalar(select(func.count()).select_from(StudentRecord)) == students - 1
        await database.shutdown()
        return work

    async def scenario() -> tuple[int, int]:
        return await delete(200), await delete(3200)

    small, large = asyncio.run(scenario())
    # Sixteen times the students.
    assert 0 < small and large < 2 * small, (small, large)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("backlog", [False, True], ids=["clean", "backlog"])
def test_the_sweep_reads_in_proportion_to_the_rows(tmp_path, backend, backlog) -> None:
    """Reading every assessment once per student kept startup busy for 50 s at
    8,000 students on SQLite. Counted in its own instructions, not seconds."""

    async def sweep(students: int) -> int:
        left_behind = students // 4 if backlog else 0
        database, spent = await _with_assessed_students(
            backend(tmp_path) or tmp_path / f"{students}.sqlite3", students, left_behind
        )
        assert await AssessmentRepository(database).delete_orphaned_students() == left_behind
        work = spent()
        async with database.session() as db:
            assert set(await db.scalars(select(StudentRecord.external_id))) == {str(n) for n in range(students)}
        await database.shutdown()
        return work

    async def scenario() -> tuple[int, int]:
        return await sweep(200), await sweep(1600)

    small, large = asyncio.run(scenario())
    if "sqlite" in backend.__name__:
        # Eight times the rows: a scan per student is some sixty times the work.
        assert 0 < small and large < 16 * small, (small, large)
