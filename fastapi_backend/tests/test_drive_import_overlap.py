"""Two Drive-import requests for one file must be one download (audit B7).

``start_import`` looked for a running import, asked Drive about the file, and
only then recorded the import, so a second request in that window started a
second download. On GCS the slower copy replaced the object the session had
just committed, under a generation no delete would match.
"""
from __future__ import annotations

import asyncio

import pytest

from app.core.exceptions import AppError
from tests.test_drive_import import (
    FILE_ID,
    FakeDrive,
    _client,
    _drive_video,
    _initiate,
    _no_probe,
    _request,
    _settled_session,
    _video_record,
)


class _SlowMetadata(FakeDrive):
    """``get_file`` waits for ``release``; ``failures`` are raised first, one per call."""

    def __init__(self) -> None:
        super().__init__({FILE_ID: _drive_video()})
        self.release = asyncio.Event()
        self.asked = 0
        self.failures: list[Exception] = []

    async def get_file(self, file_id, *, access_token=None):
        self.asked += 1
        await self.release.wait()
        if self.failures:
            raise self.failures.pop(0)
        return await super().get_file(file_id, access_token=access_token)


def _slow_drive(tmp_path):
    drive = _SlowMetadata()
    client, _headers = _client(tmp_path, drive)
    container = client.app.state.container
    _no_probe(container)
    return container, drive


async def _started(container, drive):
    upload_id, video_id, session_id = await _initiate(container)

    def start():
        return asyncio.create_task(container.async_uploads.start_import(upload_id, video_id, _request()))

    async def until_asked(count: int) -> None:
        for _ in range(200):
            if drive.asked >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("Drive was never asked")

    return session_id, start, until_asked


def test_a_second_request_while_the_first_is_still_starting_joins_it(tmp_path) -> None:
    container, drive = _slow_drive(tmp_path)

    async def _run() -> None:
        session_id, start, until_asked = await _started(container, drive)
        first = start()
        await until_asked(1)
        second = start()
        await asyncio.sleep(0.05)
        drive.release.set()
        answers = await asyncio.gather(first, second)
        await container.async_uploads.drain_imports()

        assert drive.offsets == [0], "the file was downloaded more than once"
        # Both callers are told about the one import, not just the winner.
        assert [_video_record(a["upload"])["import"]["status"] for a in answers] == ["running", "running"]
        assert (await _settled_session(container, session_id))["status"] == "uploaded"

    asyncio.run(_run())


@pytest.mark.parametrize("how", ["refused", "cancelled"])
def test_a_start_that_fails_does_not_block_the_next_one(tmp_path, how) -> None:
    container, drive = _slow_drive(tmp_path)

    async def _run() -> None:
        session_id, start, until_asked = await _started(container, drive)
        first = start()
        await until_asked(1)
        if how == "refused":
            drive.failures.append(AppError("Google Drive refused the request.", status_code=403))
            drive.release.set()
            with pytest.raises(AppError):
                await first
        else:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            drive.release.set()

        await start()
        await container.async_uploads.drain_imports()

        assert drive.offsets == [0]
        assert (await _settled_session(container, session_id))["status"] == "uploaded"

    asyncio.run(_run())
