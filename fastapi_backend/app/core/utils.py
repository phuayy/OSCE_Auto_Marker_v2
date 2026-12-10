from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def utc_now_iso() -> str:
    """Now as fixed-width ISO-8601 UTC text; see :func:`fixed_utc_iso`."""
    return fixed_utc_iso(datetime.now(timezone.utc))


def fixed_utc_iso(value: datetime) -> str:
    """``value`` as ``YYYY-MM-DDTHH:MM:SS.ffffffZ``: UTC, always 27 characters.

    One width is what lets text of this form be ordered and compared as
    strings (the ``jobs`` tables store and sort it that way). ``isoformat()``
    alone drops the fraction on a whole second, and ``…05Z`` sorts after
    ``…05.750000Z``. A naive value is read as UTC, as in :func:`utc_iso`.
    """
    aware = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return aware.isoformat(timespec="microseconds").replace("+00:00", "Z")


def normalize_utc_iso(value: object) -> str | None:
    """ISO-8601 text in any width or offset, rewritten as :func:`fixed_utc_iso`;
    ``None`` when ``value`` is empty or not a timestamp."""
    parsed = parse_iso(value)
    return fixed_utc_iso(parsed) if parsed is not None else None


def utc_iso(value: datetime) -> str:
    """``value`` as timezone-aware UTC ISO-8601 with ``Z``.

    SQLite hands back the naive datetimes the app stored, and everything the
    app stores is UTC, so a naive value is read as UTC; an aware one is
    converted to the same instant in UTC. A browser parses an offset-less
    string as *local* time, which is the bug this exists to prevent.
    """
    aware = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return aware.isoformat().replace("+00:00", "Z")


def parse_iso(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def runtime_seconds(started_at: object, ended_at: object) -> float:
    start, end = parse_iso(started_at), parse_iso(ended_at)
    if start is None or end is None:
        return 0.0
    return round(max(0.0, (end - start).total_seconds()), 2)


def exception_message(error: BaseException, fallback: str) -> str:
    return str(error) or type(error).__name__ or fallback


def atomic_replace(
    src: Path,
    dst: Path,
    *,
    attempts: int = 5,
    base_delay: float = 0.05,
) -> None:
    """Atomically move ``src`` onto ``dst``, retrying transient Windows sharing errors.

    ``os.replace`` is the atomic-rename primitive both the JSON record store and
    the object storage use. On Windows it raises ``PermissionError`` — WinError 5
    (access denied) or WinError 32 (sharing violation) — whenever another process
    holds a handle on ``src`` or ``dst`` without ``FILE_SHARE_DELETE``. Antivirus
    real-time scanning, the search indexer, and backup agents all do exactly this
    for the brief moment they read a just-written file, so a busy path (e.g. the
    per-part upload record rewritten dozens of times during a large upload) will
    intermittently collide with a scan and fail.

    The collision is transient: the scanner releases its handle within
    milliseconds. Retry with exponential backoff (0.05s, 0.1s, 0.2s, 0.4s → ~0.75s
    worst case over 5 attempts) so the rename outlasts the scan window without
    stalling the caller. POSIX ``os.replace`` is atomic and never hits this, so the
    first attempt returns immediately there.

    Only ``PermissionError`` is retried — ``FileNotFoundError`` (missing ``src``)
    and any other error are real faults and re-raise at once.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(base_delay * (2 ** attempt))


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        atomic_replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def sanitize_file_name(original_name: str | None) -> str:
    extension = Path(original_name or "").suffix.lower()
    stem = Path(original_name or "file").stem
    base = re.sub(r"[^a-zA-Z0-9-_]", "-", stem)
    base = re.sub(r"-+", "-", base).strip("-")[:72]
    return f"{base or 'file'}{extension}"


def clamp_number(value: float | int | str | None, minimum: float, maximum: float) -> float:
    try:
        numeric = float(value if value is not None else minimum)
    except (TypeError, ValueError):
        numeric = minimum
    return min(maximum, max(minimum, numeric))


def format_timestamp(total_seconds: float = 0) -> str:
    clamped = max(0, int(total_seconds or 0))
    hours = clamped // 3600
    minutes = (clamped % 3600) // 60
    seconds = clamped % 60
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"
