"""The Drive API client: one fixed host, the caller's own access, typed errors.

Every request goes to ``www.googleapis.com/drive/v3`` with an id that passed
``parse_drive_reference``'s shape check; nothing else is ever fetched. Errors
are translated into ``AppError``s the upload screen can show, and never into a
401 — the browser treats a 401 from this API as "your session ended" and signs
the user out, which is not what an expired *Google* token means.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.core.exceptions import AppError
from app.services.google_drive import DRIVE_FOLDER_MIME_TYPE, DriveFile, GoogleDriveClient

FILE_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz_-012"
FOLDER_ID = "1nvP7EfJ_O-CM44Pz6VhcyDpNVwnrR9hQ"
VIDEO = bytes(range(256)) * 40


def _metadata(**overrides):
    body = {
        "id": FILE_ID,
        "name": "Station 3 - Constipation.mp4",
        "mimeType": "video/mp4",
        "size": str(len(VIDEO)),
        "sha256Checksum": "ab" * 32,
        "trashed": False,
    }
    body.update(overrides)
    return body


class Recorder:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def _client(handler, **kwargs) -> tuple[GoogleDriveClient, Recorder]:
    recorder = Recorder(handler)
    return GoogleDriveClient(transport=httpx.MockTransport(recorder), **kwargs), recorder


def test_metadata_is_read_with_the_users_token_from_the_fixed_host() -> None:
    client, recorder = _client(lambda request: httpx.Response(200, json=_metadata()))

    found = asyncio.run(client.get_file(FILE_ID, access_token="ya29.token"))

    assert found == DriveFile(
        id=FILE_ID,
        name="Station 3 - Constipation.mp4",
        mime_type="video/mp4",
        size_bytes=len(VIDEO),
        sha256="ab" * 32,
    )
    request = recorder.requests[0]
    assert request.url.host == "www.googleapis.com"
    assert request.url.path == f"/drive/v3/files/{FILE_ID}"
    assert request.headers["Authorization"] == "Bearer ya29.token"
    assert request.url.params["supportsAllDrives"] == "true"
    assert "key" not in request.url.params


def test_without_a_token_the_server_api_key_reads_a_public_file() -> None:
    client, recorder = _client(lambda request: httpx.Response(200, json=_metadata()), api_key="server-key")

    asyncio.run(client.get_file(FILE_ID))

    request = recorder.requests[0]
    assert request.url.params["key"] == "server-key"
    assert "Authorization" not in request.headers


def test_with_neither_a_token_nor_a_key_nothing_is_sent() -> None:
    client, recorder = _client(lambda request: httpx.Response(200, json=_metadata()))

    with pytest.raises(AppError) as caught:
        asyncio.run(client.get_file(FILE_ID))

    assert caught.value.status_code == 400
    assert "sign in" in caught.value.message.lower()
    assert recorder.requests == []


def test_a_malformed_id_never_reaches_the_network() -> None:
    client, recorder = _client(lambda request: httpx.Response(200, json=_metadata()))

    with pytest.raises(AppError) as caught:
        asyncio.run(client.get_file("../../admin", access_token="t"))

    assert caught.value.status_code == 400
    assert recorder.requests == []


@pytest.mark.parametrize(
    ("status", "expected_status", "words"),
    [
        (401, 403, "sign in to google again"),
        (403, 403, "refused"),
        (404, 404, "not found"),
        (429, 502, "try again"),
        (503, 502, "try again"),
    ],
)
def test_drive_refusals_become_errors_the_screen_can_show(status, expected_status, words) -> None:
    client, _ = _client(lambda request: httpx.Response(status, json={"error": {"message": "x"}}))

    with pytest.raises(AppError) as caught:
        asyncio.run(client.get_file(FILE_ID, access_token="t"))

    assert caught.value.status_code == expected_status
    assert words in caught.value.message.lower()
    assert caught.value.status_code != 401


def test_a_vendor_message_never_carries_the_token_back() -> None:
    client, _ = _client(
        lambda request: httpx.Response(403, json={"error": {"message": "bad token ya29.secret-token"}})
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(client.get_file(FILE_ID, access_token="ya29.secret-token"))

    assert "ya29.secret-token" not in caught.value.message


def test_a_dropped_connection_is_a_retryable_gateway_error() -> None:
    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    client, _ = _client(handler)

    with pytest.raises(AppError) as caught:
        asyncio.run(client.get_file(FILE_ID, access_token="t"))

    assert caught.value.status_code == 502
    assert caught.value.retryable


def test_a_folder_lists_its_files_across_pages() -> None:
    pages = {
        None: {"files": [_metadata(id="A" * 20, name="one.mp4")], "nextPageToken": "p2"},
        "p2": {"files": [_metadata(id="B" * 20, name="two.mov", mimeType="video/quicktime")]},
    }

    def handler(request):
        return httpx.Response(200, json=pages[request.url.params.get("pageToken")])

    client, recorder = _client(handler)

    files = asyncio.run(client.list_folder(FOLDER_ID, access_token="t"))

    assert [item.name for item in files] == ["one.mp4", "two.mov"]
    query = recorder.requests[0].url.params["q"]
    assert f"'{FOLDER_ID}' in parents" in query
    assert "trashed = false" in query
    assert recorder.requests[0].url.params["includeItemsFromAllDrives"] == "true"


def test_a_folder_is_recognised_by_its_metadata() -> None:
    client, _ = _client(
        lambda request: httpx.Response(200, json=_metadata(id=FOLDER_ID, mimeType=DRIVE_FOLDER_MIME_TYPE, size=None))
    )

    found = asyncio.run(client.get_file(FOLDER_ID, access_token="t"))

    assert found.is_folder
    assert found.size_bytes is None


def _collect(client: GoogleDriveClient, offset: int = 0) -> bytes:
    async def run() -> bytes:
        chunks = []
        async for chunk in client.stream(FILE_ID, access_token="t", offset=offset):
            chunks.append(chunk)
        return b"".join(chunks)

    return asyncio.run(run())


def test_the_content_streams_from_alt_media() -> None:
    def handler(request):
        assert request.url.params["alt"] == "media"
        assert "Range" not in request.headers
        return httpx.Response(200, content=VIDEO)

    client, _ = _client(handler)

    assert _collect(client) == VIDEO


def test_a_resumed_download_asks_for_the_rest_only() -> None:
    def handler(request):
        assert request.headers["Range"] == "bytes=1000-"
        return httpx.Response(206, content=VIDEO[1000:])

    client, _ = _client(handler)

    assert _collect(client, offset=1000) == VIDEO[1000:]


def test_a_resumed_download_answered_from_byte_zero_is_refused() -> None:
    client, _ = _client(lambda request: httpx.Response(200, content=VIDEO))

    with pytest.raises(AppError):
        _collect(client, offset=1000)


def test_a_redirect_is_followed_only_to_google_content_hosts() -> None:
    def handler(request):
        if request.url.host == "www.googleapis.com":
            return httpx.Response(302, headers={"Location": "https://doc-0s.googleusercontent.com/x"})
        return httpx.Response(200, content=VIDEO)

    client, recorder = _client(handler)

    assert _collect(client) == VIDEO
    assert recorder.requests[-1].url.host == "doc-0s.googleusercontent.com"


def test_a_redirect_anywhere_else_is_refused() -> None:
    def handler(request):
        if request.url.host == "www.googleapis.com":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
        raise AssertionError("followed a redirect off Google")

    client, _ = _client(handler)

    with pytest.raises(AppError):
        _collect(client)


def test_metadata_parses_without_optional_fields() -> None:
    body = _metadata()
    del body["sha256Checksum"]
    client, _ = _client(lambda request: httpx.Response(200, content=json.dumps(body)))

    assert asyncio.run(client.get_file(FILE_ID, access_token="t")).sha256 is None
