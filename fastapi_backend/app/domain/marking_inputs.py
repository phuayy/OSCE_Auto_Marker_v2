"""When an input a session is marked against may still change (pure).

A session's case study and its communication rubric version are both chosen
at upload and both swappable afterwards, under one rule: not on a clip child
(its inputs are its recording's), not while a run is reading them, and not
once the marks they produce exist, since those marks were made against the
current input.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError
from app.domain.enums import OutputKey
from app.domain.sessions import IN_FLIGHT_STATUSES


def ensure_marking_input_replaceable(
    session: dict[str, Any], *, input_name: str, marked_output: OutputKey, marked_message: str
) -> None:
    """Refuse (409) a change to ``input_name`` the session's state rules out."""
    if session.get("parentSessionId"):
        raise AppError(f"Change the {input_name} on the recording it was cut from.", status_code=409)
    if str(session.get("status") or "").lower() in IN_FLIGHT_STATUSES:
        raise AppError("This session is being processed; wait for it to finish.", status_code=409)
    if (session.get("outputs") or {}).get(marked_output):
        raise AppError(marked_message, status_code=409)
