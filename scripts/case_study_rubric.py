"""Extract a case-study PDF's embedded rubric once, then reuse it.

Every content marker and the panel adjudicator need the same three things from
the same PDF: the clinical context text, the rubric section, and the criteria
parsed out of it. Each one used to derive them itself, so a panel of N markers
paid N+1 pypdf extractions of the same file — and a long recording, where every
exported clip becomes a child session scored against the *same* case study,
multiplied that again by the number of clips.

The deterministic derivation is a pure function of the PDF's bytes, so it is
cached by a digest of those bytes: different bytes, different key.
``EXTRACTOR_VERSION`` covers the other input of that parse — this package's own
logic — and must be bumped whenever ``rubric_section`` or
``extract_rubric_criteria_from_case_study_rubric`` changes what they return for
unchanged bytes.

An LLM-produced entry has more inputs than the bytes: the extraction prompt and
its validator (``RUBRIC_EXTRACTION_PROMPT_VERSION``) and whether the operator
still allows the fallback at all. ``_read_entry`` therefore judges such an entry
against both, so bumping the prompt version, or switching the fallback off
because an extraction was wrong, retires it instead of marking every later
session against it forever. The *model* is deliberately not an input: keying by
model would give two sessions of one case study different criteria, so it is
recorded as provenance only.

Concurrency matters here because the markers of a panel start at the same
moment and would otherwise all miss a cold cache together. One process takes an
exclusive lock and extracts; the others wait for its result and adopt it. The
lock is the operating system's (``_try_lock``), so it is held exactly as long as
its holder lives: a slow holder keeps it, a killed one drops it at once, and no
clock is compared. An extraction made without the lock (the wait ran out, the
lock file cannot be opened) still goes through ``_publish``, where the first
entry wins and every later extractor returns that one instead of its own.

Every failure mode falls back to extracting in-process, so the cache can make a
run faster but never makes one fail: no cache directory, an unwritable one, a
corrupt entry and a lock holder that dies all end in the same plain extraction
the scripts did before this module existed.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from content_marking import (
    extract_rubric_criteria_from_case_study_rubric,
    read_file_as_context_text,
)
import rubric_llm_fallback
import llm_bootstrap  # noqa: F401  (puts fastapi_backend on sys.path)
from app.core.utils import atomic_replace
from rubric_section import (
    diagnose_missing_rubric_section,
    has_extractable_text,
    locate_phrase,
    split_case_study_context_and_rubric,
)
from env_loader import load_env_file
from scorer_env_allowlist import LLM_SCORER_ENV_ALLOWLIST
from scorer_inputs import optional_directory, required_file, run_main


# Bump when the extraction above starts producing different output for the same
# bytes. Entries written by an older version are simply never looked up again.
EXTRACTOR_VERSION = "case-study-rubric-v3"

CACHE_SCHEMA = "case-study-rubric-cache-v1"

# A rubric with fewer criteria than this is a failed extraction, not a short
# rubric: the marker cannot produce a usable sheet from it.
MIN_RUBRIC_CRITERIA = 2

# Windows refuses to replace an entry another program has open (a backup, a virus
# scanner). Nine attempts wait about 13 s in all.
_REPLACE_ATTEMPTS = 9

# How long to wait for another process's publish: longer than its attempts above.
_PUBLISH_WAIT_SECONDS = 30.0

_LOCK_POLL_SECONDS = 0.05

_READ_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class CaseStudyRubric:
    """The rubric a marker needs, and where it came from.

    ``source`` is for logging only — ``"extracted"`` when this process parsed
    the PDF, ``"cache"`` when it adopted another run's parse.
    """

    context_text: str
    rubric_section_text: str
    criteria: list[dict[str, Any]]
    digest: str
    source: str
    # Provenance: ``{"method": "deterministic"}`` or the LLM block from
    # ``LlmRubricExtraction.provenance``. Cached with the entry.
    extraction: dict[str, Any] = field(default_factory=rubric_llm_fallback.deterministic_provenance)

    @property
    def method(self) -> str:
        return str((self.extraction or {}).get("method") or "deterministic")


def load_case_study_rubric(
    case_study_path: Path,
    *,
    cache_dir: Path | None = None,
    min_criteria: int = MIN_RUBRIC_CRITERIA,
    allow_llm_fallback: bool = True,
) -> CaseStudyRubric:
    """The parsed rubric for ``case_study_path``, from cache when possible.

    ``cache_dir`` is handed over by the caller (the API passes
    ``--rubric-cache``); with none, this is exactly the inline extraction the
    scorers did before, so running a scorer by hand needs no extra setup.

    ``allow_llm_fallback=False`` is for a reader that must adopt the rubric the
    markers used (the panel adjudicator): it takes their cache entry or the
    deterministic parse, and never runs an extraction of its own.
    """
    case_study_path = Path(case_study_path)
    digest = file_digest(case_study_path)

    def extract() -> CaseStudyRubric:
        return _extract(
            case_study_path,
            digest=digest,
            min_criteria=min_criteria,
            allow_llm_fallback=allow_llm_fallback,
        )

    if cache_dir is None:
        return extract()

    cache_path = entry_path(cache_dir, digest)
    cached = _read_entry(cache_path, digest=digest, min_criteria=min_criteria)
    if cached is not None:
        return cached

    lock = _open_lock(cache_path.with_suffix(".lock"))
    if lock is not None:
        try:
            # Another process may be extracting this exact PDF: its result is
            # ours too, because markers routed to different models would each
            # extract a different criteria list and fail the panel's alignment
            # check. The wait covers every model call one extraction can make.
            # When the holder ends without an entry, whoever gets the lock next
            # extracts, so extractions stay one at a time.
            deadline = time.monotonic() + rubric_llm_fallback.extraction_budget_seconds()
            while not _try_lock(lock) and time.monotonic() < deadline:
                cached = _read_entry(cache_path, digest=digest, min_criteria=min_criteria)
                if cached is not None:
                    return cached
                time.sleep(_LOCK_POLL_SECONDS)
            # Look again: the holder may have published and released since the
            # last read, and a free lock then means "finished".
            cached = _read_entry(cache_path, digest=digest, min_criteria=min_criteria)
            if cached is not None:
                return cached
            return _publish(cache_path, extract(), min_criteria=min_criteria)
        finally:
            os.close(lock)

    return _publish(cache_path, extract(), min_criteria=min_criteria)


def file_digest(path: Path) -> str:
    """SHA-256 of the file's bytes, streamed so a large PDF is not held in memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_READ_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def entry_path(cache_dir: Path, digest: str) -> Path:
    return Path(cache_dir) / f"{EXTRACTOR_VERSION}-{digest}.json"


# --- extraction --------------------------------------------------------------


def _extract(
    case_study_path: Path, *, digest: str, min_criteria: int, allow_llm_fallback: bool = True
) -> CaseStudyRubric:
    full_text = read_file_as_context_text(case_study_path)
    context_text, rubric_section_text = split_case_study_context_and_rubric(full_text)
    if not rubric_section_text:
        deterministic_error = diagnose_missing_rubric_section(full_text)
    else:
        criteria = extract_rubric_criteria_from_case_study_rubric(rubric_section_text)
        if len(criteria) >= min_criteria:
            return CaseStudyRubric(
                # The caller clips these to its own prompt budget. The cache stores
                # them whole so it does not depend on any one prompt's limits.
                context_text=context_text or full_text,
                rubric_section_text=rubric_section_text,
                criteria=criteria,
                digest=digest,
                source="extracted",
                extraction=rubric_llm_fallback.deterministic_provenance(),
            )
        deterministic_error = (
            "Could not extract enough rubric criteria from case-study PDF rubric section. "
            f"Found {len(criteria)} criteria."
        )

    if not allow_llm_fallback or not has_extractable_text(full_text):
        # A scanned PDF has nothing for a model to read either.
        raise ValueError(deterministic_error)
    return _extract_with_llm(
        full_text,
        digest=digest,
        min_criteria=min_criteria,
        deterministic_error=deterministic_error,
    )


def _extract_with_llm(
    full_text: str, *, digest: str, min_criteria: int, deterministic_error: str
) -> CaseStudyRubric:
    try:
        llm = rubric_llm_fallback.extract_rubric_with_llm("content", full_text)
    except rubric_llm_fallback.RubricLlmFallbackUnavailable:
        # Off, or no model: behave exactly as if the fallback did not exist.
        raise ValueError(deterministic_error) from None
    except rubric_llm_fallback.RubricLlmFallbackFailed as error:
        raise ValueError(
            f"{deterministic_error} LLM fallback extraction also failed: {error}"
        ) from error

    criteria = [
        {"label": str(item["label"]), "is_critical": bool(item.get("is_critical", False))}
        for item in llm.payload.get("criteria", [])
    ]
    if len(criteria) < min_criteria:
        raise ValueError(
            f"{deterministic_error} LLM fallback extraction also failed: "
            f"it returned {len(criteria)} criteria."
        )
    return CaseStudyRubric(
        context_text=_context_before_quote(full_text, llm.payload.get("rubric_start_quote")),
        rubric_section_text=render_criteria_section(criteria),
        criteria=criteria,
        digest=digest,
        source="extracted",
        extraction=llm.provenance(deterministic_error=deterministic_error),
    )


def rubric_source_anchor(method: str | None) -> str:
    """The fragment a score sheet's ``rubric_source`` points at: the PDF's own
    rubric section, or the criteria the LLM fallback extracted from it."""
    return "#llm-extracted-rubric" if method == "llm" else "#rubric-section"


def render_criteria_section(criteria: list[dict[str, Any]]) -> str:
    """The marker prompt's rubric text for LLM-extracted criteria: a numbered
    list that is, by construction, consistent with the criteria themselves."""
    return "\n".join(
        f"{index}. {item['label']}" + (" [CRITICAL CRITERIA]" if item.get("is_critical") else "")
        for index, item in enumerate(criteria, start=1)
    )


def _context_before_quote(full_text: str, quote: Any) -> str:
    """Text before where the rubric starts; the whole text when the quote is
    absent or cannot be located (case and whitespace insensitive)."""
    start = locate_phrase(full_text, str(quote or ""))
    if start is None:
        return full_text
    return full_text[:start].strip() or full_text


# --- cache entries -----------------------------------------------------------


def _read_entry(cache_path: Path, *, digest: str, min_criteria: int) -> CaseStudyRubric | None:
    """A usable entry, or ``None``. Anything unreadable or malformed is ignored
    rather than raised: the caller can always extract instead, and a cache must
    not be a way for a run to fail."""
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # ValueError: not JSON, or not even text
        return None

    if not isinstance(payload, dict):
        return None
    if payload.get("schema") != CACHE_SCHEMA or payload.get("extractorVersion") != EXTRACTOR_VERSION:
        return None
    if payload.get("digest") != digest:
        return None

    criteria = payload.get("criteria")
    rubric_section_text = payload.get("rubricSectionText")
    context_text = payload.get("contextText")
    if not isinstance(criteria, list) or len(criteria) < min_criteria:
        return None
    if not isinstance(rubric_section_text, str) or not rubric_section_text:
        return None
    if not isinstance(context_text, str):
        return None
    if not all(isinstance(item, dict) and isinstance(item.get("label"), str) for item in criteria):
        return None

    # Entries written before provenance existed are deterministic parses (the
    # LLM fallback did not exist), so they stay valid under the same
    # EXTRACTOR_VERSION. A present-but-malformed field is distrusted rather than
    # defaulted: it would otherwise let an unlabelled LLM guess pass as a
    # deterministic parse, so the entry is unusable and gets re-extracted.
    if "extraction" in payload:
        extraction = payload["extraction"]
        if not isinstance(extraction, dict) or not isinstance(extraction.get("method"), str):
            return None
        if extraction["method"] != "deterministic" and not _llm_entry_is_current(extraction):
            return None
    else:
        extraction = rubric_llm_fallback.deterministic_provenance()

    return CaseStudyRubric(
        context_text=context_text,
        rubric_section_text=rubric_section_text,
        criteria=criteria,
        digest=digest,
        source="cache",
        extraction=extraction,
    )


def _llm_entry_is_current(extraction: dict[str, Any]) -> bool:
    """Whether an LLM-produced entry may still be used.

    It must come from the current extraction prompt/validator, and the operator
    must not have switched the fallback off. This is about *using* an LLM entry,
    not about extracting: the panel adjudicator passes ``allow_llm_fallback=False``
    and must still read the markers' entry so its criteria align with theirs. A
    refused entry is left on disk; the caller re-extracts and overwrites it, or
    fails as it would with no fallback.
    """
    if not rubric_llm_fallback.fallback_enabled():
        return False
    return extraction.get("prompt_version") == rubric_llm_fallback.RUBRIC_EXTRACTION_PROMPT_VERSION


def _publish(cache_path: Path, rubric: CaseStudyRubric, *, min_criteria: int) -> CaseStudyRubric:
    """Store ``rubric`` unless a usable entry is already there; the entry that
    stands is returned, so everyone who extracted ends up with the same one."""
    lock = _open_lock(cache_path.with_suffix(".publish.lock"))
    try:
        deadline = time.monotonic() + _PUBLISH_WAIT_SECONDS
        while lock is not None and not _try_lock(lock) and time.monotonic() < deadline:
            time.sleep(_LOCK_POLL_SECONDS)
        published = _read_entry(cache_path, digest=rubric.digest, min_criteria=min_criteria)
        if published is not None:
            return published
        _write_entry(cache_path, rubric)
        return rubric
    finally:
        if lock is not None:
            os.close(lock)


def _write_entry(cache_path: Path, rubric: CaseStudyRubric) -> None:
    """Write an entry atomically, or leave the cache untouched. A cache that
    cannot be written is not an error, the value is already in hand, but it is
    reported: the next marker will extract a list of its own."""
    payload = {
        "schema": CACHE_SCHEMA,
        "extractorVersion": EXTRACTOR_VERSION,
        "digest": rubric.digest,
        "criteriaCount": len(rubric.criteria),
        "criteria": rubric.criteria,
        "rubricSectionText": rubric.rubric_section_text,
        "contextText": rubric.context_text,
        "extraction": rubric.extraction,
    }
    temp_path = cache_path.with_name(f".{cache_path.name}.{uuid4().hex}.tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path.write_text(json.dumps(payload), encoding="utf-8")
        atomic_replace(temp_path, cache_path, attempts=_REPLACE_ATTEMPTS)
    except OSError as error:
        print(
            f"[case-study-rubric] The extracted criteria could not be stored in {cache_path}: {error}. "
            "Other markers of this case study may extract a different list.",
            file=sys.stderr,
            flush=True,
        )
    finally:
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)


# --- single-flight lock ------------------------------------------------------


def _open_lock(lock_path: Path) -> int | None:
    """A descriptor to lock, or ``None`` when the cache folder cannot be used.
    The empty file stays behind: removing it could hand two processes a lock on
    two different files of one name."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(lock_path, os.O_CREAT | os.O_RDWR)
    except OSError:
        return None


def _try_lock(descriptor: int) -> bool:
    """Take the lock without waiting; False while another process holds it.
    Closing the descriptor, or the process ending in any way, releases it."""
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        # Anything else is a filesystem without locks: carry on without one.
        return error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
    return True


__all__ = [
    "CACHE_SCHEMA",
    "EXTRACTOR_VERSION",
    "MIN_RUBRIC_CRITERIA",
    "CaseStudyRubric",
    "render_criteria_section",
    "rubric_source_anchor",
    "entry_path",
    "file_digest",
    "load_case_study_rubric",
]


def main() -> int:
    """Print the criteria labels as one line of JSON: how the API learns which
    list a marker started now would mark against, by the markers' own rules."""
    parser = argparse.ArgumentParser(description="Print a case study's criteria labels as JSON.")
    parser.add_argument("--case-study", required=True, help="The case-study PDF.")
    parser.add_argument("--rubric-cache", help="Directory of extracted rubrics, shared with the markers.")
    args = parser.parse_args()
    load_env_file(Path(__file__).resolve().parents[1], allowed_keys=LLM_SCORER_ENV_ALLOWLIST)
    rubric = load_case_study_rubric(
        required_file(args.case_study, flag="--case-study", label="Case-study PDF"),
        cache_dir=optional_directory(args.rubric_cache),
    )
    print(json.dumps([item["label"] for item in rubric.criteria]))
    return 0


if __name__ == "__main__":
    run_main(main, script_name="case_study_rubric")
