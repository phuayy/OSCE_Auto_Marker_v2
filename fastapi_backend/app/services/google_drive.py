"""A minimal Google Drive API v3 client: read a file's metadata, list a
folder, stream a file's bytes.

The import flow's only outbound host. Three rules keep it from being a request
forgery primitive or a credential leak:

* Every request goes to ``https://www.googleapis.com/drive/v3/files`` with an
  id that matched ``DRIVE_ID_PATTERN``; no caller-supplied URL is ever fetched.
  A redirect (Drive may hand the bytes off to its content host) is followed
  only to ``*.googleusercontent.com`` or back to ``www.googleapis.com``.
* The user's OAuth access token is held for the call and never stored or
  echoed: vendor messages pass through ``redact_secrets`` first.
* No Drive refusal is answered as 401. The browser treats a 401 from this API
  as "your session here ended" and signs the user out; an expired *Google*
  token is a 403 with a message that says to sign in to Google again.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import httpx

from app.core.exceptions import AppError
from app.domain.drive_reference import is_drive_id

logger = logging.getLogger(__name__)

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3/files"
DRIVE_FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
# Native Google Docs/Sheets/... have no bytes to download (only exports).
GOOGLE_NATIVE_MIME_PREFIX = "application/vnd.google-apps."
METADATA_FIELDS = "id,name,mimeType,size,sha256Checksum,trashed"
STREAM_CHUNK_BYTES = 1024 * 1024
MAX_REDIRECTS = 3
FOLDER_PAGE_SIZE = 200
# A folder of exam-day recordings is tens of files; this bounds a pathological one.
MAX_FOLDER_PAGES = 10


def _redirect_allowed(url: httpx.URL) -> bool:
    host = (url.host or "").lower()
    return url.scheme == "https" and (host == "www.googleapis.com" or host.endswith(".googleusercontent.com"))


@dataclass(frozen=True)
class DriveFile:
    id: str
    name: str
    mime_type: str
    size_bytes: int | None
    sha256: str | None = None

    @property
    def is_folder(self) -> bool:
        return self.mime_type == DRIVE_FOLDER_MIME_TYPE

    @property
    def is_native_google_document(self) -> bool:
        return self.mime_type.startswith(GOOGLE_NATIVE_MIME_PREFIX)

    @classmethod
    def from_api(cls, body: dict[str, Any]) -> "DriveFile":
        raw_size = body.get("size")
        try:
            size = int(raw_size) if raw_size not in (None, "") else None
        except (TypeError, ValueError):
            size = None
        sha256 = str(body.get("sha256Checksum") or "").lower() or None
        return cls(
            id=str(body.get("id") or ""),
            name=str(body.get("name") or ""),
            mime_type=str(body.get("mimeType") or ""),
            size_bytes=size,
            sha256=sha256,
        )


class GoogleDriveClient:
    """``transport`` is for tests (``httpx.MockTransport``); production uses httpx's own."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.api_key = (api_key or "").strip() or None
        self._transport = transport
        self._timeout = httpx.Timeout(timeout_seconds, connect=15.0)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def get_file(self, file_id: str, *, access_token: str | None = None) -> DriveFile:
        body = await self._get_json(
            f"{DRIVE_API_BASE}/{self._checked_id(file_id)}",
            {"fields": METADATA_FIELDS},
            access_token,
        )
        return DriveFile.from_api(body)

    async def list_folder(self, folder_id: str, *, access_token: str | None = None) -> list[DriveFile]:
        checked = self._checked_id(folder_id)
        files: list[DriveFile] = []
        page_token: str | None = None
        for _ in range(MAX_FOLDER_PAGES):
            params = {
                "q": f"'{checked}' in parents and trashed = false",
                "fields": f"nextPageToken,files({METADATA_FIELDS})",
                "pageSize": str(FOLDER_PAGE_SIZE),
                "orderBy": "name",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            body = await self._get_json(DRIVE_API_BASE, params, access_token)
            files.extend(DriveFile.from_api(item) for item in body.get("files") or [] if isinstance(item, dict))
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        return files

    async def stream(
        self, file_id: str, *, access_token: str | None = None, offset: int = 0
    ) -> AsyncIterator[bytes]:
        """The file's bytes from ``offset`` on, in chunks. A resumed download
        (``offset > 0``) must be answered with 206, or the bytes would land at
        the wrong position."""
        url = httpx.URL(f"{DRIVE_API_BASE}/{self._checked_id(file_id)}")
        params = self._auth_params({"alt": "media"}, access_token)
        headers = self._auth_headers(access_token)
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"
        async with self._client() as client:
            for _ in range(MAX_REDIRECTS + 1):
                request = client.build_request("GET", url, params=params, headers=headers)
                response = await self._send(client, request, stream=True)
                try:
                    if response.is_redirect:
                        target = httpx.URL(urljoin(str(url), response.headers.get("Location", "")))
                        if not _redirect_allowed(target):
                            raise AppError("Google Drive redirected the download somewhere unexpected.", status_code=502)
                        url, params = target, None
                        continue
                    self._raise_for_status(response, access_token, body=await response.aread() if response.is_error else None)
                    if offset > 0 and response.status_code != 206:
                        raise AppError("Google Drive could not resume the download; start the import again.", status_code=502)
                    try:
                        async for chunk in response.aiter_bytes(STREAM_CHUNK_BYTES):
                            yield chunk
                    except httpx.HTTPError as error:
                        raise AppError(
                            "The download from Google Drive was interrupted. Try again.", status_code=502
                        ) from error
                    return
                finally:
                    await response.aclose()
        raise AppError("Google Drive redirected the download too many times.", status_code=502)

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self._transport, timeout=self._timeout, follow_redirects=False)

    @staticmethod
    def _checked_id(file_id: str) -> str:
        if not is_drive_id(file_id):
            raise AppError("That is not a Google Drive file id.", status_code=400)
        return file_id

    def _require_auth(self, access_token: str | None) -> None:
        if not access_token and not self.api_key:
            raise AppError("Sign in to Google Drive to import this file.", status_code=400)

    def _auth_headers(self, access_token: str | None) -> dict[str, str]:
        self._require_auth(access_token)
        return {"Authorization": f"Bearer {access_token}"} if access_token else {}

    def _auth_params(self, params: dict[str, str], access_token: str | None) -> dict[str, str]:
        merged = {**params, "supportsAllDrives": "true"}
        if not access_token and self.api_key:
            merged["key"] = self.api_key
        return merged

    async def _get_json(self, url: str, params: dict[str, str], access_token: str | None) -> dict[str, Any]:
        headers = self._auth_headers(access_token)
        async with self._client() as client:
            request = client.build_request("GET", url, params=self._auth_params(params, access_token), headers=headers)
            response = await self._send(client, request, stream=False)
            self._raise_for_status(response, access_token, body=response.content)
            try:
                body = response.json()
            except ValueError as error:
                raise AppError("Google Drive sent an unreadable answer. Try again.", status_code=502) from error
        if not isinstance(body, dict):
            raise AppError("Google Drive sent an unreadable answer. Try again.", status_code=502)
        return body

    @staticmethod
    async def _send(client: httpx.AsyncClient, request: httpx.Request, *, stream: bool) -> httpx.Response:
        try:
            return await client.send(request, stream=stream)
        except httpx.HTTPError as error:
            raise AppError("Could not reach Google Drive. Try again.", status_code=502) from error

    def _raise_for_status(self, response: httpx.Response, access_token: str | None, *, body: bytes | None) -> None:
        if response.is_success:
            return
        detail = self._vendor_reason(body, access_token)
        status = response.status_code
        if status == 401:
            raise AppError("Your Google sign-in has expired. Sign in to Google again and retry.", status_code=403)
        if status == 403:
            suffix = f" ({detail})" if detail else ""
            raise AppError(
                "Google Drive refused access to this file. Check that the signed-in Google account can open it"
                f"{suffix}.",
                status_code=403,
            )
        if status == 404:
            raise AppError(
                "File not found in Google Drive, or not shared with the signed-in Google account.",
                status_code=404,
            )
        if status == 416:
            raise AppError("Google Drive could not resume the download; start the import again.", status_code=502)
        logger.warning("Google Drive answered %s: %s", status, detail)
        raise AppError("Google Drive is not answering right now. Try again in a minute.", status_code=502)

    def _vendor_reason(self, body: bytes | None, access_token: str | None) -> str:
        if not body:
            return ""
        try:
            parsed = httpx.Response(200, content=body).json()
            message = str(((parsed or {}).get("error") or {}).get("message") or "")
        except (ValueError, AttributeError):
            message = ""
        for secret in (access_token, self.api_key):
            if secret:
                message = message.replace(secret, "[redacted]")
        return message[:200]
