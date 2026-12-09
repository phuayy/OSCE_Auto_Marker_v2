"""Deterministic corpus-term correction for normalized transcripts.

Two independent matching channels run over the same sliding window, both
stdlib-only and both fully logged:

* **Orthographic** — ``difflib`` similarity against the written term. Catches
  the near-miss spelling ("nasal blog" -> "nasal block").
* **Phonetic** — Double Metaphone ([app/pipeline/phonetics.py]) over the window
  with its word boundaries removed. Catches what an ASR model actually does to
  clinical vocabulary: it does not misspell, it decodes the audio into ordinary
  words that sound right and score well under a language model. "Paracetamol"
  comes back as "para set a mole" — edit distance 4 from the truth, three extra
  word boundaries, and phonetically identical.

The phonetic channel is therefore span-flexible: a single-word term is matched
against windows of one to several words, so a term the transcriber fragmented
is recovered whole. Every substitution is recorded with the channel that made
it and both scores, so a corrected transcript is explainable rather than
silently rewritten.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from app.pipeline.clinical_words import CLINICAL_WORDS
from app.pipeline.phonetics import phonetic_codes

_EDGE_PUNCTUATION = ".,;:!?…\"'()[]{}"
_NON_ALPHA = re.compile(r"[^a-z]+")

# Terms shorter than this are too ambiguous to fuzzy-match safely.
_MIN_TERM_LENGTH = 4


@dataclass(frozen=True)
class CorrectionPolicy:
    """Thresholds for both matching channels.

    Defaults are the tuned production values; the pipeline builds one of these
    from Settings so an operator can move them per deployment.
    """

    # -- orthographic channel --
    min_ratio: float = 0.84
    # Long medical words relax slightly: "black" vs "block" is 0.80 and must
    # stay rejected, while "parasitamol" vs "paracetamol" is 0.818 and must be
    # caught.
    relaxed_ratio_delta: float = 0.04
    relaxed_length: int = 8

    # -- phonetic channel --
    phonetic_enabled: bool = True
    # Similarity between phonetic keys. Exact key equality is accepted outright;
    # this covers the near miss ("sal butter mole" -> SLPTRML vs SLPTML).
    min_phonetic_ratio: float = 0.90
    # A phonetic hit still has to look vaguely like the term in writing —
    # without this, any two words sharing a consonant skeleton would swap.
    min_phonetic_char_ratio: float = 0.5
    # Keys shorter than this collide far too often to be evidence ("black" and
    # "block" are both PLK).
    min_phonetic_key_codes: int = 4
    # How many extra words beyond the term's own word count one window may span.
    # ASR fragments a word into a handful of tokens, not a sentence.
    max_extra_span_words: int = 3


@dataclass(frozen=True)
class _Term:
    """A corpus term with everything the matcher needs precomputed."""

    text: str
    casefold: str
    words: tuple[str, ...]
    # A clinical word in a window may be rewritten only into a term that says it too.
    casefold_words: frozenset[str]
    letters: str
    keys: tuple[str, str]
    # difflib indexes its *second* sequence once (``set_seq2``) and re-scans
    # only the first per call, so each term keeps one matcher per string it is
    # ever compared against and swaps the window in as ``a`` — the same
    # (window, term) argument order, so the ratios are bit-identical to
    # ``SequenceMatcher(None, window, term)`` built from scratch every time.
    # Mutable and not thread-safe: one set of terms per ``correct_segments`` call.
    casefold_matcher: SequenceMatcher = field(init=False, repr=False, compare=False)
    letters_matcher: SequenceMatcher = field(init=False, repr=False, compare=False)
    key_matchers: tuple[tuple[SequenceMatcher, ...], ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "casefold_matcher", _matcher_against(self.casefold))
        object.__setattr__(self, "letters_matcher", _matcher_against(self.letters))
        object.__setattr__(
            self, "key_matchers", tuple(_matcher_against(key) for key in self.keys if key)
        )

    @property
    def phonetic_eligible_length(self) -> int:
        return min(len(key) for key in self.keys if key) if any(self.keys) else 0


@dataclass(frozen=True)
class _Match:
    """One accepted window/term pairing, ranked before it is applied."""

    span: int
    ratio: float
    phonetic_ratio: float
    method: str

    @property
    def rank(self) -> tuple[float, float, float, int]:
        # Exact phonetic agreement outranks everything; then the blend of both
        # scores; then the *shorter* span. Preferring the shorter span is what
        # keeps "a nasal blog" from being swallowed whole when "nasal blog"
        # alone is the real misrecognition.
        return (
            1.0 if self.phonetic_ratio >= 1.0 else 0.0,
            self.ratio + self.phonetic_ratio,
            self.ratio,
            -self.span,
        )


@lru_cache(maxsize=8192)
def _core(token: str) -> tuple[str, str, str]:
    """Split a token into (leading punctuation, core, trailing punctuation)."""
    start = 0
    end = len(token)
    while start < end and token[start] in _EDGE_PUNCTUATION:
        start += 1
    while end > start and token[end - 1] in _EDGE_PUNCTUATION:
        end -= 1
    return token[:start], token[start:end], token[end:]


@lru_cache(maxsize=8192)
def _letters(text: str) -> str:
    return _NON_ALPHA.sub("", str(text or "").casefold())


def _matcher_against(right: str) -> SequenceMatcher:
    matcher = SequenceMatcher(None)
    matcher.set_seq2(right)
    return matcher


def _ratio_against(matcher: SequenceMatcher, left: str) -> float:
    """``SequenceMatcher(None, left, right).ratio()`` with ``right`` pre-indexed."""
    matcher.set_seq1(left)
    return matcher.ratio()


def _ratio_upper_bound(matcher: SequenceMatcher, left: str) -> float:
    """A value that is never below :func:`_ratio_against` — difflib's own cheap
    multiset bound. Same formula as ``ratio()`` with a match count that can only
    be larger, so a bound under a threshold proves the real ratio is too."""
    matcher.set_seq1(left)
    return matcher.quick_ratio()


def _prepare_terms(terms: list[Any]) -> list[_Term]:
    """Clean, de-duplicate and order the corpus.

    Longer terms are matched first so a short term can never mangle a longer
    term's replacement; the span-locking in :func:`correct_segments` then keeps
    the result stable.
    """
    prepared: dict[str, _Term] = {}
    for raw in terms:
        text = str(raw or "").strip()
        if len(text) < _MIN_TERM_LENGTH:
            continue
        casefold = text.casefold()
        if casefold in prepared:
            continue
        prepared[casefold] = _Term(
            text=text,
            casefold=casefold,
            words=tuple(text.split()),
            casefold_words=frozenset(casefold.split()),
            letters=_letters(text),
            keys=phonetic_codes(text),
        )
    return sorted(prepared.values(), key=lambda term: (len(term.words), len(term.text)), reverse=True)


def _orthographic_ratio(window_text: str, window_letters: str, term: _Term) -> float:
    """Best of the written and de-spaced comparisons.

    The de-spaced form is what matters once a window spans more words than the
    term has: "para set a mole" reads as 0.55 against "paracetamol" with its
    spaces in, and 0.87 without them.
    """
    return max(
        _ratio_against(term.casefold_matcher, window_text.casefold()),
        _ratio_against(term.letters_matcher, window_letters),
    )


def _orthographic_upper_bound(window_text: str, window_letters: str, term: _Term) -> float:
    return max(
        _ratio_upper_bound(term.casefold_matcher, window_text.casefold()),
        _ratio_upper_bound(term.letters_matcher, window_letters),
    )


def _phonetic_ratio(window_letters: str, term: _Term) -> float:
    """Best agreement across the primary/alternate readings of both sides."""
    window_keys = [key for key in phonetic_codes(window_letters) if key]
    if not window_keys or not term.key_matchers:
        return 0.0
    return max(
        _ratio_against(term_matcher, window_key) for window_key in window_keys for term_matcher in term.key_matchers
    )


def _length_compatible(window_letters: str, term: _Term) -> bool:
    """Reject windows too far from the term in length to be a misrecognition."""
    tolerance = max(2, int(len(term.letters) * 0.4))
    return abs(len(window_letters) - len(term.letters)) <= tolerance


def _evaluate(
    window_text: str,
    window_letters: str,
    span: int,
    term: _Term,
    policy: CorrectionPolicy,
) -> _Match | None:
    """Score one window against one term; None if neither channel accepts."""
    if not window_letters or not _length_compatible(window_letters, term):
        return None

    # The orthographic channel only speaks for windows of the term's own word
    # count — that is the behaviour it was tuned for, and widening it would
    # trade precision for reach the phonetic channel already covers.
    orthographic_threshold: float | None = None
    if span == len(term.words):
        orthographic_threshold = policy.min_ratio
        # The relaxation exists for long single words ("parasitamol" ->
        # "paracetamol", 0.818). It must not extend to multi-word terms, whose
        # windows are phrases of common speech: at 0.80, "sure that" scores as
        # "sore throat" and "make sure that everything" is destroyed.
        if len(term.words) == 1 and len(term.casefold) >= policy.relaxed_length:
            orthographic_threshold = max(0.0, orthographic_threshold - policy.relaxed_ratio_delta)
    phonetic_allowed = policy.phonetic_enabled and term.phonetic_eligible_length >= policy.min_phonetic_key_codes

    # Most windows in a transcript are nowhere near any term. Whichever channel
    # could still accept needs the ratio to clear its own floor, so a window
    # whose cheap upper bound is under the lower floor is rejected without the
    # quadratic comparison — the outcome is the same, the work is not.
    floors = [floor for floor in (orthographic_threshold, policy.min_phonetic_char_ratio if phonetic_allowed else None) if floor is not None]
    if not floors:
        return None
    if _orthographic_upper_bound(window_text, window_letters, term) < min(floors):
        return None

    ratio = _orthographic_ratio(window_text, window_letters, term)

    if orthographic_threshold is not None and ratio >= orthographic_threshold:
        return _Match(span=span, ratio=ratio, phonetic_ratio=_phonetic_ratio(window_letters, term), method="orthographic")

    if not phonetic_allowed or ratio < policy.min_phonetic_char_ratio:
        return None
    phonetic_ratio = _phonetic_ratio(window_letters, term)
    if phonetic_ratio >= policy.min_phonetic_ratio:
        return _Match(span=span, ratio=ratio, phonetic_ratio=phonetic_ratio, method="phonetic")
    return None


class _ProtectedTerms:
    """Words a window already says correctly, which no rewrite may replace.

    Two kinds. A window carrying a correctly transcribed corpus term plus a
    neighbouring word ("nasal block or") is not a misrecognition of any term —
    it is the term, and rewriting it would delete the neighbour. And a window
    spelling a clinical word ([app/pipeline/clinical_words.py]) said that word:
    "quinine" is not a misheard "quinidine", nor "hypotension" a misheard
    "hypertension", whether or not the corpus lists them. A clinical word may
    stay inside a rewrite only when the term says it too, so "insulin glar jean"
    still becomes "insulin glargine" and "hydroxy chloroquine" becomes
    "hydroxychloroquine".

    What a window says depends only on its words, not on which term is being
    matched, so it is remembered: every window is otherwise re-checked once per
    corpus term.
    """

    def __init__(self, terms: list[_Term]) -> None:
        self._spellings = {term.casefold for term in terms}
        self._max_words = max(len(term.words) for term in terms)
        self._answers: dict[tuple[str, ...], tuple[bool, frozenset[str]]] = {}

    def within(self, cores: list[str], term: _Term) -> bool:
        key = tuple(cores)
        answer = self._answers.get(key)
        if answer is None:
            lowered = [core.casefold() for core in cores]
            answer = self._answers[key] = (self._scan(lowered), CLINICAL_WORDS.intersection(lowered))
        says_corpus_term, clinical_words = answer
        if says_corpus_term:
            return True
        # A window that spells the term with spaces in ("nor adrenaline") is the
        # term broken up, so re-joining it keeps every word it says.
        return not clinical_words <= term.casefold_words and _letters(" ".join(cores)) != term.letters

    def _scan(self, lowered: list[str]) -> bool:
        for start in range(len(lowered)):
            for span in range(1, min(self._max_words, len(lowered) - start) + 1):
                if " ".join(lowered[start : start + span]) in self._spellings:
                    return True
        return False


def _capitalize_like(replacement: str, window_text: str) -> str:
    if window_text[:1].isupper():
        return replacement[0].upper() + replacement[1:]
    return replacement


def correct_segments(
    segments: list[dict[str, Any]],
    terms: list[Any],
    policy: CorrectionPolicy | None = None,
) -> list[dict[str, Any]]:
    """Correct near-miss corpus terms in place; return the substitution log.

    Windows already spelling some corpus term exactly are never touched, and
    neither is a correctly spelled clinical word the term does not say: either
    channel would otherwise happily rewrite "quinine" into a corpus's
    "quinidine", a drug the speaker never said.
    """
    active_policy = policy or CorrectionPolicy()
    prepared = _prepare_terms(terms)
    if not prepared:
        return []
    protected = _ProtectedTerms(prepared)

    corrections: list[dict[str, Any]] = []
    for segment in segments:
        tokens: list[str | None] = str(segment.get("text") or "").split()
        if not tokens:
            continue
        locked: set[int] = set()
        changed = False
        # Keyed by start index: candidates are applied best-first, but the log
        # reads in the order the words appear.
        segment_corrections: list[tuple[int, dict[str, Any]]] = []
        for term in prepared:
            for match, start, window_text, window in _rank_candidates(
                tokens, locked, term, protected, active_policy
            ):
                positions = range(start, start + match.span)
                if any(position in locked for position in positions):
                    continue  # a better-ranked candidate already claimed a word
                replacement = _capitalize_like(term.text, window_text)
                tokens[start] = f"{window[0][0]}{replacement}{window[-1][2]}"
                for position in range(start + 1, start + match.span):
                    tokens[position] = None
                locked.update(positions)
                changed = True
                segment_corrections.append(
                    (
                        start,
                        {
                            "segmentId": segment.get("id"),
                            "original": window_text,
                            "corrected": replacement,
                            "ratio": round(match.ratio, 3),
                            "phoneticRatio": round(match.phonetic_ratio, 3),
                            "method": match.method,
                        },
                    )
                )
        if changed:
            segment["text"] = " ".join(token for token in tokens if token is not None)
        corrections.extend(entry for _, entry in sorted(segment_corrections, key=lambda item: item[0]))
    return corrections


def _rank_candidates(
    tokens: list[str | None],
    locked: set[int],
    term: _Term,
    protected: _ProtectedTerms,
    policy: CorrectionPolicy,
) -> list[tuple[_Match, int, str, list[tuple[str, str, str]]]]:
    """Every accepted window for one term in one segment, best first.

    Candidates are ranked globally rather than applied left to right: the first
    window that clears the threshold is not always the right one, and a greedy
    scan would let "a nasal blog" win before the exact "nasal blog" one word
    later is ever considered.
    """
    span_limit = len(term.words) + (policy.max_extra_span_words if policy.phonetic_enabled else 0)
    candidates: list[tuple[_Match, int, str, list[tuple[str, str, str]]]] = []
    for start in range(len(tokens)):
        for span in range(1, span_limit + 1):
            if start + span > len(tokens):
                break
            if any(position in locked for position in range(start, start + span)):
                break
            window = [_core(str(tokens[position])) for position in range(start, start + span)]
            cores = [core for _, core, _ in window]
            window_text = " ".join(cores)
            if not window_text or protected.within(cores, term):
                continue
            match = _evaluate(window_text, _letters(window_text), span, term, policy)
            if match is not None:
                candidates.append((match, start, window_text, window))
    candidates.sort(key=lambda candidate: (candidate[0].rank, -candidate[1]), reverse=True)
    return candidates


def apply_replacements_to_file(path: Path, corrections: list[dict[str, Any]]) -> bool:
    """Best-effort apply of the substitution log to a subtitle file (SRT/VTT)
    so the player track agrees with the corrected transcript. Replacing all
    occurrences is safe: the "original" is a misrecognition — if it appears
    twice, it is wrong twice."""
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    updated = text
    for correction in corrections:
        original = str(correction.get("original") or "")
        corrected = str(correction.get("corrected") or "")
        if len(original) >= _MIN_TERM_LENGTH and original != corrected:
            updated = updated.replace(original, corrected)
    if updated == text:
        return False
    path.write_text(updated, encoding="utf-8")
    return True
