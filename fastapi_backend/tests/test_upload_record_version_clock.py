"""The upload record's concurrency token (``updated_at``) must move on every
write: on a clock coarser than the gap between two writes, a stale upload
write used to land over a newer one (the session token's rule, B1)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import app.repositories.upload_repository as upload_repository
from app.database.orm import OrmDatabase
from app.repositories.session_repository import SessionRepository
from app.repositories.upload_repository import UploadRepository

FROZEN = datetime(2026, 12, 22, 9, 30, tzinfo=timezone.utc)


def test_a_stale_upload_write_in_the_same_tick_is_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(upload_repository, "utc_now", lambda: FROZEN)
    db = OrmDatabase(tmp_path / "u.sqlite3")
    sessions = SessionRepository(db)
    uploads = UploadRepository(db)

    async def scenario():
        await db.initialize()
        await sessions.write({"id": "s1", "name": "S", "status": "waiting_for_upload",
                              "createdAt": "2026-01-01T00:00:00Z"})
        await uploads.write({"id": "u1", "sessionId": "s1", "status": "uploading", "files": [],
                             "expiresAt": (FROZEN + timedelta(hours=1)).isoformat()})
        first = await uploads.read("u1")
        second = await uploads.read("u1")
        first["status"] = "aborted"
        await uploads.write(first)
        second["status"] = "assembling"
        refused = False
        try:
            await uploads.write(second)
        except Exception:
            refused = True
        assert refused, f"stale write landed; status now {(await uploads.read('u1'))['status']}"

    asyncio.run(scenario())
