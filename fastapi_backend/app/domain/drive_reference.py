"""What a pasted Google Drive link names: an id, and whether it is a file or a folder.

This is the whole boundary between a user's text and the Drive API. The server
never fetches the link a user pastes; it reads the id out of it and calls the
one fixed Drive API host with that id (``app.services.google_drive``). So a
link must be on a Drive host, in one of the shapes Drive itself produces, and
the id must be the shape Drive mints, or it is refused here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import parse_qs, urlsplit

# Drive ids are URL-safe base64-ish: letters, digits, "-" and "_". Real ones
# are 19-44 characters; the bounds leave room without admitting anything else.
DRIVE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{10,200}$")

DRIVE_HOSTS = frozenset({"drive.google.com", "docs.google.com"})


class DriveReferenceKind(StrEnum):
    FILE = "file"
    FOLDER = "folder"
    # A bare id: the Drive metadata says which it is.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DriveReference:
    id: str
    kind: DriveReferenceKind


def is_drive_id(value: str) -> bool:
    return bool(DRIVE_ID_PATTERN.fullmatch(value or ""))


def _checked(candidate: str | None, kind: DriveReferenceKind) -> DriveReference:
    if candidate is None or not is_drive_id(candidate):
        raise ValueError("That Google Drive link does not name a file or folder.")
    return DriveReference(id=candidate, kind=kind)


def parse_drive_reference(text: str) -> DriveReference:
    """The file or folder ``text`` names. Raises ``ValueError`` for anything else."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("Paste a Google Drive link.")
    if "://" not in cleaned:
        if is_drive_id(cleaned):
            return DriveReference(id=cleaned, kind=DriveReferenceKind.UNKNOWN)
        raise ValueError("That is not a Google Drive link.")

    parts = urlsplit(cleaned)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in DRIVE_HOSTS:
        raise ValueError("That is not a Google Drive link.")

    segments = [segment for segment in parts.path.split("/") if segment]
    query = parse_qs(parts.query)
    query_id = (query.get("id") or [None])[0]

    # /file/d/<id>/..., /file/u/<n>/d/<id>/...
    if segments[:1] == ["file"] and "d" in segments:
        index = segments.index("d")
        return _checked(segments[index + 1] if index + 1 < len(segments) else None, DriveReferenceKind.FILE)
    # /drive/folders/<id>, /drive/u/<n>/folders/<id>
    if segments[:1] == ["drive"] and "folders" in segments:
        index = segments.index("folders")
        return _checked(segments[index + 1] if index + 1 < len(segments) else None, DriveReferenceKind.FOLDER)
    if segments == ["folderview"]:
        return _checked(query_id, DriveReferenceKind.FOLDER)
    if segments in (["open"], ["uc"]):
        return _checked(query_id, DriveReferenceKind.FILE)
    raise ValueError("That Google Drive link does not name a file or folder.")
