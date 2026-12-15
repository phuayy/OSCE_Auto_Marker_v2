"""Which communication rubric version a session is marked against (pure).

Every version stays usable: the session pins one (``communicationRubric``),
chosen at upload and changeable until its communication is marked. A session
with no choice predates this and is marked against the active version. A clip
child carries its recording's choice, copied when it is created and whenever a
finished child is re-assessed, exactly as it carries the case study.
"""

from __future__ import annotations

from typing import Any

from app.domain.enums import OutputKey
from app.domain.marking_inputs import ensure_marking_input_replaceable

SESSION_KEY = "communicationRubric"


def communication_rubric_choice(version: dict[str, Any]) -> dict[str, Any]:
    """The session's record of ``version`` (a version row as the repository returns it)."""
    return {"versionId": version["id"], "versionNumber": version["versionNumber"]}


def communication_rubric_for_child(parent: dict[str, Any]) -> dict[str, Any] | None:
    choice = parent.get(SESSION_KEY)
    return dict(choice) if isinstance(choice, dict) else None


def ensure_communication_rubric_changeable(session: dict[str, Any]) -> None:
    ensure_marking_input_replaceable(
        session,
        input_name="communication rubric",
        marked_output=OutputKey.COMMUNICATION_SCORES,
        marked_message=(
            "This session has already been marked; its communication marks were made against the current rubric."
        ),
    )
