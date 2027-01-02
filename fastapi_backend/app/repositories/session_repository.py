from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    SessionDeletedError,
    SessionNameConflictError,
    SessionNotFoundError,
    SessionWriteContractError,
    StaleSessionError,
)
from app.core.json_utils import read_json_file
from app.core.utils import parse_iso, utc_iso
from app.domain.session_names import (
    AUTO_LABEL_KEY,
    SESSION_NAME_MAX_NUMBER,
    clip_child_keys,
    clip_child_move,
    clip_child_name,
    clip_labels,
    fallback_session_name,
    session_name_key,
)
from app.database.models import AssessmentSessionRecord, SessionRecord, StudentRecord, utc_now
from app.database.orm import OrmDatabase
from app.domain.actors import PROVENANCE_KEY, provenance_of, provenance_user_id
from app.domain.enums import Workflow
from app.domain.session_filters import SessionListFilter
from app.domain.run_estimates import StepHistory
from app.domain.sessions import SESSION_PAYLOAD_SCHEMA_VERSION, SessionStatus, validate_session_payload

logger = logging.getLogger(__name__)

_ALLOCATION_ATTEMPTS = 60
_ALLOCATION_PREFIX_LIMIT = 200

# Sentinel key stamped onto every session dict on read, holding the row's
# ``updated_at`` at load time. ``write`` uses it as an optimistic-concurrency
# token: a mismatch is refused, not logged over. It is stripped before
# persistence.
LOADED_VERSION_KEY = "_loadedUpdatedAt"

# Keys that map to dedicated columns (or are transient) and therefore must not
# be duplicated into the flexible ``payload`` JSON column.
_NON_PAYLOAD_KEYS = ("id", "name", "status", "parentSessionId", "clipSource", "createdAt", LOADED_VERSION_KEY)


@dataclass
class RenameResult:
    """What one rename changed: the session and every clip child that followed it."""

    session_id: str
    old_name: str | None
    new_name: str
    renamed_children: list[tuple[str, str, str]] = field(default_factory=list)  # (id, old, new)


@dataclass
class SessionEntry:
    session: dict[str, Any]
    absolute_path: Path | None = None


def _version_token(updated_at: datetime | None) -> str | None:
    # Normalise to naive UTC so an in-memory ``utc_now()`` (tz-aware) and a value
    # round-tripped through the DB (naive on SQLite) yield the SAME token —
    # otherwise every write would look like a version mismatch.
    if updated_at is None:
        return None
    dt = updated_at
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat(timespec="microseconds")


def _next_updated_at(previous: datetime | None) -> datetime:
    """The ``updated_at`` a write stamps: now, and strictly after ``previous``.

    ``updated_at`` is the row's concurrency token, so it must move on every
    write. A clock coarser than the gap between two writes (CPython 3.12 on
    Windows ticks every 15.6 ms) would otherwise stamp both with one instant,
    and a writer holding the token from before the first would still match.
    One microsecond is the token's own resolution (``_version_token``) and the
    column's on both backends. SQLite hands the stored value back naive; it is
    UTC.
    """
    now = utc_now()
    if previous is None:
        return now
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    return max(now, previous + timedelta(microseconds=1))


_LIKE_ESCAPE = "\\"


def _contains_pattern(term: str) -> str:
    """``term`` as a LIKE "contains" pattern with its own wildcards neutralised,
    so a search for ``50%`` or ``a_b`` matches those characters literally."""
    escaped = term.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2).replace("%", _LIKE_ESCAPE + "%").replace("_", _LIKE_ESCAPE + "_")
    return f"%{escaped}%"


def _filter_clauses(filters: SessionListFilter) -> list[Any]:
    """The ``WHERE`` terms for the list filters; they combine with AND.

    The name search is a scan (no index can serve a leading wildcard) over
    ``name_key``, folded by Python like the term: ``lower()`` in SQL folds only
    ASCII on SQLite and on a PostgreSQL database with the C locale.
    """
    clauses: list[Any] = []
    if filters.search:
        clauses.append(SessionRecord.name_key.like(_contains_pattern(filters.search), escape=_LIKE_ESCAPE))
    if filters.statuses:
        clauses.append(SessionRecord.status.in_(filters.statuses))
    if filters.created_by:
        clauses.append(SessionRecord.created_by == filters.created_by)
    if filters.workflow is Workflow.LONG:
        clauses.append(SessionRecord.payload["workflow"].as_string() == Workflow.LONG.value)
    elif filters.workflow is Workflow.STANDARD:
        # A session recorded before `workflow` existed is a standard one, as
        # everywhere else (`_task_type_for` treats anything not long that way).
        workflow = SessionRecord.payload["workflow"].as_string()
        clauses.append(or_(workflow.is_(None), workflow != Workflow.LONG.value))
    return clauses


def _optional_int(value: Any) -> int | None:
    """Integer form of :func:`_optional_float`, for JSON-extracted counters."""
    number = _optional_float(value)
    return None if number is None else int(number)


def _optional_float(value: Any) -> float | None:
    """Coerce a JSON-extracted numeric to float, tolerating backend quirks.

    ``as_float`` returns a real number on PostgreSQL, but SQLite hands back the
    raw JSON scalar, which is a string for some driver/version combinations —
    and a NULL either way when the key is absent.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _video_summary(row: Any) -> dict[str, Any]:
    """What the session card shows of the source video: the preparation job's
    state, a poster and whether a playable copy exists.

    A purged video offers nothing to watch, so its media facts, poster and copy
    are all withheld (a stale ``browserPlayable`` must not offer Watch) even
    though files may still be on disk. ``media`` is also ``None`` for a session
    recorded before the prepare_media job existed. URLs are the stored
    ones ``public_session`` serves for these artefacts.
    """
    purged = bool(row.video_purged_at)
    return {
        "media": None
        if purged or row.media_status is None
        else {
            "status": row.media_status,
            "stage": row.media_stage or None,
            "progress": _optional_float(row.media_progress),
            "attempts": _optional_int(row.media_attempts),
            "durationSeconds": _optional_float(row.media_duration),
            "browserPlayable": None if row.media_browser_playable is None else bool(row.media_browser_playable),
            "plan": row.media_plan or None,
            "mimeType": row.media_mime_type or None,
        },
        "posterUrl": None if purged else row.poster_url or None,
        "hasPlayback": not purged and bool(row.playback_url),
    }


def _compact_steps(value: Any) -> dict[str, Any] | None:
    """Status + live progress for every pipeline step, for the list projection.

    Under ``PARALLEL_SCORING`` more than one step can be ``running`` at once
    (the content and communication branches), so the card needs every step's
    own reading — not just the single ``currentStep``/``stepProgress`` pair —
    to gauge them independently. Metadata, error text and every timestamp
    but ``startedAt`` are dropped: the cards have no use for them, and shipping them would turn a
    lightweight list poll back into the megabyte-per-row read this projection
    exists to avoid.

    ``None`` when the session has not recorded a ``pipeline.steps`` object at
    all (a fresh or pre-migration row); ``{}`` when it has one but it is
    empty. Progress is coerced with :func:`_optional_float` for the same
    SQLite-hands-back-a-string reason ``stepProgress`` already needs it.
    """
    if not isinstance(value, dict):
        return None
    compact: dict[str, Any] = {}
    for name, state in value.items():
        if not isinstance(state, dict):
            continue
        compact[str(name)] = {
            "status": state.get("status"),
            "progress": _optional_float(state.get("progress")),
            # When the step began: with its progress, what the card's
            # finish estimate extrapolates from.
            "startedAt": state.get("startedAt") or None,
        }
    return compact


def _record_to_dict(record: SessionRecord) -> dict[str, Any]:
    result = dict(record.payload or {})
    result["id"] = record.id
    result["name"] = record.name
    result["status"] = record.status
    result["parentSessionId"] = record.parent_session_id
    result["clipSource"] = record.clip_source
    result[LOADED_VERSION_KEY] = _version_token(record.updated_at)
    if record.created_at is not None:
        result["createdAt"] = utc_iso(record.created_at)
    return result


def _parse_created_at(session: dict[str, Any]) -> datetime:
    return parse_iso(session.get("createdAt")) or utc_now()


class SessionRepository:
    def __init__(self, database: OrmDatabase, legacy_sessions_dir: Path | None = None) -> None:
        self.database = database
        self.legacy_sessions_dir = legacy_sessions_dir

    async def read(self, session_id: str) -> dict[str, Any]:
        async with self.database.session() as db_session:
            record = await db_session.get(SessionRecord, session_id)
            if record is None:
                raise FileNotFoundError(f"Session not found: {session_id}")
            return _record_to_dict(record)

    async def write(self, session: dict[str, Any], *, allocate_name: Callable[[set[str]], str] | None = None) -> None:
        """Persist ``session`` whole, under the write contract.

        * A row that does not exist yet is created from a dict that was never
          read (no ``_loadedUpdatedAt``) — that is how uploads and clip
          children are born. A *stamped* dict aimed at a missing row was read
          from a row that has since been deleted; it raises
          :class:`SessionDeletedError` instead of bringing the session back.
        * A row that exists is replaced only by a dict that was ``read`` from it
          (it carries ``_loadedUpdatedAt``) **and** whose stamp still matches
          the row. A mismatch means another writer committed in between, and
          the caller's document would erase that change; it raises
          :class:`StaleSessionError` so the caller can re-read and re-apply
          (see :meth:`SessionService.update`).
        * A dict with no stamp aimed at an existing row is refused outright:
          it was built by hand or is a projection, and storing it would replace
          the payload with whatever keys it happens to carry.
        """
        if allocate_name is None:
            try:
                await self._write_once(session)
            except IntegrityError as error:
                if "name_key" not in str(error.orig):
                    raise
                raise SessionNameConflictError(str(session.get("name") or "")) from error
            return
        known: set[str] = set()
        for _attempt in range(_ALLOCATION_ATTEMPTS):
            try:
                await self._write_once(session, allocate_name=allocate_name, known=known)
                return
            except IntegrityError as error:
                if "name_key" not in str(error.orig):
                    raise
                # Another writer took the name between our check and insert;
                # remember it so the next allocation moves past it.
                known.add(session_name_key(session.get("name")))
        raise SessionNameConflictError(str(session.get("name") or ""))

    async def _write_once(
        self,
        session: dict[str, Any],
        *,
        allocate_name: Callable[[set[str]], str] | None = None,
        known: set[str] | None = None,
    ) -> None:
        session_id = str(session["id"])
        loaded_version = session.get(LOADED_VERSION_KEY)
        payload = {k: v for k, v in session.items() if k not in _NON_PAYLOAD_KEYS}
        async with self.database.transaction() as db_session:
            if allocate_name is not None:
                if self.database.engine.dialect.name == "sqlite":
                    # A read-then-write on SQLite must hold the write lock
                    # first or the write can fail with BUSY_SNAPSHOT.
                    await self.database.ensure_write_locked(db_session)
                session["name"] = await self._allocate(db_session, session, allocate_name, known or set())
            existing = await db_session.get(SessionRecord, session_id)
            if existing is None and loaded_version is not None:
                raise SessionDeletedError(session_id)
            if existing is not None:
                if loaded_version is None:
                    raise SessionWriteContractError(session_id)
                current_version = _version_token(existing.updated_at)
                if current_version is not None and current_version != loaded_version:
                    raise StaleSessionError(
                        session_id,
                        loaded_version=str(loaded_version),
                        current_version=current_version,
                    )
            validate_session_payload(session)
            now = _next_updated_at(existing.updated_at if existing is not None else None)
            payload["schemaVersion"] = SESSION_PAYLOAD_SCHEMA_VERSION
            values = dict(
                name=session.get("name"),
                name_key=session_name_key(session.get("name")) or None,
                status=str(session.get("status") or (existing.status if existing is not None else SessionStatus.UPLOADED)),
                parent_session_id=session.get("parentSessionId"),
                clip_source=session.get("clipSource"),
                created_by=provenance_user_id(session),
                payload=payload,
                updated_at=now,
            )
            if existing is None:
                record = SessionRecord(id=session_id, created_at=_parse_created_at(session), **values)
                db_session.add(record)
            else:
                result = await db_session.execute(
                    update(SessionRecord)
                    .where(SessionRecord.id == session_id, SessionRecord.updated_at == existing.updated_at)
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount != 1:
                    raise StaleSessionError(
                        session_id, loaded_version=str(loaded_version), current_version="concurrent write",
                    )

        # Re-stamp the in-memory dict to the version just persisted, so the
        # read-once-write-many pattern (one caller marking several steps on one
        # object, with no other writer in between) keeps passing the check. A
        # genuinely stale writer holds a different dict whose stamp won't match.
        session["schemaVersion"] = SESSION_PAYLOAD_SCHEMA_VERSION
        session[LOADED_VERSION_KEY] = _version_token(now)

    async def read_all(self) -> list[SessionEntry]:
        async with self.database.session() as db_session:
            result = await db_session.execute(
                select(SessionRecord).order_by(SessionRecord.created_at.desc())
            )
            return [SessionEntry(session=_record_to_dict(r)) for r in result.scalars().all()]

    async def count_in_statuses(self, statuses: frozenset[str]) -> int:
        async with self.database.session() as db_session:
            count = await db_session.scalar(
                select(func.count()).select_from(SessionRecord).where(SessionRecord.status.in_(sorted(statuses)))
            )
            return int(count or 0)

    async def name_keys(self, *, exclude_id: str | None = None) -> set[str]:
        statement = select(SessionRecord.name_key).where(SessionRecord.name_key.is_not(None))
        if exclude_id is not None:
            statement = statement.where(SessionRecord.id != exclude_id)
        async with self.database.session() as db_session:
            result = await db_session.execute(statement)
            return set(result.scalars())

    async def _allocate(
        self,
        db_session: AsyncSession,
        session: dict[str, Any],
        allocate_name: Callable[[set[str]], str],
        known: set[str],
    ) -> str:
        """Pick a free name by asking the database only about the keys in play.

        Keys sharing the preferred name's prefix are fetched in one bounded
        query (they hold any " 2", " 3" ... variants); each chosen candidate
        is then confirmed by an exact lookup, so a random or fallback name is
        checked too. The unique index remains the final arbiter.
        """
        used = set(known)
        prefix = session_name_key(session.get("name"))
        if prefix:
            escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = await db_session.execute(
                select(SessionRecord.name_key)
                .where(SessionRecord.name_key.like(f"{escaped}%", escape="\\"))
                .limit(_ALLOCATION_PREFIX_LIMIT)
            )
            used.update(key for key in rows.scalars() if key)
        for _ in range(_ALLOCATION_ATTEMPTS):
            name = allocate_name(used)
            key = session_name_key(name)
            taken = await db_session.scalar(select(SessionRecord.id).where(SessionRecord.name_key == key))
            if taken is None or taken == str(session["id"]):
                return name
            used.add(key)
        raise SessionNameConflictError(str(session.get("name") or ""))

    async def rename(self, session_id: str, name: str) -> RenameResult:
        """Rename a session and every live copy of its name, atomically.

        One unit of work: the row, the auto-named clip children (a child named
        by hand is left alone), the ``assessment_sessions`` snapshots and the
        derived ``students.display_name``. Any collision rolls all of it back and
        raises :class:`SessionNameConflictError` naming the colliding name.
        """
        async with self.locked_family(session_id) as (db, row, children):
            if row is None:
                raise SessionNotFoundError(session_id)
            old_name = row.name
            result = RenameResult(session_id=session_id, old_name=old_name, new_name=name)
            if old_name == name:
                return result
            source = row.clip_source
            if source:
                source = {**source, AUTO_LABEL_KEY: await self._automatic_label(db, row, name)}

            async def rename_row() -> None:
                await self._apply_name_change(db, session_id, old_name, name, source)

            if old_name:
                result.renamed_children = await self._rename_children(
                    db, children, old_name, name, row.clips, before=rename_row,
                )
            else:
                await rename_row()
            return result

    @asynccontextmanager
    async def locked_family(self, session_id: str) -> AsyncIterator[tuple[AsyncSession, Any, list[Any]]]:
        """One unit of work holding a recording's row and then its children's.

        Everything that names a clip child goes through here, so two of them on
        one recording queue up, and each reads what the one before stored. The
        rows are locked, always in this order, before the first UPDATE: that one
        also takes the change counter, which a pipeline storing a child's marks
        waits for while it holds the child's row. FOR UPDATE, not the weaker
        lock: ``name_key`` is a unique key, so its UPDATE needs the full one.
        """
        async with self.database.unit_of_work() as db:
            await self.database.ensure_write_locked(db)
            row = (await db.execute(
                select(
                    SessionRecord.name, SessionRecord.parent_session_id, SessionRecord.clip_source,
                    SessionRecord.payload["outputs", "videoClips"].as_json().label("clips"),
                ).where(SessionRecord.id == session_id).with_for_update()
            )).one_or_none()
            children = (await db.execute(
                select(SessionRecord.id, SessionRecord.name, SessionRecord.clip_source)
                .where(SessionRecord.parent_session_id == session_id)
                .order_by(SessionRecord.id).with_for_update()
            )).all()
            yield db, row, list(children)

    @staticmethod
    async def _automatic_label(db: AsyncSession, child: Any, name: str) -> str | None:
        """The clip's label when ``name`` is one the child could be given anyway,
        plain or numbered: typing that hands the name back. Any other name is
        the user's, a number that spells another clip's label included."""
        recording = (await db.execute(
            select(
                SessionRecord.name, SessionRecord.payload["outputs", "videoClips"].as_json().label("clips"),
            ).where(SessionRecord.id == child.parent_session_id)
        )).one_or_none()
        label = clip_labels(recording.clips).get(str(child.clip_source.get("clipId"))) if recording else None
        if not label:
            return None
        plain, *numbered = (clip_child_name(recording.name, label, n) for n in range(1, SESSION_NAME_MAX_NUMBER + 1))
        taken = clip_child_keys(recording.name, recording.clips)
        return label if name == plain or (name in numbered and session_name_key(name) not in taken) else None

    async def _rename_children(
        self, db: AsyncSession, children: list[Any], old_name: str, name: str, clips: Any, *,
        old_label: str | None = None, before: Callable[[], Awaitable[None]] | None = None,
    ) -> list[tuple[str, str, str]]:
        """Give each auto-named child the first of its new names that is free.

        All of them let go of the old names first (``before`` then renames the
        recording), so none is refused a name its sibling, or the recording, is
        about to leave or take. Those with one name to take go first, then by the
        number they had, so two clips with the same label keep their order.
        """
        labels, reserved = clip_labels(clips), clip_child_keys(name, clips)
        moves = []
        for child in children:
            move = clip_child_move(child.name, old_name, name, child.clip_source or {}, labels, old_label)
            if move is not None:
                moves.append((child, move))
        if moves:
            await db.execute(
                update(SessionRecord).where(SessionRecord.id.in_([child.id for child, _move in moves]))
                .values(name_key=None).execution_options(synchronize_session=False)
            )
        if before is not None:
            await before()
        renamed: list[tuple[str, str, str]] = []
        for child, move in sorted(moves, key=lambda item: (len(item[1].names), item[1].number)):
            keys = [session_name_key(new) for new in move.names]
            taken = set((await db.scalars(select(SessionRecord.name_key).where(SessionRecord.name_key.in_(keys)))).all())
            # A number must not spell the name another clip gives its own child.
            taken |= reserved - {keys[0]}
            new = next((new for new, key in zip(move.names, keys) if key not in taken), None)
            source = child.clip_source
            if new is None and move.label is not None and len(move.names) > 1:
                # Every number is taken: the id still tells it apart under its own label.
                new = clip_child_name(name, f"{move.label} ({child.id[:8]})")
            if source and move.label is not None:
                source = {**source, AUTO_LABEL_KEY: move.label}
            # Its only name is taken: the unique index refuses it by name.
            new = new or move.names[0]
            await self._apply_name_change(db, child.id, child.name, new, source)
            if new != child.name:
                renamed.append((child.id, child.name or "", new))
        return renamed

    async def rename_clip_children(self, parent_session_id: str, old_label: str) -> list[tuple[str, str, str]]:
        """Give the recording's auto-named clip children the names their clips'
        stored labels make, numbered when one is taken.

        ``old_label`` is what a clip was called until now, for the children of an
        earlier version, which do not record theirs. Losing a name to a concurrent writer raises
        :class:`SessionNameConflictError` and changes nothing.
        """
        async with self.locked_family(parent_session_id) as (db, parent, children):
            if parent is None or not parent.name:
                return []
            return await self._rename_children(
                db, children, parent.name, parent.name, parent.clips, old_label=old_label,
            )

    @staticmethod
    async def _locked_updated_at(db: AsyncSession, session_id: str) -> datetime | None:
        """The row's current token, row-locked on PostgreSQL (SQLite callers
        hold the write lock already), so the next one is computed from it."""
        return await db.scalar(
            select(SessionRecord.updated_at).where(SessionRecord.id == session_id).with_for_update(key_share=True)
        )

    @staticmethod
    async def _apply_name_change(
        db: AsyncSession, session_id: str, old: str | None, new: str, clip_source: dict[str, Any] | None = None,
    ) -> None:
        """Every copy of one session's name, inside the caller's transaction.

        The row (name, key, ``updated_at`` so a stale whole-document writer
        retries), its assessment snapshot, and the student whose display name
        was derived from the old name (an explicit ``studentName`` differs
        from it and is never overwritten). ``clip_source`` is stored as given.
        """
        previous = await SessionRepository._locked_updated_at(db, session_id)
        now = _next_updated_at(previous)
        try:
            result = await db.execute(
                update(SessionRecord)
                .where(SessionRecord.id == session_id, SessionRecord.updated_at == previous)
                .values(name=new, name_key=session_name_key(new) or None, clip_source=clip_source, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            await db.flush()
        except IntegrityError as error:
            if "name_key" not in str(error.orig):
                raise
            raise SessionNameConflictError(new) from error
        if previous is not None and result.rowcount != 1:
            raise StaleSessionError(session_id, loaded_version=str(_version_token(previous)), current_version="concurrent write")
        await db.execute(
            update(AssessmentSessionRecord)
            .where(AssessmentSessionRecord.id == session_id)
            .values(session_name=new, updated_at=now)
        )
        if old:
            await db.execute(
                update(StudentRecord)
                .where(StudentRecord.external_id == session_id, StudentRecord.display_name == old)
                .values(display_name=new, updated_at=now)
            )

    async def read_name_entries(self) -> list[SessionEntry]:
        async with self.database.session() as db_session:
            rows = await db_session.execute(select(
                SessionRecord.id, SessionRecord.name, SessionRecord.created_at,
                SessionRecord.payload["files", "video", "originalName"].as_string().label("video_name"),
            ))
            return [
                SessionEntry(session={
                    "id": row.id, "name": row.name, "createdAt": row.created_at.isoformat(),
                    "files": {"video": {"originalName": row.video_name}},
                })
                for row in rows
            ]

    async def update_name(self, session_id: str, expected: str | None, name: str) -> bool:
        try:
            async with self.database.transaction() as db_session:
                await self.database.ensure_write_locked(db_session)
                previous = await self._locked_updated_at(db_session, session_id)
                if previous is None:
                    return False
                result = await db_session.execute(
                    update(SessionRecord)
                    .where(
                        SessionRecord.id == session_id,
                        SessionRecord.name == expected,
                        SessionRecord.updated_at == previous,
                    )
                    .values(name=name, name_key=session_name_key(name) or None, updated_at=_next_updated_at(previous))
                    .execution_options(synchronize_session=False)
                )
                return result.rowcount == 1
        except IntegrityError:
            return False

    async def child_summaries(self, parent_session_id: str) -> list[SessionEntry]:
        payload = SessionRecord.payload
        async with self.database.session() as db_session:
            rows = await db_session.execute(
                select(
                    SessionRecord.id, SessionRecord.name, SessionRecord.status, SessionRecord.clip_source,
                    payload["outputs", "scores", "absolutePath"].as_string().label("scores_path"),
                    payload["outputs", "communicationScores", "absolutePath"].as_string().label("communication_path"),
                ).where(SessionRecord.parent_session_id == parent_session_id)
            )
            return [
                SessionEntry(session={
                    "id": row.id, "name": row.name, "status": row.status, "clipSource": row.clip_source,
                    "outputs": {
                        "scores": {"absolutePath": row.scores_path},
                        "communicationScores": {"absolutePath": row.communication_path},
                    },
                })
                for row in rows
            ]

    async def read_index_projection(
        self, *, limit: int | None = None, after: tuple[datetime, str] | None = None,
        parent_session_id: str | None = None, roots_only: bool = False,
        filters: SessionListFilter | None = None,
    ) -> list[dict[str, Any]]:
        """Read only the fields the session-list cards render.

        ``read_all`` pulls every row's whole ``payload`` document — which embeds
        the complete content/communication/audio-professionalism score payloads —
        and deserialises all of it to produce ten shallow fields. This extracts
        those fields inside the database instead, so a list rebuild transfers
        bytes rather than megabytes.

        ``hasVideoClips`` is answered by probing the first clip's id rather than
        fetching the clip array: presence is all the caller needs.
        """
        payload = SessionRecord.payload
        statement = select(
            SessionRecord.id,
            SessionRecord.name,
            SessionRecord.status,
            SessionRecord.parent_session_id,
            SessionRecord.clip_source,
            SessionRecord.created_at,
            payload["files", "video", "originalName"].as_string().label("video_name"),
            payload["workflow"].as_string().label("workflow"),
            payload["segmentation"].as_string().label("segmentation"),
            payload["pipeline", "currentStep"].as_string().label("current_step"),
            payload["pipeline", "stepProgress"].as_float().label("step_progress"),
            payload["pipeline", "steps"].as_json().label("steps"),
            payload["pipeline", "startedAt"].as_string().label("pipeline_started_at"),
            payload["outputs", "videoClips", 0, "id"].as_string().label("first_clip_id"),
            payload["clipExport", "status"].as_string().label("clip_export_status"),
            payload["clipExport", "completed"].as_float().label("clip_export_completed"),
            payload["clipExport", "total"].as_float().label("clip_export_total"),
            payload["error"].as_string().label("error"),
            payload[PROVENANCE_KEY].as_json().label("created_by"),
            # The video's preparation facts, path by path: the card shows a
            # thumbnail and a duration, and nothing else of `files` is needed.
            payload["files", "video", "purgedAt"].as_string().label("video_purged_at"),
            payload["files", "video", "poster", "url"].as_string().label("poster_url"),
            payload["files", "video", "playback", "url"].as_string().label("playback_url"),
            payload["files", "video", "media", "status"].as_string().label("media_status"),
            payload["files", "video", "media", "stage"].as_string().label("media_stage"),
            payload["files", "video", "media", "progress"].as_float().label("media_progress"),
            payload["files", "video", "media", "attempts"].as_float().label("media_attempts"),
            payload["files", "video", "media", "durationSeconds"].as_float().label("media_duration"),
            payload["files", "video", "media", "browserPlayable"].as_boolean().label("media_browser_playable"),
            payload["files", "video", "media", "plan"].as_string().label("media_plan"),
            payload["files", "video", "media", "mimeType"].as_string().label("media_mime_type"),
        ).order_by(SessionRecord.created_at.desc(), SessionRecord.id.desc())
        if roots_only:
            statement = statement.where(SessionRecord.parent_session_id.is_(None))
        elif parent_session_id is not None:
            statement = statement.where(SessionRecord.parent_session_id == parent_session_id)
        if filters is not None:
            for clause in _filter_clauses(filters):
                statement = statement.where(clause)
        if after is not None:
            created_at, session_id = after
            statement = statement.where(or_(
                SessionRecord.created_at < created_at,
                and_(SessionRecord.created_at == created_at, SessionRecord.id < session_id),
            ))
        if limit is not None:
            statement = statement.limit(limit)

        async with self.database.session() as db_session:
            rows = (await db_session.execute(statement)).all()

        projections: list[dict[str, Any]] = []
        for row in rows:
            created_at = utc_iso(row.created_at) if row.created_at is not None else None
            projections.append(
                {
                    "id": row.id,
                    # A legacy unnamed row is shown under a derived name, never
                    # written back: startup backfill is the only writer.
                    "name": row.name or fallback_session_name({
                        "createdAt": created_at,
                        "files": {"video": {"originalName": row.video_name}},
                    }) or None,
                    "createdAt": created_at,
                    "status": row.status or None,
                    "workflow": row.workflow or None,
                    "segmentation": row.segmentation or None,
                    "parentSessionId": row.parent_session_id or None,
                    "clipSource": row.clip_source or None,
                    "hasVideoClips": row.first_clip_id is not None,
                    "currentStep": row.current_step or None,
                    # Live completion of the current step (0-100), present only
                    # while a step that reports progress is running.
                    "stepProgress": _optional_float(row.step_progress),
                    # Per-step status + progress, so a parallel branch's own
                    # reading survives even while it is not `currentStep`.
                    "steps": _compact_steps(row.steps),
                    "pipelineStartedAt": row.pipeline_started_at or None,
                    # Clip-export progress. Unlike the pipeline the export does
                    # not move session.status, so the list poll needs these to
                    # render its gauge.
                    "clipExportStatus": row.clip_export_status or None,
                    "clipExportCompleted": _optional_int(row.clip_export_completed),
                    "clipExportTotal": _optional_int(row.clip_export_total),
                    # Why a failed session failed. The card is the only place a
                    # user sees a session they cannot open, so the reason has
                    # to travel with the list, not just the full document.
                    "error": row.error or None,
                    # Who created the session, as they were at the time (the
                    # card says "by Dr M"); None for a row that predates this.
                    "createdBy": provenance_of({PROVENANCE_KEY: row.created_by}),
                    **_video_summary(row),
                }
            )
        return projections

    async def read_step_history(self, *, limit: int) -> list[StepHistory]:
        """The ``pipeline.steps`` of the most recently finished sessions, with
        each recording's length, for :func:`typical_step_durations`.

        Path-extracted like the list projection, never the whole payload.
        """
        payload = SessionRecord.payload
        statement = (
            select(
                payload["pipeline", "steps"].as_json().label("steps"),
                payload["files", "video", "media", "durationSeconds"].as_float().label("duration"),
            )
            .where(SessionRecord.status.in_((SessionStatus.COMPLETED.value, SessionStatus.CROPPED.value)))
            .order_by(SessionRecord.updated_at.desc(), SessionRecord.id.desc())
            .limit(limit)
        )
        async with self.database.session() as db_session:
            rows = (await db_session.execute(statement)).all()
        return [StepHistory(steps=row.steps, duration_seconds=_optional_float(row.duration)) for row in rows]

    async def list_child_ids(self, parent_session_id: str) -> list[str]:
        """Ids of every session whose parent is ``parent_session_id`` (clip
        assessment children of a long-video session)."""
        async with self.database.session() as db_session:
            result = await db_session.execute(
                select(SessionRecord.id).where(SessionRecord.parent_session_id == parent_session_id)
            )
            return [str(row) for row in result.scalars().all()]

    async def list_video_retention_candidates(self, cutoff: datetime, *, limit: int = 200) -> list[str]:
        """Ids of top-level sessions created before ``cutoff`` whose footage
        purge is not complete: a stored video (or the parts of an unfinished
        join) is still recorded, or a purge
        was claimed (``purgedAt``) but never marked ``purgeCompletedAt`` — one
        interrupted partway, or one an older build finished without the
        recording's clips — so the next sweep finishes it. Whether the video is in use is not judged
        here; ``SessionMaintenanceService.purge_expired_video`` decides that
        in the write that claims it.

        Only a session with no parent owns the file on disk — a clip
        child's ``files.video`` points at its parent's exported clip, not a
        file it could remove on its own (see
        ``SessionMaintenanceService._delete_artifacts``) — so this never
        names one. Oldest first, so a sweep interrupted partway through a
        large backlog always makes progress on the sessions the policy has
        waited longest for.
        """
        payload = SessionRecord.payload
        statement = (
            select(SessionRecord.id)
            .where(
                SessionRecord.parent_session_id.is_(None),
                SessionRecord.created_at < cutoff,
                or_(
                    payload["files", "video", "absolutePath"].as_string().isnot(None),
                    # Recordings uploaded to be joined whose join never finished.
                    payload["files", "videoParts"].as_string().isnot(None),
                    and_(
                        payload["files", "video", "purgedAt"].as_string().isnot(None),
                        payload["files", "video", "purgeCompletedAt"].as_string().is_(None),
                    ),
                ),
            )
            .order_by(SessionRecord.created_at.asc())
            .limit(limit)
        )
        async with self.database.session() as db_session:
            result = await db_session.execute(statement)
            return [str(row) for row in result.scalars().all()]

    async def find_clip_children(self, parent_session_id: str, clip_id: str) -> list[dict[str, Any]]:
        """Assessment children of one *clip*, newest first.

        A clip is meant to have exactly one child session, and this is what
        makes "find or create" answerable without loading every child's whole
        payload: the parent is an indexed column and the clip id is extracted
        from ``clip_source`` inside the database. More than one row here means
        an older build created duplicates; newest-first ordering makes the most
        recent one the one the UI and the re-run path act on.
        """
        async with self.database.session() as db_session:
            rows = (
                await db_session.execute(
                    select(
                        SessionRecord.id,
                        SessionRecord.status,
                        SessionRecord.created_at,
                        SessionRecord.clip_source,
                    )
                    .where(
                        SessionRecord.parent_session_id == parent_session_id,
                        SessionRecord.clip_source["clipId"].as_string() == str(clip_id),
                    )
                    .order_by(SessionRecord.created_at.desc())
                )
            ).all()
        children: list[dict[str, Any]] = []
        for row in rows:
            children.append(
                {
                    "id": row.id,
                    "status": row.status or None,
                    "createdAt": utc_iso(row.created_at) if row.created_at is not None else None,
                    "clipSource": row.clip_source or None,
                }
            )
        return children

    async def delete(self, session_id: str) -> dict[str, Any] | None:
        """Delete the row; answer the document as it was when deleted (None
        when there was no row). The caller cleans up from this copy, not from
        one it read earlier: an upload's assembly can commit the session's
        files between that read and this delete, and only the document the
        delete removed names them."""
        async with self.database.transaction() as db_session:
            await self.database.ensure_write_locked(db_session)
            record = await db_session.scalar(
                select(SessionRecord).where(SessionRecord.id == session_id).with_for_update()
            )
            if record is None:
                return None
            deleted = _record_to_dict(record)
            await db_session.delete(record)
        return deleted

    async def write_entry(self, entry: SessionEntry) -> None:
        await self.write(entry.session)

    async def migrate_legacy(self) -> int:
        if not self.legacy_sessions_dir or not self.legacy_sessions_dir.exists():
            return 0

        paths = list(self.legacy_sessions_dir.glob("*.json"))
        if not paths:
            return 0

        payloads: list[dict[str, Any]] = await asyncio.to_thread(self._load_legacy_files, paths)
        migrated = 0
        for payload in payloads:
            if not isinstance(payload, dict) or not payload.get("id"):
                continue
            session_id = str(payload["id"])
            async with self.database.session() as db_session:
                existing = await db_session.get(SessionRecord, session_id)
            if existing is not None:
                continue
            await self.write(payload)
            migrated += 1
        return migrated

    @staticmethod
    def _load_legacy_files(paths: list[Path]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for path in paths:
            payload = read_json_file(path)
            if isinstance(payload, dict):
                results.append(payload)
        return results
