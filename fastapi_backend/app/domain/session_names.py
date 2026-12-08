"""What a session name is: one rule, shared by every layer.

The browser mirrors this in ``src/lib/sessionName.js``; both are pinned to the
same table, ``test/fixtures/session_names.json``. Python's ``str.casefold`` is
the authority for the comparison key.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any

from app.core.utils import parse_iso

SESSION_NAME_MAX_LENGTH = 80

_WHITESPACE_RUN = re.compile(r"\s+")
# Collapsed to a single space rather than rejected.
_ALLOWED_CONTROLS = frozenset("\t\n\r")


def normalize_session_name(raw: object) -> str:
    """NFC, whitespace runs collapsed, trimmed, cut to the limit. Never raises."""
    text = unicodedata.normalize("NFC", str(raw or ""))
    text = _WHITESPACE_RUN.sub(" ", text).strip()
    return text[:SESSION_NAME_MAX_LENGTH].strip()


def session_name_key(name: object) -> str:
    """The comparison key two names must not share."""
    return normalize_session_name(name).casefold()


def validate_session_name(raw: object) -> str:
    """The normalised name, or ``ValueError`` saying what is wrong with it."""
    name = normalize_session_name(raw)
    if not name:
        raise ValueError("Session name is required.")
    for char in str(raw):
        if char not in _ALLOWED_CONTROLS and unicodedata.category(char) in {"Cc", "Cf"}:
            raise ValueError("Session name cannot contain control characters.")
    return name


def fallback_session_name(session: dict[str, Any]) -> str:
    """Deterministic display name for a session that has none, computed at read
    time and never stored: the uploaded video's file name without its extension,
    else the creation date."""
    video = (session.get("files") or {}).get("video") or {}
    stem = Path(str(video.get("originalName") or "")).stem.strip()
    if stem:
        return stem
    created = parse_iso(session.get("createdAt"))
    return f"Session {created.strftime('%Y-%m-%d %H:%M')}" if created else ""
