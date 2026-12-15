"""Change which communication rubric version a session is marked against.

The sibling of :mod:`case_study_service` for the other rubric: the session
pins a version at upload, and this repoints it until the session's
communication is marked. Eligibility is
:func:`ensure_communication_rubric_changeable`, asked first so a refusal costs
nothing, and again inside the session write so the answer is about the row as
it is then.
"""

from __future__ import annotations

from typing import Any

from app.core.utils import utc_now_iso
from app.domain.communication_rubric_choice import SESSION_KEY, ensure_communication_rubric_changeable
from app.services.job_queue_service import JobQueueService
from app.services.rubric_service import RubricService
from app.services.session_service import SessionService


class CommunicationRubricChoiceService:
    def __init__(self, sessions: SessionService, jobs: JobQueueService, rubrics: RubricService) -> None:
        self.sessions = sessions
        self.jobs = jobs
        self.rubrics = rubrics

    async def choose(self, session_id: str, version_id: str) -> dict[str, Any]:
        """Pin ``version_id`` on the session; returns the updated session."""
        ensure_communication_rubric_changeable(await self.sessions.read(session_id))
        await self.jobs.ensure_session_unoccupied(session_id)
        choice = await self.rubrics.version_choice(version_id)

        def pin(current: dict[str, Any]) -> Any:
            ensure_communication_rubric_changeable(current)
            current[SESSION_KEY] = {**choice, "changedAt": utc_now_iso()}
            return None

        return await self.sessions.update(session_id, pin)


__all__ = ["CommunicationRubricChoiceService"]
