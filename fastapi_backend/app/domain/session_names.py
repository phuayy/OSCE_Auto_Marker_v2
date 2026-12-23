"""What a session name is: one rule, shared by every layer.

The browser mirrors this in ``src/lib/sessionName.js``; both are pinned to the
same table, ``test/fixtures/session_names.json``. Python's ``str.casefold`` is
the authority for the comparison key.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

from app.core.utils import parse_iso

SESSION_NAME_MAX_LENGTH = 80
# A taken name is retried as "<name> 2" ... "<name> 50".
SESSION_NAME_MAX_NUMBER = 50
# In a clip child's ``clipSource``: the label its automatic name was built from,
# or None for a name given by hand.
AUTO_LABEL_KEY = "autoLabel"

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


def _numbered(name: str, number: int) -> str:
    return f"{name} {number}" if number > 1 else name


def clip_child_name(parent: object, label: object, number: int = 1) -> str:
    """``"<recording> - <label>"``, with `` 2``, `` 3`` ... when that is taken.

    The label says which student it is, so the recording's part is what gives
    way at the length limit (all of it for a label that fills the name).
    """
    tail = _numbered("", number)
    label_part = (normalize_session_name(label) or "Clip")[: SESSION_NAME_MAX_LENGTH - len(tail)].rstrip()
    room = SESSION_NAME_MAX_LENGTH - len(f" - {label_part}{tail}")
    parent_part = normalize_session_name(parent)[: max(room, 0)].rstrip()
    return f"{parent_part} - {label_part}{tail}" if parent_part else f"{label_part}{tail}"


def clip_labels(clips: object) -> dict[str, str]:
    """Each clip's label as it is written in a name, by clip id."""
    return {
        str(clip.get("id")): normalize_session_name(clip.get("label")) or "Clip"
        for clip in (clips if isinstance(clips, list) else []) if isinstance(clip, dict)
    }


def clip_child_keys(parent: object, clips: object) -> set[str]:
    """The keys of the plain names ``clips`` give their children.

    A number must not spell one: the second "Retake" is not "Retake 2" beside a
    clip that is called that.
    """
    return {session_name_key(clip_child_name(parent, label)) for label in clip_labels(clips).values()}


def _spelled_out(parent: str, label: str, number: int) -> str:
    return _numbered(f"{parent} - {label}", number)


def _end_cut_name(parent: str, label: str, number: int) -> str:
    """The name an earlier version gave a clip child: cut from the end, label first."""
    base = normalize_session_name(f"{parent} - {label}")
    tail = _numbered("", number)
    return normalize_session_name(f"{base[: SESSION_NAME_MAX_LENGTH - len(tail)]}{tail}")


@dataclass(frozen=True)
class ClipChildMove:
    """Where one clip child's name goes: the names it may take, best first."""

    names: list[str]
    number: int = 1  # the one it had
    label: str | None = None  # what the new name is built from; None: not an automatic name


def clip_child_move(
    name: object, parent: object, new_parent: object, source: dict[str, Any], labels: dict[str, str],
    old_label: str | None = None,
) -> ClipChildMove | None:
    """The new name of a clip child whose recording is called ``new_parent``
    (``parent`` before) and whose clips are labelled ``labels`` by id.

    ``None``: nothing to do, because it was named by hand or is right already.
    ``source`` is its ``clipSource``: ``autoLabel`` there says which label the
    name was built from, ``None`` that a person gave it. Rows of an earlier
    version have no such key. Theirs is automatic when it spells the label this
    clip had when it was assessed, or one any clip of the recording has now or
    had until this change (``old_label``): that version could leave a child
    under its neighbour's. Any other ``"<recording> - ..."`` of theirs only
    follows the recording.

    A name whose label is out of date takes the lowest number that is free. One
    that only follows its recording keeps its number, and has no other choice (a
    taken name is the caller's conflict) unless shortening made two names meet.
    """
    name, parent, new_parent = (normalize_session_name(value) for value in (name, parent, new_parent))
    match = re.search(r" ([0-9]{1,2})$", name)
    last = int(match.group(1)) if match else 1
    numbers = (1, last) if 1 < last <= SESSION_NAME_MAX_NUMBER else (1,)
    current = labels.get(str(source.get("clipId")))
    end_cut = False

    if AUTO_LABEL_KEY in source:
        label = source[AUTO_LABEL_KEY]
        if label is None:
            return None
        number = next((n for n in numbers if name == clip_child_name(parent, label, n)), None)
    else:
        earlier = [normalize_session_name(value) or "Clip" for value in (source.get("label"), old_label) if value is not None]
        label = number = None
        for n, known in product(numbers, [*([current] if current else []), *earlier, *labels.values()]):
            full = name == clip_child_name(parent, known, n)
            if full or name == _end_cut_name(parent, known, n):
                label, number, end_cut = known, n, not full
                break

    if label is None:
        # Longest recording part first, for a recording that has " - " in its name.
        rest = next((
            text for text in [name[m.start() + 3:] for m in re.finditer("(?= - )", name)][::-1]
            if name == clip_child_name(parent, text)
        ), None)
        if rest is None or parent == new_parent:
            return None
        shortened = clip_child_name(new_parent, rest) != _spelled_out(new_parent, rest, 1)
        highest = SESSION_NAME_MAX_NUMBER if shortened else 1
        return ClipChildMove([clip_child_name(new_parent, rest, n) for n in range(1, highest + 1)])

    target = current or label
    outdated = end_cut or number is None or label != target
    if parent == new_parent and not outdated:
        return None
    number = number or 1
    lowest = 1 if outdated or name != _spelled_out(parent, label, number) else number
    shortened = clip_child_name(new_parent, target, number) != _spelled_out(new_parent, target, number)
    highest = SESSION_NAME_MAX_NUMBER if outdated or shortened else number
    return ClipChildMove([clip_child_name(new_parent, target, n) for n in range(lowest, highest + 1)], number, target)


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
