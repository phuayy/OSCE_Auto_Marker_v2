"""A session's case study (the content-marking rubric PDF): its file record,
what a clip child inherits of it, and when it may still be swapped.

Pure: no I/O. The upload that first commits the PDF and the swap that replaces
it both write ``files.caseStudy`` through :func:`case_study_file_meta`, so the
record has one shape however it got there; the clip path copies it through
:func:`case_study_for_child`; and :func:`ensure_case_study_replaceable` is the
one statement of when a replacement is allowed (the service pre-checks with it
and the session-write mutator re-checks the fresh row with it).
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError
from app.domain.enums import OutputKey
from app.domain.sessions import IN_FLIGHT_STATUSES


def committed_file_meta(
    *, original_name: str | None, safe_name: str | None, storage_ref: dict[str, Any]
) -> dict[str, Any]:
    """The ``files.<kind>`` record of one committed source object.

    No playback URL: for a signed one that would be a string with an expiry,
    persisted. ``SessionService.public_session`` resolves it from the storage
    ref each time the session is served.
    """
    return {
        "originalName": original_name,
        "fileName": safe_name,
        "absolutePath": storage_ref.get("localPath"),
        "sizeBytes": storage_ref.get("sizeBytes"),
        "mimeType": storage_ref.get("mimeType"),
        "storageRef": storage_ref,
    }


def case_study_file_meta(
    *,
    original_name: str | None,
    safe_name: str | None,
    storage_ref: dict[str, Any],
    rubric_asset: dict[str, Any] | None,
    rubric_deduplicated: bool = False,
) -> dict[str, Any]:
    """``files.caseStudy``: the committed object plus the rubric asset it is."""
    meta = committed_file_meta(original_name=original_name, safe_name=safe_name, storage_ref=storage_ref)
    if rubric_asset:
        meta["rubricAssetId"] = rubric_asset["id"]
        meta["rubricDeduplicated"] = rubric_deduplicated
        meta["contentSha256"] = rubric_asset["contentSha256"]
        if rubric_asset.get("publicUrl"):
            meta["url"] = rubric_asset["publicUrl"]
    return meta


def case_study_for_child(parent_case_study: dict[str, Any]) -> dict[str, Any]:
    """The case-study record a clip child carries: the parent's file, by value.

    Taken when the child is created and again whenever a finished child is
    re-assessed, so a swap on the recording reaches every clip assessed after
    it. No ``storageRef``: the child never owns, nor deletes, the object.
    """
    return {
        "originalName": parent_case_study.get("originalName"),
        "fileName": parent_case_study.get("fileName"),
        "absolutePath": parent_case_study.get("absolutePath"),
        "sizeBytes": parent_case_study.get("sizeBytes"),
        "mimeType": parent_case_study.get("mimeType"),
        "rubricAssetId": parent_case_study.get("rubricAssetId"),
        "rubricDeduplicated": parent_case_study.get("rubricDeduplicated"),
        "contentSha256": parent_case_study.get("contentSha256"),
    }


def ensure_case_study_replaceable(session: dict[str, Any]) -> None:
    """Refuse (409) a swap that would leave marks resting on another rubric.

    A clip child takes its case study from its recording; a run in flight is
    reading the file; and a sheet already written was made against the current
    one, so replacing it would make the record say otherwise.
    """
    if session.get("parentSessionId"):
        raise AppError("Change the case study on the recording it was cut from.", status_code=409)
    if str(session.get("status") or "").lower() in IN_FLIGHT_STATUSES:
        raise AppError("This session is being processed; wait for it to finish.", status_code=409)
    if (session.get("outputs") or {}).get(OutputKey.SCORES):
        raise AppError(
            "This session has already been marked; its marks were made against the current case study.",
            status_code=409,
        )
