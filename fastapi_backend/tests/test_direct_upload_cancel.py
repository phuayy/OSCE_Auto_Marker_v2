"""A direct (GCS) transfer must die with its upload (audit F6).

The browser PUTs at a resumable session URI the server minted. Deleting the
session, aborting the upload or expiring it removed the object, but not that
session: a browser still sending finished its PUT afterwards, and the student's
recording landed in the bucket with nothing left that named it. The URI is now
kept on the upload record and cancelled first. It is a bearer capability, so it
may appear in ``initiate``'s own answer and nowhere else.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import AppError
from app.schemas.uploads import CompleteUploadRequest, InitiateUploadRequest
from app.storage import GcsObjectStorageService
from tests.test_gcs_upload_lifecycle import CASE_STUDY, VIDEO, _gcs_container, _init_gcs, _until_settled, _upload_directly


async def _initiate(container) -> tuple[dict, str, str, str]:
    """An upload whose browser has sent nothing yet: (answer, upload id, session id, video key)."""
    answer = await container.async_uploads.initiate(
        InitiateUploadRequest(
            autoProcess=False,
            files=[
                {"kind": "video", "originalName": "s.mp4", "mimeType": "video/mp4", "sizeBytes": len(VIDEO)},
                {"kind": "caseStudy", "originalName": "c.pdf", "mimeType": "application/pdf",
                 "sizeBytes": len(CASE_STUDY)},
            ],
        )
    )
    video = next(item for item in answer["fileUploads"] if item["kind"] == "video")
    return answer, answer["uploadId"], answer["session"]["id"], video["key"]


async def _expire(container, upload_id: str) -> None:
    upload = await container.async_uploads.repository.read(upload_id)
    upload["expiresAt"] = "2000-01-01T00:00:00+00:00"
    await container.async_uploads.repository.write(upload)
    await container.async_uploads.recover_expired_uploads()


async def _end(container, how: str, upload_id: str, session_id: str) -> None:
    if how == "delete":
        await container.session_maintenance.delete_session(session_id)
    elif how == "abort":
        await container.async_uploads.abort(upload_id)
    else:
        await _expire(container, upload_id)


ENDINGS = ["delete", "abort", "expire"]


@pytest.mark.parametrize("how", ENDINGS)
def test_a_transfer_still_running_cannot_finish_afterwards(tmp_path, monkeypatch, how) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        _answer, upload_id, session_id, key = await _initiate(container)

        await _end(container, how, upload_id, session_id)
        bucket.receive_direct_upload(key, VIDEO, "video/mp4")  # the browser's last PUT

        assert bucket.objects == {}
        assert {s["state"] for s in bucket.sessions.values()} == {"cancelled"}
        await container.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize("how", ENDINGS)
def test_a_put_landing_just_before_the_cancel_is_still_deleted(tmp_path, monkeypatch, how) -> None:
    """The order matters: delete-then-cancel would leave an object finished in between."""

    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        _answer, upload_id, session_id, key = await _initiate(container)

        def cancel(uri: str) -> int:
            if bucket.sessions[uri]["name"] == key:
                bucket.receive_direct_upload(key, VIDEO, "video/mp4")
            return bucket.cancel_session(uri)

        monkeypatch.setattr(container.storage, "_delete_session_uri", cancel)
        await _end(container, how, upload_id, session_id)

        assert bucket.objects == {}
        await container.shutdown()

    asyncio.run(_run())


def _unreachable(_uri: str) -> int:
    raise OSError("network is unreachable")


@pytest.mark.parametrize("how", ENDINGS)
@pytest.mark.parametrize("answer", [lambda _uri: 410, lambda _uri: 404, lambda _uri: 503, _unreachable],
                         ids=["gone", "unknown", "unavailable", "unreachable"])
def test_a_cancel_that_does_not_work_never_stops_the_cleanup(tmp_path, monkeypatch, how, answer, caplog) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        upload_id, session_id, _keys = await _upload_directly(container, bucket)
        monkeypatch.setattr(container.storage, "_delete_session_uri", answer)
        monkeypatch.setattr("app.storage.gcs._CANCEL_RETRY_SECONDS", 0)

        await _end(container, how, upload_id, session_id)

        assert bucket.objects == {}
        assert "upload_id=secret" not in caplog.text
        # Only a session that may still be open is worth an operator's attention.
        assert ("may still finish" in caplog.text) is (answer(None) == 503 if answer is not _unreachable else True)
        await container.shutdown()

    with caplog.at_level(logging.INFO):
        asyncio.run(_run())


def test_a_passing_outage_is_retried(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        _answer, upload_id, session_id, key = await _initiate(container)
        failed: set[str] = set()

        def flaky(uri: str) -> int:
            if uri not in failed:
                failed.add(uri)
                return 503
            return bucket.cancel_session(uri)

        monkeypatch.setattr(container.storage, "_delete_session_uri", flaky)
        monkeypatch.setattr("app.storage.gcs._CANCEL_RETRY_SECONDS", 0)
        await _end(container, "delete", upload_id, session_id)
        bucket.receive_direct_upload(key, VIDEO, "video/mp4")

        assert bucket.objects == {}
        await container.shutdown()

    asyncio.run(_run())


def test_an_upload_recorded_before_the_uri_was_kept_is_still_cleaned_up(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        upload_id, _session_id, _keys = await _upload_directly(container, bucket)
        upload = await container.async_uploads.repository.read(upload_id)
        for record in upload["files"]:
            del record["uploadUrl"]
        await container.async_uploads.repository.write(upload)

        await container.async_uploads.abort(upload_id)

        assert bucket.objects == {}
        await container.shutdown()

    asyncio.run(_run())


def test_the_session_uri_is_in_the_initiate_answer_and_nowhere_else(tmp_path, monkeypatch, caplog) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        seen: list[object] = []
        monkeypatch.setattr(service.events, "publish", _recorder(seen))

        answer, upload_id, session_id, _key = await _initiate(container)
        assert all("upload_id=secret" in item.pop("uploadUrl") for item in answer["fileUploads"])
        seen.append(answer)
        seen.append(await service.status(upload_id))
        seen.append(await service.abort(upload_id))

        second, second_session, _keys = await _upload_directly(container, bucket)
        seen.append(await service.complete(second, CompleteUploadRequest()))
        seen.append(await _until_settled(container, second_session))
        await service._background_tasks.drain()
        for sid in (session_id, second_session):
            session = await container.sessions.read(sid)
            seen.extend([session, container.sessions.public_session(session)])
            seen.append(await container.jobs.list_jobs(sid))
        seen.append(await container.sessions.list_sessions())
        await container.session_maintenance.delete_session(second_session)

        assert "upload_id=secret" not in json.dumps(seen, default=str)
        await container.shutdown()

    with caplog.at_level(logging.INFO):
        asyncio.run(_run())
    assert "upload_id=secret" not in caplog.text


def test_a_database_error_does_not_quote_the_session_uri(tmp_path, monkeypatch) -> None:
    """SQLAlchemy puts a statement's parameters in the error text, and a failed
    assembly's error text is shown on the session."""

    async def _run() -> None:
        container, _bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        _answer, upload_id, _session_id, _key = await _initiate(container)
        upload = await container.async_uploads.repository.read(upload_id)
        with pytest.raises(IntegrityError) as raised:
            await container.async_uploads.repository.write({**upload, "sessionId": "no-such-session"})
        assert "upload_id=secret" not in str(raised.value)
        await container.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize("ending", ["abort", "complete"])
def test_an_ended_upload_record_goes_at_expiry_and_its_uri_with_it(tmp_path, monkeypatch, ending) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        upload_id, session_id, _keys = await _upload_directly(container, bucket)
        if ending == "abort":
            await service.abort(upload_id)
        else:
            await service.complete(upload_id, CompleteUploadRequest())
            await _until_settled(container, session_id)
            await service._background_tasks.drain()

        await _expire(container, upload_id)

        assert await service.repository.read_all() == []
        await container.shutdown()

    asyncio.run(_run())


def _recorder(seen: list[object]):
    async def publish(*args, **kwargs) -> None:
        seen.append([args, kwargs])

    return publish


def test_the_cancel_is_a_delete_with_no_body_and_reads_a_499(caplog) -> None:
    """The wire format Google documents (``curl -X DELETE -H "Content-Length: 0" SESSION_URI``)."""
    requests: list[tuple[str, str, str | None, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_DELETE(self) -> None:  # noqa: N802
            requests.append((self.command, self.path, self.headers["Content-Length"], self.headers["Authorization"]))
            self.send_response(499)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with caplog.at_level(logging.INFO):
            status = GcsObjectStorageService._delete_session_uri(
                f"http://127.0.0.1:{server.server_port}/o?uploadType=resumable&upload_id=secret-1"
            )
    finally:
        server.shutdown()
        server.server_close()

    assert status == 499
    assert requests == [("DELETE", "/o?uploadType=resumable&upload_id=secret-1", "0", None)]
    assert "secret-1" not in caplog.text


# --- a slow or silent Google never holds the database ----------------------


async def _with_a_hanging_cancel(container, monkeypatch, work) -> tuple[float, float, int]:
    """Run ``work`` while every cancel hangs; returns (its seconds, the longest
    an unrelated session write waited meanwhile, cancels asked)."""
    asked: list[str] = []
    release = threading.Event()

    def hang(uri: str) -> int:
        asked.append(uri)
        release.wait(20)
        return 499

    monkeypatch.setattr(container.storage, "_delete_session_uri", hang)
    monkeypatch.setattr("app.storage.gcs._CANCEL_BUDGET_SECONDS", 1.0)
    clock = asyncio.get_running_loop().time
    _answer, _upload_id, other_session, _key = await _initiate(container)
    started = clock()
    task = asyncio.create_task(work())
    waited = 0.0
    try:
        while not task.done():
            before = clock()
            await container.sessions.update(other_session, lambda session: session.update(error="x"))
            waited = max(waited, clock() - before)
            await asyncio.sleep(0.02)
            if clock() - started > 8:
                break
        elapsed = clock() - started
    finally:
        release.set()
    await task
    return elapsed, waited, len(asked)


def test_an_abort_with_a_hanging_cancel_is_bounded_and_blocks_no_other_write(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        upload_id, _session_id, _keys = await _upload_directly(container, bucket)

        elapsed, waited, asked = await _with_a_hanging_cancel(
            container, monkeypatch, lambda: container.async_uploads.abort(upload_id)
        )

        assert asked == 2
        assert elapsed < 3 and waited < 0.8, (elapsed, waited)
        assert bucket.objects == {}
        # Not known to be closed, so it is kept for the expiry sweep to try again.
        upload = await container.async_uploads.repository.read(upload_id)
        assert upload["status"] == "aborted" and all(record["uploadUrl"] for record in upload["files"])
        await container.shutdown()

    asyncio.run(_run())


def test_the_expiry_sweep_shares_one_limit_between_all_its_uploads(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, _bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        for _ in range(4):
            _answer, upload_id, _session_id, _key = await _initiate(container)
            upload = await service.repository.read(upload_id)
            upload["expiresAt"] = "2000-01-01T00:00:00+00:00"
            await service.repository.write(upload)

        elapsed, waited, _asked = await _with_a_hanging_cancel(
            container, monkeypatch, service.recover_expired_uploads
        )

        assert elapsed < 3 and waited < 0.8, (elapsed, waited)
        assert len(await service.repository.read_all()) == 1  # the unrelated, live upload
        await container.shutdown()

    asyncio.run(_run())


def test_an_aborted_upload_keeps_no_session_uri_once_it_is_closed(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, _bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        _answer, upload_id, _session_id, _key = await _initiate(container)
        await container.async_uploads.abort(upload_id)
        upload = await container.async_uploads.repository.read(upload_id)
        assert "upload_id=secret" not in json.dumps(upload)
        await container.shutdown()

    asyncio.run(_run())


def test_an_upload_that_is_committing_is_never_cancelled(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        upload_id, session_id, keys = await _upload_directly(container, bucket)
        asked: list[str] = []
        monkeypatch.setattr(container.storage, "_delete_session_uri", lambda uri: asked.append(uri) or 499)
        await service.complete(upload_id, CompleteUploadRequest())
        with pytest.raises(AppError) as refused:
            await service.abort(upload_id)
        assert refused.value.status_code == 409
        await _until_settled(container, session_id)
        await service._background_tasks.drain()

        assert asked == []  # the browser finished both sessions itself
        assert set(bucket.objects) == set(keys.values())
        upload = await service.repository.read(upload_id)
        assert "upload_id=secret" not in json.dumps(upload)
        await container.shutdown()

    asyncio.run(_run())


def test_a_job_that_cannot_start_after_the_record_was_swept_keeps_the_sessions_video(tmp_path, monkeypatch) -> None:
    """"The session was deleted" is read from the session, not from the upload
    record: the expiry sweep may already have removed that of a committed one."""

    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        upload_id, session_id, keys = await _upload_directly(container, bucket)

        async def swept_then_down(_job) -> None:
            await _expire(container, upload_id)
            raise RuntimeError("queue is down")

        monkeypatch.setattr(container.jobs, "start_job", swept_then_down)
        await service.complete(upload_id, CompleteUploadRequest())
        await _until_settled(container, session_id)
        await service._background_tasks.drain()

        assert await service.repository.read_all() == []
        assert set(bucket.objects) == set(keys.values())
        assert (await container.sessions.read(session_id))["status"] == "uploaded"
        await container.shutdown()

    asyncio.run(_run())
