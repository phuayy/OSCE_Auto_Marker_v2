from __future__ import annotations

import asyncio
import logging
import random
from typing import Any, Callable

from app.core.artifacts import read_artifact_payload
from app.core.config import Settings
from app.core.exceptions import AppError, StaleSessionError
from app.core.utils import parse_iso
from app.domain.session_names import (
    SESSION_NAME_MAX_NUMBER,
    fallback_session_name,
    normalize_session_name,
    session_name_key,
    validate_session_name,
)
from app.core.versioned_cache import VersionedCache
from app.core.session_cursor import decode_cursor, encode_cursor
from app.domain.actors import PROVENANCE_KEY, provenance_of
from app.domain.constants import SESSION_NAME_ADJECTIVES, SESSION_NAME_NOUNS
from app.domain.run_estimates import HISTORY_LIMIT, typical_step_durations
from app.domain.session_filters import SessionListFilter
from app.domain.sessions import IN_FLIGHT_STATUSES, validate_session_payload
from app.repositories.session_repository import RenameResult, SessionEntry, SessionRepository
from app.services.change_feed_service import ChangeFeedService

logger = logging.getLogger(__name__)

SESSION_INDEX_CACHE_KEY = "session_index"
RUN_ESTIMATES_CACHE_KEY = "run_estimates"
# More runs than an exam day queues; past it the total is a lower bound.
RUN_ESTIMATE_IN_FLIGHT_LIMIT = 500

# A mutation applied to a freshly-read session document. Return ``False`` to
# say "nothing to write" (the document is returned as read); anything else
# commits. Must be synchronous and side-effect free apart from the document:
# it is re-run from scratch when another writer got in first.
SessionMutator = Callable[[dict[str, Any]], Any]

# Asked inside a mutator, on the document about to be written: may it be?
SessionPredicate = Callable[[dict[str, Any]], bool]

# storage ref -> the URL to play it from now, or None when the ref is not one
# the resolver owns.
PlaybackUrlResolver = Callable[[dict[str, Any]], "str | None"]

# How many times ``update`` re-reads and re-applies before giving up. Contention
# on one session is a handful of writers (pipeline, queue, the user), so a
# mutation that still cannot land after this many rounds is a bug, not load.
UPDATE_MAX_ATTEMPTS = 8


class SessionService:
    def __init__(
        self,
        settings: Settings,
        repository: SessionRepository,
        *,
        cache: VersionedCache | None = None,
        changes: ChangeFeedService | None = None,
        playback_url: PlaybackUrlResolver | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        # Turns a committed object's storage ref into the URL the player loads
        # (the storage backend's ``playback_url``). Optional like the cache: a
        # bare service serves whatever URL the document carries.
        self._playback_url = playback_url
        # Both optional so a bare SessionService (tests, scripts) still works —
        # it just rebuilds the index on every call, as it always did.
        self.cache = cache
        self.changes = changes

    async def migrate_legacy_sessions(self) -> int:
        return await self.repository.migrate_legacy()

    async def read(self, session_id: str) -> dict[str, Any]:
        return await self.repository.read(session_id)

    async def write(self, session: dict[str, Any]) -> None:
        """Persist a document that was either just created or ``read`` by this
        caller and not touched by anyone else since. For every other write —
        anything long-lived, anything racing a job — use :meth:`update`."""
        validate_session_payload(session)
        await self.repository.write(session)

    async def update(self, session_id: str, mutate: SessionMutator) -> dict[str, Any]:
        """Read → mutate → write, retried until the write lands on the version it read.

        This is the one way to change a session that another process may also be
        changing. The mutator sees the *current* document, so a rename landing
        while the pipeline marks a step keeps both: the pipeline's mutator is
        replayed on top of the renamed document instead of overwriting it with
        the copy it loaded an hour earlier.

        Returns the document as persisted (stamped), so a caller that keeps a
        working copy can adopt it and stay current.
        """
        last_error: StaleSessionError | None = None
        for attempt in range(1, UPDATE_MAX_ATTEMPTS + 1):
            session = await self.repository.read(session_id)
            if mutate(session) is False:
                return session
            try:
                await self.write(session)
                return session
            except StaleSessionError as error:
                last_error = error
                logger.debug(
                    "Session %s changed under an update (attempt %d/%d); re-applying.",
                    session_id,
                    attempt,
                    UPDATE_MAX_ATTEMPTS,
                )
                # Yield so the writer that beat us can finish its own sequence
                # before we re-read; a hot loop here would just lose again.
                await asyncio.sleep(0)
        assert last_error is not None  # the loop only exits via return or here
        raise AppError("Session is being updated; try again.", status_code=409, retryable=True) from last_error

    async def read_all_entries(self) -> list[SessionEntry]:
        return await self.repository.read_all()

    async def list_child_ids(self, parent_session_id: str) -> list[str]:
        """Ids of the clip-assessment children of a long-video session."""
        return await self.repository.list_child_ids(parent_session_id)

    async def create_named(
        self, session: dict, *,
        numbered_name: Callable[[int], str] | None = None, reserved_keys: set[str] = frozenset(),
    ) -> None:
        """Create ``session`` under its name, or a numbered one when that is
        taken; ``reserved_keys`` are names a number must not spell."""
        validate_session_payload(session)
        preferred_name = str(session.get("name") or "")
        reserved = reserved_keys - {session_name_key(preferred_name)}
        await self.repository.write(
            session,
            allocate_name=lambda used: self.reserve_unique_session_name(used | reserved, preferred_name, numbered_name),
        )

    async def backfill_missing_names(self) -> int:
        """Name every legacy session that has no name. Startup only (API role):
        reads never write. Returns how many rows were named."""
        entries = await self.repository.read_name_entries()
        before = {str(entry.session["id"]): entry.session.get("name") for entry in entries}
        ordered, _used = await self._reconcile_names(entries)
        return sum(1 for entry in ordered if entry.session.get("name") != before[str(entry.session["id"])])

    async def _reconcile_names(self, entries: list[SessionEntry]) -> tuple[list[SessionEntry], set[str]]:
        used_keys: set[str] = set()
        reserved_keys = {session_name_key(entry.session.get("name")) for entry in entries}
        changed: list[tuple[SessionEntry, str | None]] = []
        # Walk oldest-first so an existing (historical) session always keeps its
        # name and a later duplicate is the one that gets suffixed — renaming
        # history out from under the user is far more surprising than adjusting
        # the newcomer.
        ordered = sorted(
            entries,
            key=lambda entry: self._parse_date(entry.session.get("createdAt")),
        )
        for entry in ordered:
            current_name = normalize_session_name(entry.session.get("name"))[: self.settings.session_name_max_length]
            key = session_name_key(current_name)
            if current_name and key not in used_keys:
                used_keys.add(key)
                entry.session["name"] = current_name
                continue
            # Duplicate or missing name: prefer a deterministic, meaningful base
            # (the colliding name itself, the uploaded video's file name, or the
            # creation date) so reserve_unique_session_name suffixes it instead
            # of inventing a random one.
            preferred = current_name or fallback_session_name(entry.session)
            previous_name = entry.session.get("name")
            entry.session["name"] = self.reserve_unique_session_name(used_keys | reserved_keys, preferred)
            used_keys.add(session_name_key(entry.session["name"]))
            changed.append((entry, previous_name))

        await asyncio.gather(
            *(
                self.repository.update_name(str(entry.session["id"]), previous_name, str(entry.session["name"]))
                for entry, previous_name in changed
            )
        )
        ordered.reverse()  # callers expect newest-first
        return ordered, used_keys

    async def list_page(
        self, *, limit: int = 200, cursor: str | None = None,
        parent_session_id: str | None = None, roots_only: bool = False,
        filters: SessionListFilter | None = None,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 200:
            raise ValueError("Session limit must be between 1 and 200.")
        after = decode_cursor(cursor)
        if roots_only and parent_session_id is not None:
            raise ValueError("Root and child session filters cannot be combined.")
        filters = filters or SessionListFilter()
        query = dict(
            limit=limit + 1, after=after, parent_session_id=parent_session_id, roots_only=roots_only, filters=filters,
        )

        async def build() -> dict[str, Any]:
            rows = await self.repository.read_index_projection(**query)
            has_more = len(rows) > limit
            page = rows[:limit]
            return {"sessions": page, "nextCursor": encode_cursor(page[-1]) if has_more else None}

        if self.cache is None or self.changes is None:
            return await build()
        token = await self.changes.token(("sessions",))
        # A repr of the normalised request, not a joined string: a search term
        # may contain any character, and an unfiltered page must never share a
        # key with a filtered one.
        key = repr((limit, after, parent_session_id, roots_only, filters))
        return await self.cache.get_or_build(f"{SESSION_INDEX_CACHE_KEY}:{key}", token, build, tables=("sessions",))

    async def run_estimates(self) -> dict[str, Any]:
        """What the dashboard needs to say when the work in flight will finish.

        ``typical``: each step's usual length here (:func:`typical_step_durations`).
        ``inFlight``: every session in flight, clip children included (the
        dashboard's own list shows recordings only, and a batch of clip runs is
        most of an exam day's queue), oldest first, the order the queue takes
        them. ``workerSlots`` / ``gpuSlots``: how many runs may overlap, and
        how many of them may transcribe at once. Cached on the ``sessions``
        counter like the list pages.
        """

        async def build() -> dict[str, Any]:
            history = await self.repository.read_step_history(limit=HISTORY_LIMIT)
            in_flight = await self.repository.read_index_projection(
                limit=RUN_ESTIMATE_IN_FLIGHT_LIMIT,
                filters=SessionListFilter.parse(statuses=sorted(IN_FLIGHT_STATUSES)),
            )
            in_flight.reverse()
            return {
                "typical": typical_step_durations(history),
                "inFlight": in_flight,
                "workerSlots": max(1, int(self.settings.job_worker_concurrency or 1)),
                "gpuSlots": max(0, int(self.settings.gpu_slots or 0)),
            }

        if self.cache is None or self.changes is None:
            return await build()
        token = await self.changes.token(("sessions",))
        return await self.cache.get_or_build(RUN_ESTIMATES_CACHE_KEY, token, build, tables=("sessions",))

    async def list_sessions(self) -> list[dict[str, Any]]:
        """The session-list projection, served from cache while nothing changed.

        This is the most-polled endpoint in the app, so it must not re-read every
        session payload on each call. The cache is keyed on the ``sessions``
        change counter, which a database trigger bumps — including for writes
        made by the Hatchet worker process — so a hit is always current.
        """
        if self.cache is None or self.changes is None:
            return await self._build_session_index()
        token = await self.changes.token(("sessions",))
        return await self.cache.get_or_build(
            SESSION_INDEX_CACHE_KEY,
            token,
            self._build_session_index,
            # Declaring the dependency lets a committed write to `sessions`
            # evict this entry the moment the database announces it, instead of
            # the staleness only being noticed on the next token comparison.
            tables=("sessions",),
        )

    async def _build_session_index(self) -> list[dict[str, Any]]:
        return await self.repository.read_index_projection()

    async def rename_session(self, session_id: str, next_name: str) -> dict[str, Any]:
        session, _result = await self.rename_session_detailed(session_id, next_name)
        return session

    async def rename_session_detailed(self, session_id: str, next_name: str) -> tuple[dict[str, Any], RenameResult]:
        """Validate, rename atomically (children and snapshots included), read once.

        ``ValueError`` (422) for a blank or control-character name;
        ``SessionNameConflictError`` (409) and ``SessionNotFoundError`` (404)
        come from the repository.
        """
        name = validate_session_name(next_name)
        result = await self.repository.rename(str(session_id), name)
        return await self.read(session_id), result

    def reserve_unique_session_name(
        self, used_keys: set[str], preferred_name: str = "", numbered_name: Callable[[int], str] | None = None,
    ) -> str:
        """``numbered_name(2)``, ``(3)`` ... spell the variants of a name whose end must not be cut."""
        base_preferred = normalize_session_name(preferred_name)[: self.settings.session_name_max_length]
        if base_preferred:
            base_key = session_name_key(base_preferred)
            if base_key not in used_keys:
                used_keys.add(base_key)
                return base_preferred
            for index in range(2, SESSION_NAME_MAX_NUMBER + 1):
                suffix = f" {index}"
                candidate = (
                    numbered_name(index) if numbered_name is not None
                    else f"{base_preferred[:self.settings.session_name_max_length - len(suffix)]}{suffix}"
                )
                key = session_name_key(candidate)
                if key not in used_keys:
                    used_keys.add(key)
                    return candidate

        for _attempt in range(80):
            candidate = self.generate_random_session_name()[: self.settings.session_name_max_length]
            key = session_name_key(candidate)
            if key not in used_keys:
                used_keys.add(key)
                return candidate

        fallback_index = len(used_keys) + 1
        while session_name_key(f"Session {fallback_index}") in used_keys:
            fallback_index += 1
        fallback_name = f"Session {fallback_index}"[: self.settings.session_name_max_length]
        used_keys.add(session_name_key(fallback_name))
        return fallback_name

    @staticmethod
    def generate_random_session_name() -> str:
        return f"{random.choice(SESSION_NAME_ADJECTIVES)} {random.choice(SESSION_NAME_NOUNS)} {random.randint(100, 999)}"

    def video_playback_url(self, video: dict[str, Any]) -> Any:
        """The URL the player should load for a session's source video.

        A signed URL is a read-time capability: it is resolved from the stored
        storage ref on every serve, so one persisted at commit by an earlier
        version (and long expired) is replaced too. A video with no ref (a
        clip child's, pointing at its parent's exported MP4), one the retention
        sweep purged, or a ref the resolver does not own keeps the stored URL.
        A signing failure must not take the whole session read down with it, so
        it also falls back to the stored URL.
        """
        stored = video.get("url")
        storage_ref = video.get("storageRef")
        if self._playback_url is None or video.get("purgedAt") or not isinstance(storage_ref, dict):
            return stored
        try:
            return self._playback_url(storage_ref) or stored
        except Exception:
            logger.warning("Could not resolve a playback URL; serving the stored one.", exc_info=True)
            return stored

    def public_session(self, session: dict[str, Any]) -> dict[str, Any]:
        files = session.get("files") or {}
        outputs = session.get("outputs") or {}
        video = files.get("video") or {}
        case_study = files.get("caseStudy")

        def public_artifact(item: Any, include_url: bool = True) -> dict[str, Any] | None:
            """One stored artefact record as the browser may see it: name, size
            and the /media URL. Never ``absolutePath`` — server paths stay behind
            ``read_artifact_payload``."""
            if not isinstance(item, dict) or not item:
                return None
            payload = {
                "fileName": item.get("fileName"),
                "sizeBytes": item.get("sizeBytes"),
            }
            if include_url:
                payload["url"] = item.get("url")
            return payload

        def output_meta(key: str, include_url: bool = True) -> dict[str, Any] | None:
            return public_artifact(outputs.get(key), include_url)

        def public_panel_artifacts(scores: Any) -> dict[str, Any] | None:
            """Where a panel run's marker sheets and adjudication record are
            served from (``PanelMarking.run`` attaches them to the scores
            output), projected artefact by artefact so no server path leaks.
            ``None`` for a single-model sheet, so the key is always present."""
            panel = scores.get("panelArtifacts") if isinstance(scores, dict) else None
            if not isinstance(panel, dict):
                return None
            markers = panel.get("markers")
            return {
                "markers": {
                    str(key): public_artifact(item)
                    for key, item in (markers.items() if isinstance(markers, dict) else ())
                    if isinstance(item, dict)
                },
                # None on a degraded run: only a record this run wrote is linked.
                "adjudication": public_artifact(panel.get("adjudication")),
            }

        def public_storage_ref(item: dict[str, Any]) -> dict[str, Any] | None:
            storage_ref = item.get("storageRef")
            if not isinstance(storage_ref, dict):
                return None
            provider = storage_ref.get("provider")
            uri = storage_ref.get("uri")
            if provider == "local" and str(uri or "").startswith("file://"):
                uri = None
            return {
                "provider": provider,
                "bucket": storage_ref.get("bucket"),
                "key": storage_ref.get("key"),
                "uri": uri,
                "sizeBytes": storage_ref.get("sizeBytes"),
                "mimeType": storage_ref.get("mimeType"),
                "checksumSha256": storage_ref.get("checksumSha256"),
                "etag": storage_ref.get("etag"),
                "generation": storage_ref.get("generation"),
                "status": storage_ref.get("status"),
                "committedAt": storage_ref.get("committedAt"),
            }

        scores = output_meta("scores")
        if scores is not None:
            # A panel run's per-marker sheets and the adjudication record. Present
            # on every scores output (None for a single-model sheet) so the score
            # tab reads one shape. New payload fields must be whitelisted here or
            # the browser never sees them (see the videoClips "kind" lesson).
            scores["panelArtifacts"] = public_panel_artifacts(outputs.get("scores"))

        clips = outputs.get("videoClips")
        return {
            "id": session.get("id"),
            "name": session.get("name") or fallback_session_name(session) or None,
            "createdAt": session.get("createdAt"),
            "status": session.get("status"),
            "workflow": session.get("workflow"),
            "segmentation": session.get("segmentation") or None,
            # Occupancy rule the person detector ran (or will run) with. New
            # payload fields must be whitelisted here or the browser never sees
            # them (see the videoClips "kind" lesson).
            "segmentationOptions": session.get("segmentationOptions") or None,
            # Region-of-interest the person detector ran (or will run) with.
            # New payload fields must be whitelisted here or the browser
            # never sees them (see the videoClips "kind" lesson).
            "regionFocusOptions": session.get("regionFocusOptions") or None,
            "pipeline": session.get("pipeline"),
            "parentSessionId": session.get("parentSessionId"),
            "clipSource": session.get("clipSource"),
            # Who created it, as they were at the time; None for a session
            # recorded before creators were.
            PROVENANCE_KEY: provenance_of(session),
            # Progress of the durable clip-export job, or None when this session
            # has never been split. Drives the timeline editor's export gauge.
            "clipExport": session.get("clipExport") or None,
            # Which engine produced this session's transcript, and whether it
            # labelled speakers. Recorded per run because the engine is
            # operator-selectable, so two sessions in one list may differ.
            "transcription": session.get("transcription") or None,
            # Transcription-corpus snapshot chosen at upload (or None). New
            # payload fields must be whitelisted here or the browser never sees
            # them (see the videoClips "kind" lesson).
            "corpus": {
                "id": (session.get("corpus") or {}).get("id"),
                "name": (session.get("corpus") or {}).get("name"),
                "terms": (session.get("corpus") or {}).get("terms") or [],
            }
            if session.get("corpus")
            else None,
            # The communication rubric version this session is marked against
            # (None: from before the choice existed; the active one applies).
            "communicationRubric": session.get("communicationRubric") or None,
            "files": {
                "video": {
                    "originalName": video.get("originalName"),
                    "fileName": video.get("fileName"),
                    "url": self.video_playback_url(video),
                    "sizeBytes": video.get("sizeBytes"),
                    "mimeType": video.get("mimeType"),
                    "uploadStatus": video.get("uploadStatus"),
                    "uploadedBytes": video.get("uploadedBytes"),
                    "storageRef": public_storage_ref(video),
                    # Set once the video-retention sweep deletes the file
                    # (session_video_retention_days in core/config.py); the
                    # workspace uses it to explain an empty player instead of
                    # showing "No video loaded" for a recording that is gone
                    # on purpose rather than one that never uploaded.
                    "purgedAt": video.get("purgedAt"),
                    # What the prepare_media job wrote (see
                    # app/services/media_preparation.py): the H.264 copy the
                    # player uses when the browser cannot decode the original,
                    # a poster frame, and the probed facts — the duration lets
                    # the timeline work before any video has loaded.
                    "playback": public_artifact(video.get("playback")),
                    "poster": public_artifact(video.get("poster")),
                    "media": public_media_facts(video.get("media")),
                    # How a video uploaded as several recordings was joined
                    # (app/services/recording_stitching.py): names, sizes,
                    # times and reasons only, so it passes as it is.
                    "stitch": video.get("stitch"),
                },
                "caseStudy": {
                    "originalName": case_study.get("originalName"),
                    "fileName": case_study.get("fileName"),
                    "sizeBytes": case_study.get("sizeBytes"),
                    "mimeType": case_study.get("mimeType"),
                    "uploadStatus": case_study.get("uploadStatus"),
                    "uploadedBytes": case_study.get("uploadedBytes"),
                    "rubricAssetId": case_study.get("rubricAssetId"),
                    "rubricDeduplicated": case_study.get("rubricDeduplicated"),
                    "contentSha256": case_study.get("contentSha256"),
                    # Set when the case study was swapped after upload.
                    "replacedAt": case_study.get("replacedAt"),
                    "storageRef": public_storage_ref(case_study),
                }
                if case_study
                else None,
            },
            "outputs": {
                "audio": output_meta("audio"),
                "transcript": output_meta("transcript"),
                "whisperxJson": output_meta("whisperxJson", include_url=False),
                "subtitle": output_meta("subtitle"),
                "subtitleTrack": output_meta("subtitleTrack"),
                "audioProfessionalism": output_meta("audioProfessionalism"),
                "communicationScores": output_meta("communicationScores"),
                "videoClips": [
                    {
                        "id": clip.get("id"),
                        "label": str(clip.get("label") or ""),
                        "start": float(clip.get("start") or 0),
                        "end": float(clip.get("end") or 0),
                        # session | intermission — drives the greyed manual-crop
                        # segments and keeps intermissions out of export/assessment.
                        "kind": str(clip.get("kind") or "session"),
                        "personCount": clip.get("personCount"),
                        "fileName": clip.get("fileName"),
                        "url": clip.get("url"),
                        "sizeBytes": int(clip.get("sizeBytes") or 0),
                        # A draft has a range but no MP4 yet: the export job has
                        # not reached it. Assessment is refused until it has.
                        "isDraft": bool(clip.get("isDraft")),
                        # Person detection failed and bell sounds placed this
                        # boundary. The reason stays here: it is a raw error.
                        "bellFallback": isinstance(clip.get("source"), dict) and bool(clip["source"].get("fallbackFrom")),
                    }
                    for clip in clips
                ]
                if isinstance(clips, list)
                else None,
                "scores": scores,
            },
            "error": session.get("error") or None,
        }

    async def read_output_payload(self, session: dict[str, Any], output_key: str) -> dict[str, Any]:
        output = (session.get("outputs") or {}).get(output_key) or {}
        return await read_artifact_payload(output)

    @staticmethod
    def _parse_date(value: Any) -> float:
        parsed = parse_iso(value)
        return parsed.timestamp() if parsed else 0.0


# The keys of ``files.video.media`` a browser may see: facts about the file and
# the preparation job's status. Named rather than copied, like the rest of
# ``public_session``, so a field added to the record later is not published by
# accident.
PUBLIC_MEDIA_FACT_KEYS = (
    "status",
    "error",
    "durationSeconds",
    "width",
    "height",
    "videoCodec",
    "audioCodec",
    "container",
    "mimeType",
    "browserPlayable",
    "plan",
    "stage",
    "progress",
    "attempts",
    "updatedAt",
)


def public_media_facts(media: Any) -> dict[str, Any] | None:
    if not isinstance(media, dict):
        return None
    return {key: media.get(key) for key in PUBLIC_MEDIA_FACT_KEYS}
