"""GET paths are pure; legacy unnamed sessions are named once, at startup."""

from __future__ import annotations

import asyncio

from sqlalchemy import event, text

from tests.test_routes import build_test_client
from tests.test_user_admin import _headers, _token

WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE")


def _unname(container, session_id: str) -> None:
    async def go() -> None:
        async with container.orm_database.transaction() as db:
            await db.execute(text("UPDATE sessions SET name = NULL, name_key = NULL WHERE id = :i"), {"i": session_id})

    asyncio.run(go())


def _seed(client):
    container = client.app.state.container
    asyncio.run(container.sessions.write({
        "id": "legacy", "name": "temp", "createdAt": "2026-03-01T10:30:00Z", "status": "uploaded",
        "files": {"video": {"originalName": "OSCE Station 3.mp4"}}, "outputs": {},
    }))
    asyncio.run(container.sessions.write({
        "id": "bare", "name": "temp2", "createdAt": "2026-03-02T08:15:00Z", "status": "uploaded", "outputs": {},
    }))
    _unname(container, "legacy")
    _unname(container, "bare")
    return container


def _capture_writes(container):
    statements: list[str] = []

    def listener(_conn, _cursor, statement, *_rest):
        if statement.lstrip().upper().startswith(WRITE_PREFIXES):
            statements.append(statement)

    event.listen(container.orm_database.engine.sync_engine, "before_cursor_execute", listener)
    return statements, lambda: event.remove(container.orm_database.engine.sync_engine, "before_cursor_execute", listener)


def test_get_session_and_list_perform_zero_writes_and_show_a_name(tmp_path) -> None:
    client = build_test_client(tmp_path)
    container = _seed(client)
    token = _token(client)
    statements, detach = _capture_writes(container)
    try:
        one = client.get("/api/sessions/legacy", headers=_headers(token))
        listing = client.get("/api/sessions", headers=_headers(token))
        again = client.get("/api/sessions?rootsOnly=true", headers=_headers(token))
    finally:
        detach()
    assert one.status_code == 200 and listing.status_code == 200 and again.status_code == 200
    assert statements == []
    assert one.json()["session"]["name"] == "OSCE Station 3"
    names = {row["id"]: row["name"] for row in listing.json()["sessions"]}
    assert names == {"legacy": "OSCE Station 3", "bare": "Session 2026-03-02 08:15"}
    assert {row["name"] for row in again.json()["sessions"]} == set(names.values())


def test_startup_backfill_names_an_unnamed_row_exactly_once(tmp_path) -> None:
    client = build_test_client(tmp_path)
    container = _seed(client)
    sessions = container.sessions

    first = asyncio.run(sessions.backfill_missing_names())
    stored = {sid: asyncio.run(sessions.read(sid))["name"] for sid in ("legacy", "bare")}
    assert first == 2
    assert stored == {"legacy": "OSCE Station 3", "bare": "Session 2026-03-02 08:15"}

    statements, detach = _capture_writes(container)
    try:
        assert asyncio.run(sessions.backfill_missing_names()) == 0
    finally:
        detach()
    assert statements == []
