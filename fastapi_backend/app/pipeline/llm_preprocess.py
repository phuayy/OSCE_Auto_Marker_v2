"""LLM transcript preprocessing (cleanup) between transcription and scoring.

The Nemotron call runs as a subprocess (scripts/nemotron_transcript_preprocessor.py,
same convention as the scorers). The script only ever sees a minimal
[{id, speaker, text}] projection and returns corrected {id, text} pairs, so
timestamps, speaker labels, and segmentation are structurally immutable — this
module owns the merge/validation that applies the corrected texts by id.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from difflib import SequenceMatcher
from enum import StrEnum
from itertools import groupby
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.json_utils import extract_json_object
from app.core.process import CommandRunner
from app.domain.actors import provenance_user_id
from app.llm.credentials import with_default_key
from app.pipeline.medicine_names import stated_terms
from app.pipeline.opposites import stated_sides
from app.services.auth_service import AuthService
from app.services.event_service import EventService


logger = logging.getLogger(__name__)

LLM_PREPROCESS_SCHEMA = "llm-preprocess-v1"


class PreprocessRejection(StrEnum):
    """Why a segment's proposed correction was not applied."""

    TOO_DIFFERENT = "too_different"
    WORDS_ADDED = "words_added"
    WORDS_REMOVED = "words_removed"
    NEGATION_CHANGED = "negation_changed"
    NUMBER_CHANGED = "number_changed"
    OPPOSITE_FINDING = "opposite_finding"
    WORDS_REORDERED = "words_reordered"
    CLINICAL_TERM_CHANGED = "clinical_term_changed"


# The floor on character similarity between the original and the proposed
# segment, compared as casefolded words with punctuation dropped. ASR errors are
# near-misses in spelling or sound ("block nurse" -> "blocked nose" 0.87,
# "para set a mole" -> "paracetamol" well above), so they clear it easily; a
# reworded sentence does not (the audit's rewrite of a refusal scored 0.33).
MIN_SEGMENT_SIMILARITY = 0.6
# Words a correction may add, or remove, that are not a respelling of words
# beside them: an ASR pass drops or doubles the odd short word ("I have block
# nose" -> "I have a blocked nose"), never a clause. The similarity floor
# alone cannot see a clause added to, or cut from, a long segment.
MAX_WORDS_ADDED = 2
MAX_WORDS_REMOVED = 2
# A replaced run of words counts as a respelling, not as new words, when its
# letters are this similar to the run it replaces ("parasympamol" ->
# "paracetamol", "para set a mole" -> "paracetamol"); "um" -> "do you have any
# allergies" is not.
MIN_RESPELLING_SIMILARITY = 0.5
# Polarity decides a yes/no criterion, so a correction may never add or remove
# a negation, even one an ASR pass could have misheard: keeping the original is
# the safe side. Apostrophes are dropped before comparison, and a negative
# contraction is read as its two words ("don't" = "do not", "cannot" = "can
# not"), so spelling a negation out or contracting it keeps its polarity.
NEGATION_WORDS = frozenset(
    {
        "not", "no", "never", "none", "nothing", "nobody", "nowhere", "neither", "nor", "aint",
        "nope", "nah", "without",
    }
)
_NEGATIVE_CONTRACTIONS = {
    "dont": ("do", "not"),
    "doesnt": ("does", "not"),
    "didnt": ("did", "not"),
    "cant": ("can", "not"),
    "cannot": ("can", "not"),
    "couldnt": ("could", "not"),
    "wont": ("will", "not"),
    "wouldnt": ("would", "not"),
    "shouldnt": ("should", "not"),
    "isnt": ("is", "not"),
    "arent": ("are", "not"),
    "wasnt": ("was", "not"),
    "werent": ("were", "not"),
    "havent": ("have", "not"),
    "hasnt": ("has", "not"),
    "hadnt": ("had", "not"),
    "mustnt": ("must", "not"),
    "neednt": ("need", "not"),
}
# A number is a dose, a duration or a count, and the prompt tells the model to
# leave one it cannot resolve: a correction may not change which numbers a
# segment says ("fifteen milligrams" -> "fifty milligrams" is one respelled
# word, well above every other floor). Writing a number in digits is a change
# too ("twenty five" -> "25"), so the original is kept.
NUMBER_WORDS = frozenset(
    {
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
        "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
        "nineteen", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
        "hundred", "thousand", "million", "half", "once", "twice",
    }
)
# Words whose place in a segment says nothing about it, so a grammar fix may move
# one ("the pain in chest" -> "pain in the chest").
_ARTICLES = frozenset({"a", "an", "the"})

_APOSTROPHES = re.compile(r"['\u2019\u2018`]")
_NON_WORD = re.compile(r"[^\w\s]")
# Punctuation that belongs to a number. A thousands comma is dropped ("1,000" =
# "1000"); a decimal point is kept, as "_" so the punctuation pass leaves it
# ("3.5" is not "3 5" or "3-5"; ".5" = "0.5"); a number and the letters written
# against it are separate words ("10mg" = "10 mg").
_THOUSANDS_COMMA = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_BARE_DECIMAL_POINT = re.compile(r"(?<![\w.])\.(?=\d)")
_DECIMAL_POINT = re.compile(r"(?<=\d)\.(?=\d)")
_DIGIT_LETTER_BOUNDARY = re.compile(r"(?<=\d)(?=[^\W\d_])|(?<=[^\W\d_])(?=\d)")


def _normalised_words(text: str) -> list[str]:
    folded = _APOSTROPHES.sub("", text.casefold())
    folded = _THOUSANDS_COMMA.sub("", folded)
    folded = _BARE_DECIMAL_POINT.sub("0.", folded)
    folded = _DECIMAL_POINT.sub("_", folded)
    folded = _DIGIT_LETTER_BOUNDARY.sub(" ", folded)
    words: list[str] = []
    for word in _NON_WORD.sub(" ", folded).split():
        words.extend(_NEGATIVE_CONTRACTIONS.get(word, (word,)))
    return words


def _is_number(word: str) -> bool:
    return word in NUMBER_WORDS or any(char.isdigit() for char in word)


def _ratio(left: str, right: str) -> float:
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _in_order(fewer: list[str], more: list[str]) -> bool:
    """Whether `more` says everything `fewer` does, in the same order."""
    rest = iter(more)
    return all(item in rest for item in fewer)


def _says_the_opposite(before: list[str], after: list[str]) -> bool:
    """A word that gave way to its opposite: a "left" that became a "right", a
    "hypo" that became a "hyper". They are read in order, so two that trade places
    count; one text may only say fewer of them (a dropped stutter or filler, a
    misheard word that was one of them)."""
    said, proposed = stated_sides(before), stated_sides(after)
    return not all(
        _in_order(*sorted((said[question], proposed[question]), key=len))
        for question in said.keys() & proposed.keys()
    )


def _changes_a_clinical_term(before: list[str], after: list[str]) -> bool:
    """Whether a medicine or clinical term said in `before` is not said in `after`.

    One spelled correctly was said, not misheard, the rule the corpus corrector
    holds too (``protected_stem``). A correction may add one, and may drop a repeat.
    """
    said = [term for term, _ in groupby(stated_terms(before))]
    return not _in_order(said, stated_terms(after))


def _reordered(before: list[str], after: list[str]) -> bool:
    """Whether the words both texts say come back in another order.

    A respelling happens in place, so a moved word is a moved meaning: every
    word of "I don't drink, I smoke" survives in "I drink, I don't smoke". Only
    words said equally often in both are compared, so a dropped stutter or a
    fragment that became part of a longer word does not count as a move.
    """
    said, proposed = Counter(before), Counter(after)
    kept = {word for word, count in said.items() if proposed[word] == count and word not in _ARTICLES}
    return [word for word in before if word in kept] != [word for word in after if word in kept]


def judge_correction(original: str, proposed: str) -> PreprocessRejection | None:
    """Whether `proposed` is an obvious-ASR-error correction of `original`.

    None means apply it; otherwise the reason it would change what was said.
    The preprocess prompt asks for ASR fixes only, but a reply is not bound by
    its prompt, and the corrected text becomes what every scorer reads, so the
    rule is held here. Case and punctuation changes are always accepted.
    """
    before = _normalised_words(original)
    after = _normalised_words(proposed)
    if before == after:
        return None
    if _ratio(" ".join(before), " ".join(after)) < MIN_SEGMENT_SIMILARITY:
        return PreprocessRejection.TOO_DIFFERENT
    added = removed = 0
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "insert":
            added += j2 - j1
        elif tag == "delete":
            removed += i2 - i1
        elif tag == "replace" and _ratio("".join(before[i1:i2]), "".join(after[j1:j2])) < MIN_RESPELLING_SIMILARITY:
            added += j2 - j1
            removed += i2 - i1
    if added > MAX_WORDS_ADDED:
        return PreprocessRejection.WORDS_ADDED
    if removed > MAX_WORDS_REMOVED:
        return PreprocessRejection.WORDS_REMOVED
    if sorted(w for w in before if w in NEGATION_WORDS) != sorted(w for w in after if w in NEGATION_WORDS):
        return PreprocessRejection.NEGATION_CHANGED
    if [w for w in before if _is_number(w)] != [w for w in after if _is_number(w)]:
        return PreprocessRejection.NUMBER_CHANGED
    if _reordered(before, after):
        return PreprocessRejection.WORDS_REORDERED
    if _says_the_opposite(before, after):
        return PreprocessRejection.OPPOSITE_FINDING
    if _changes_a_clinical_term(before, after):
        return PreprocessRejection.CLINICAL_TERM_CHANGED
    return None


def merge_corrected_segments(
    transcript: dict[str, Any],
    corrected_segments: list[dict[str, Any]],
    *,
    rejected: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Apply LLM-corrected texts onto the transcript's segments in place.

    Only `text` can change. Segments match strictly by id: a segment the LLM
    dropped keeps its original text, ids the LLM invented are ignored, and an
    empty corrected text is treated as "no change". A correction
    `judge_correction` refuses keeps the original text and is appended to
    `rejected` as {segmentId, original, proposed, reason}. Returns the
    substitution log in the same {segmentId, original, corrected} shape corpus
    corrections use. Raises ValueError when the payload contains nothing
    usable, so the caller can mark the step failed instead of silently
    applying nothing.
    """
    corrected_by_id: dict[str, str] = {}
    for item in corrected_segments or []:
        if isinstance(item, dict) and item.get("id") is not None:
            corrected_by_id[str(item["id"])] = str(item.get("text") or "")
    if not corrected_by_id:
        # A transcript with no speech legitimately yields an empty reply; an
        # empty reply for a transcript WITH text is a failed preprocess.
        has_text = any(str(seg.get("text") or "").strip() for seg in transcript.get("segments") or [])
        if has_text:
            raise ValueError("LLM preprocess returned no usable segments.")
        return []

    changes: list[dict[str, Any]] = []
    for segment in transcript.get("segments") or []:
        original = str(segment.get("text") or "")
        corrected = corrected_by_id.get(str(segment.get("id")))
        if corrected is None:
            continue
        corrected = corrected.strip()
        if not corrected or corrected == original:
            continue
        reason = judge_correction(original, corrected)
        if reason is not None:
            if rejected is not None:
                rejected.append(
                    {"segmentId": segment.get("id"), "original": original, "proposed": corrected, "reason": str(reason)}
                )
            continue
        segment["text"] = corrected
        changes.append({"segmentId": segment.get("id"), "original": original, "corrected": corrected})
    return changes


def diff_replacements(original: str, corrected: str) -> list[dict[str, str]]:
    """Word-level substitution pairs between an original and corrected segment
    text, in the shape apply_replacements_to_file consumes for SRT/VTT
    patching. Pure insertions/deletions have no reliable subtitle anchor and
    are skipped; sub-4-char originals are filtered downstream anyway."""
    original_words = original.split()
    corrected_words = corrected.split()
    matcher = SequenceMatcher(None, original_words, corrected_words, autojunk=False)
    replacements: list[dict[str, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "replace":
            continue
        replacements.append(
            {
                "original": " ".join(original_words[i1:i2]),
                "corrected": " ".join(corrected_words[j1:j2]),
            }
        )
    return replacements


class TranscriptPreprocessor:
    """Subprocess wrapper for the Nemotron transcript preprocessor script."""

    def __init__(
        self,
        settings: Settings,
        runner: CommandRunner,
        events: EventService,
        auth: AuthService,
        llm_settings: Any | None = None,
    ) -> None:
        self.settings = settings
        self.runner = runner
        self.events = events
        self.auth = auth
        # Same routing the scorers get, so a model chosen in Settings applies to
        # the cleanup pass too rather than only to marking.
        self.llm_settings = llm_settings

    async def preprocess_env(self, owner_id: str | None) -> dict[str, str]:
        env: dict[str, str] = {}
        if self.llm_settings is not None:
            try:
                env = await self.llm_settings.subprocess_env(owner_id)
            except Exception:
                logger.exception(
                    "Failed to resolve LLM routing for transcript preprocess; using environment defaults."
                )
        return {
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            **with_default_key(env, self.auth.runtime.nvidia_api_key),
        }

    async def run(self, session: dict[str, Any], transcript_path: Path) -> dict[str, Any]:
        if not self.settings.llm_preprocess_script_path.exists():
            raise RuntimeError(
                f"Transcript preprocessor script not found at {self.settings.llm_preprocess_script_path}"
            )
        output_path = self.settings.paths.output_llm_preprocess_dir / f"{session['id']}.json"
        args = [
            str(self.settings.llm_preprocess_script_path),
            "--transcript",
            str(transcript_path),
            "--output",
            str(output_path),
        ]
        await self.events.publish(
            str(session["id"]),
            "log",
            {"source": "llm-preprocess", "message": f"{self.settings.scorer_python_bin} {' '.join(args)}"},
        )
        await self.runner.run(
            self.settings.scorer_python_bin,
            args,
            "LLM transcript preprocess",
            env=await self.preprocess_env(provenance_user_id(session)),
            on_output=self.events.log_sink(str(session["id"]), "llm-preprocess"),
        )
        if not output_path.exists():
            raise RuntimeError("Transcript preprocessor did not produce an output file.")
        payload = await asyncio.to_thread(lambda: extract_json_object(output_path.read_text(encoding="utf-8")))
        if str(payload.get("schema") or "") != LLM_PREPROCESS_SCHEMA:
            raise RuntimeError("Transcript preprocessor output had an unexpected schema.")
        return payload
