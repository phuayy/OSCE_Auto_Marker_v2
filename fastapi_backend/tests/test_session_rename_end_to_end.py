"""One rename, every reader agrees.

A recording with two scored clip children (one auto-named, one renamed by
hand) is renamed through the real route. Afterwards the dashboard index, the
child list, each session's own GET, the analytics rows and the relational
snapshots must all name it the same way — no reader may still show the old
name, and nothing the user named by hand may be overwritten.
"""

from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.api.routes import analytics
from app.database.models import AssessmentResultRecord, AssessmentSessionRecord, ExaminerRecord, StudentRecord
from tests.test_routes import build_test_client
from tests.test_session_ownership import UPLOAD
from tests.test_session_rename_cascade import _seed_assessment
from tests.test_user_admin import _headers, _token


def _write_child(container, child_id: str, parent_id: str, name: str) -> None:
    asyncio.run(container.sessions.write({
        "id": child_id, "name": name, "parentSessionId": parent_id,
        "status": "completed", "clipSource": {"clipId": child_id, "label": name.rsplit(" - ", 1)[-1]},
    }))


async def _seed_result(db, session_id: str, parent_id: str) -> None:
    async with db.transaction() as s:
        # Scoring records the recording a clip child belongs to.
        (await s.get(AssessmentSessionRecord, session_id)).parent_session_id = parent_id
        if await s.get(ExaminerRecord, "ai") is None:
            s.add(ExaminerRecord(id="ai", external_id="ai-pipeline", display_name="AI Pipeline"))
            await s.flush()
        s.add(AssessmentResultRecord(
            id=f"r-{session_id}", assessment_session_id=session_id, examiner_id="ai",
            result_type="content", score_total=9, score_max=11, pass_fail="pass",
        ))


def test_rename_reaches_every_reader_and_relational_copy(tmp_path) -> None:
    client = build_test_client(tmp_path)
    # The shared test app mounts no analytics router; this test reads it.
    client.app.include_router(analytics.router, prefix="/api")
    container = client.app.state.container
    db = container.orm_database
    h = _headers(_token(client))

    created = client.post("/api/uploads/initiate", headers=h, json=UPLOAD)
    assert created.status_code == 201, created.text
    parent = created.json()["session"]["id"]
    assert client.patch(f"/api/sessions/{parent}/name", json={"name": "Asthma run 1"}, headers=h).status_code == 200

    _write_child(container, "child-auto", parent, "Asthma run 1 - Alice")
    _write_child(container, "child-hand", parent, "Bob (resit)")
    asyncio.run(_seed_assessment(db, "child-auto", "Asthma run 1 - Alice"))
    asyncio.run(_seed_assessment(db, "child-hand", "Bob (resit)"))
    for child in ("child-auto", "child-hand"):
        asyncio.run(_seed_result(db, child, parent))

    response = client.patch(f"/api/sessions/{parent}/name", json={"name": "  Asthma   run 2 "}, headers=h)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session"]["name"] == "Asthma run 2"
    assert body["renamedChildren"] == [{"id": "child-auto", "name": "Asthma run 2 - Alice"}]

    # Dashboard index and the open recording's child list.
    roots = client.get("/api/sessions?rootsOnly=true", headers=h).json()["sessions"]
    assert {s["id"]: s["name"] for s in roots}[parent] == "Asthma run 2"
    children = client.get(f"/api/sessions?parentSessionId={parent}", headers=h).json()["sessions"]
    assert {s["id"]: s["name"] for s in children} == {
        "child-auto": "Asthma run 2 - Alice",
        "child-hand": "Bob (resit)",
    }

    # Each session's own read (the workspace header).
    assert client.get(f"/api/sessions/{parent}", headers=h).json()["session"]["name"] == "Asthma run 2"
    assert client.get("/api/sessions/child-auto", headers=h).json()["session"]["name"] == "Asthma run 2 - Alice"

    # Analytics: scored session, its recording and its student all current.
    rows = client.get("/api/analytics/assessments", headers=h).json()["results"]
    assert len(rows) == 2
    by_id = {row["sessionId"]: row for row in rows}
    assert by_id["child-auto"]["sessionName"] == "Asthma run 2 - Alice"
    assert by_id["child-auto"]["studentName"] == "Asthma run 2 - Alice"
    assert by_id["child-hand"]["sessionName"] == "Bob (resit)"
    assert {row["rootSessionName"] for row in rows} == {"Asthma run 2"}

    # The stored snapshots match what the readers show.
    async def snapshots():
        async with db.session() as s:
            assessments = {r.id: r.session_name for r in (await s.execute(select(AssessmentSessionRecord))).scalars()}
            students = {r.external_id: r.display_name for r in (await s.execute(select(StudentRecord))).scalars()}
        return assessments, students

    assessments, students = asyncio.run(snapshots())
    assert assessments == {"child-auto": "Asthma run 2 - Alice", "child-hand": "Bob (resit)"}
    assert students == {"child-auto": "Asthma run 2 - Alice", "child-hand": "Bob (resit)"}


def test_refused_rename_changes_nothing_anywhere(tmp_path) -> None:
    client = build_test_client(tmp_path)
    container = client.app.state.container
    h = _headers(_token(client))
    ids = [client.post("/api/uploads/initiate", headers=h, json=UPLOAD).json()["session"]["id"] for _ in range(2)]
    client.patch(f"/api/sessions/{ids[0]}/name", json={"name": "Taken"}, headers=h)
    client.patch(f"/api/sessions/{ids[1]}/name", json={"name": "Mine"}, headers=h)
    _write_child(container, "kid", ids[1], "Mine - Alice")
    # A third session already holds the name the child would cascade to.
    _write_child(container, "squatter", ids[0], "TAKEN2 - Alice")

    refused = client.patch(f"/api/sessions/{ids[1]}/name", json={"name": "taken2"}, headers=h)
    assert refused.status_code == 409
    assert refused.json()["detail"] == 'A session named "taken2 - Alice" already exists.'
    assert client.get(f"/api/sessions/{ids[1]}", headers=h).json()["session"]["name"] == "Mine"
    assert client.get("/api/sessions/kid", headers=h).json()["session"]["name"] == "Mine - Alice"
