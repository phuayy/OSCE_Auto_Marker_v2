"""Renaming a session is one transaction that updates every live copy of the name."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.core.exceptions import SessionNameConflictError, SessionNotFoundError, StaleSessionError
from app.database.models import AssessmentSessionRecord, SessionRecord, StudentRecord, utc_now
from app.database.orm import OrmDatabase
from app.repositories.session_repository import SessionRepository
from app.services.clip_service import ClipService
from app.services.session_service import SessionService
from tests.test_clip_export_job import FakeEvents, FakePipeline
from tests.test_routes import build_test_client
from tests.test_session_ownership import UPLOAD
from tests.test_user_admin import _headers, _token


async def _repo(tmp_path) -> tuple[SessionRepository, OrmDatabase]:
    database = OrmDatabase(tmp_path / "s.sqlite3")
    await database.initialize()
    return SessionRepository(database), database


async def _seed_assessment(db: OrmDatabase, session_id: str, name: str, *, student_name: str | None = None) -> None:
    now = utc_now()
    async with db.transaction() as s:
        student = StudentRecord(
            id=f"stu-{session_id}", external_id=session_id, display_name=student_name or name,
            created_at=now, updated_at=now,
        )
        s.add(student)
        await s.flush()
        s.add(AssessmentSessionRecord(
            id=session_id, student_id=student.id, status="completed", session_name=name,
            created_at=now, updated_at=now,
        ))


async def _names(db: OrmDatabase) -> dict[str, Any]:
    async with db.session() as s:
        sessions = {r.id: r.name for r in (await s.execute(select(SessionRecord))).scalars()}
        assessments = {r.id: r.session_name for r in (await s.execute(select(AssessmentSessionRecord))).scalars()}
        students = {r.external_id: r.display_name for r in (await s.execute(select(StudentRecord))).scalars()}
    return {"sessions": sessions, "assessments": assessments, "students": students}


async def _updated_at(db: OrmDatabase, session_id: str):
    async with db.session() as s:
        return (await s.get(SessionRecord, session_id)).updated_at


async def _family(repo: SessionRepository, db: OrmDatabase) -> None:
    await repo.write({"id": "p", "name": "Old"})
    for sid, name in (("c1", "Old - Alice"), ("c2", "Old - Alice 2"), ("c3", "Hand named")):
        await repo.write({"id": sid, "name": name, "parentSessionId": "p"})
    for sid in ("p", "c1", "c2", "c3"):
        name = (await repo.read(sid))["name"]
        await _seed_assessment(db, sid, name)
    # An explicit studentName survives a rename.
    async with db.transaction() as s:
        (await s.get(StudentRecord, "stu-c3")).display_name = "Explicit Student"


def test_parent_rename_cascades_to_auto_named_children_and_snapshots(tmp_path) -> None:
    async def run() -> None:
        repo, db = await _repo(tmp_path)
        try:
            await _family(repo, db)
            result = await repo.rename("p", "New")
            assert (result.old_name, result.new_name) == ("Old", "New")
            assert sorted(result.renamed_children) == [("c1", "Old - Alice", "New - Alice"), ("c2", "Old - Alice 2", "New - Alice 2")]
            state = await _names(db)
            assert state["sessions"] == {"p": "New", "c1": "New - Alice", "c2": "New - Alice 2", "c3": "Hand named"}
            assert state["assessments"] == state["sessions"]
            assert state["students"] == {"p": "New", "c1": "New - Alice", "c2": "New - Alice 2", "c3": "Explicit Student"}
        finally:
            await db.engine.dispose()

    asyncio.run(run())


def test_child_name_conflict_rolls_everything_back(tmp_path) -> None:
    async def run() -> None:
        repo, db = await _repo(tmp_path)
        try:
            await _family(repo, db)
            await repo.write({"id": "x", "name": "NEW - alice 2"})
            before = await _names(db)
            stamps = {sid: await _updated_at(db, sid) for sid in ("p", "c1", "c2")}
            with pytest.raises(SessionNameConflictError) as caught:
                await repo.rename("p", "New")
            assert caught.value.status_code == 409
            assert caught.value.name == "New - Alice 2"
            assert await _names(db) == before
            assert stamps == {sid: await _updated_at(db, sid) for sid in stamps}
        finally:
            await db.engine.dispose()

    asyncio.run(run())


def test_parent_name_conflict_and_missing_session_are_typed(tmp_path) -> None:
    async def run() -> None:
        repo, db = await _repo(tmp_path)
        try:
            await repo.write({"id": "a", "name": "Run 1"})
            await repo.write({"id": "b", "name": "Other"})
            with pytest.raises(SessionNameConflictError, match='A session named "run 1" already exists.'):
                await repo.rename("b", "run 1")
            with pytest.raises(SessionNotFoundError):
                await repo.rename("missing", "Whatever")
        finally:
            await db.engine.dispose()

    asyncio.run(run())


def test_noop_rename_writes_nothing(tmp_path) -> None:
    async def run() -> None:
        repo, db = await _repo(tmp_path)
        try:
            await _family(repo, db)
            before = await _updated_at(db, "p")
            result = await repo.rename("p", "Old")
            assert result.renamed_children == []
            assert await _updated_at(db, "p") == before
        finally:
            await db.engine.dispose()

    asyncio.run(run())


def test_pipeline_update_across_a_rename_keeps_the_new_name(tmp_path) -> None:
    async def run() -> None:
        repo, db = await _repo(tmp_path)
        service = SessionService(Settings(root_dir=tmp_path, backend_root=tmp_path), repo)
        try:
            await repo.write({"id": "p", "name": "Old", "status": "processing"})
            stale = await service.read("p")  # the pipeline's working copy
            await repo.rename("p", "New")
            stale["status"] = "completed"
            with pytest.raises(StaleSessionError):  # a whole-document write cannot clobber the rename
                await repo.write(stale)

            attempts: list[str] = []

            async def pipeline_step() -> None:
                def mutator(session: dict[str, Any]) -> None:
                    attempts.append(session["name"])
                    session["status"] = "completed"
                    if len(attempts) == 1:
                        # A rename landing between this attempt's read and write.
                        asyncio.get_running_loop().create_task(repo.rename("p", "Newer"))

                await service.update("p", mutator)

            await pipeline_step()
            await asyncio.sleep(0.2)
            row = await service.read("p")
            assert row["status"] == "completed"
            assert row["name"] == "Newer"
        finally:
            await db.engine.dispose()

    asyncio.run(run())


# --- clip label rename ---------------------------------------------------------------


class _Media:
    settings = Settings()

    @staticmethod
    def sanitize_clip_label(label: str, default: str) -> str:
        return " ".join(str(label).split())[:60] or default


async def _clip_world(tmp_path):
    repo, db = await _repo(tmp_path)
    sessions = SessionService(Settings(root_dir=tmp_path, backend_root=tmp_path), repo)
    clips = ClipService(sessions, FakeEvents(), _Media(), FakePipeline())
    await repo.write({
        "id": "p", "name": "Long", "status": "cropped", "workflow": "long",
        "outputs": {"videoClips": [
            {"id": "ca", "label": "Student A", "kind": "session", "start": 0.0, "end": 9.0},
            {"id": "cb", "label": "Student B", "kind": "session", "start": 9.0, "end": 19.0},
        ]},
    })
    for sid, clip, name in (("ka", "ca", "Long - Student A"), ("kb", "cb", "Long - Student B 2")):
        await repo.write({"id": sid, "name": name, "parentSessionId": "p", "clipSource": {"clipId": clip}})
        await _seed_assessment(db, sid, name)
    return clips, repo, db


def test_clip_label_rename_renames_its_child_and_snapshot(tmp_path) -> None:
    async def run() -> None:
        clips, repo, db = await _clip_world(tmp_path)
        try:
            await clips.rename_clip("p", "cb", "Zed")
            state = await _names(db)
            # The " 2" told two "Student B" apart; nobody else is called Zed.
            assert state["sessions"]["kb"] == "Long - Zed"
            assert state["assessments"]["kb"] == "Long - Zed"
            assert state["students"]["kb"] == "Long - Zed"
            assert state["sessions"]["ka"] == "Long - Student A"
        finally:
            await db.engine.dispose()

    asyncio.run(run())


def test_clip_label_rename_numbers_a_taken_name_rather_than_keep_the_old_label(tmp_path) -> None:
    async def run() -> None:
        clips, repo, db = await _clip_world(tmp_path)
        try:
            await repo.write({"id": "z", "name": "long - zed"})
            out = await clips.rename_clip("p", "ca", "Zed")
            assert out["clip"]["label"] == "Zed"
            state = await _names(db)
            assert state["sessions"]["ka"] == "Long - Zed 2"
            assert state["assessments"]["ka"] == "Long - Zed 2"
            assert state["students"]["ka"] == "Long - Zed 2"
            assert state["sessions"]["z"] == "long - zed"
        finally:
            await db.engine.dispose()

    asyncio.run(run())


# --- route contract ------------------------------------------------------------------


def _route_session(client, token: str) -> str:
    created = client.post("/api/uploads/initiate", headers=_headers(token), json=UPLOAD)
    assert created.status_code == 201, created.text
    return created.json()["session"]["id"]


def test_rename_route_contract(tmp_path) -> None:
    client = build_test_client(tmp_path)
    token = _token(client)
    first = _route_session(client, token)
    second = _route_session(client, token)
    h = _headers(token)

    ok = client.patch(f"/api/sessions/{first}/name", json={"name": "Alpha"}, headers=h)
    assert ok.status_code == 200, ok.text
    assert ok.json()["session"]["name"] == "Alpha"
    assert ok.json()["renamedChildren"] == []

    # The app's global handler reports every body-validation failure as 400
    # {"error": <message>}; the contract here is the message, not 422.
    for bad, message in (("   ", "Session name is required."), ("bad\x07name", "control characters")):
        r = client.patch(f"/api/sessions/{second}/name", json={"name": bad}, headers=h)
        assert r.status_code == 400, r.text
        assert message in r.json()["error"]

    conflict = client.patch(f"/api/sessions/{second}/name", json={"name": "alpha  "}, headers=h)
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == 'A session named "alpha" already exists.'

    missing = client.patch("/api/sessions/nope/name", json={"name": "Whatever"}, headers=h)
    assert missing.status_code == 404
