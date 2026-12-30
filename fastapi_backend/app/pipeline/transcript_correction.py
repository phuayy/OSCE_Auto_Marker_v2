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

from app.core.utils import write_text_atomic
from app.pipeline.medicine_names import fold_word, protected_stem, stated_prefixes, word_stem
from app.pipeline.ordinary_words import is_ordinary_word
from app.pipeline.phonetics import phonetic_codes

_EDGE_PUNCTUATION = ".,;:!?…\"'()[]{}"
_NON_ALPHA = re.compile(r"[^a-z]+")

# Terms shorter than this are too ambiguous to fuzzy-match safely.
_MIN_TERM_LENGTH = 4

# Endings that inflect one part of a multi-part term without making it the
# term: "follows", "followed", "following" all say "follow", not "follow-up".
_PART_INFLECTIONS = ("", "s", "es", "ed", "ing", "er", "ers")
_TERM_PART = re.compile(r"[\s\-]+")

# What may join two words inside one token ("quinine/chloroquine").
_WORD_JOINERS = re.compile(r"[/\u2013\u2014]+")

# A window wider than its term, reading this close to it without its first or
# last word and no more than _EDGE_WORD_GAIN closer with it, has taken in a
# neighbour.
_WHOLE_WITHOUT_EDGE_RATIO = 0.9
_EDGE_WORD_GAIN = 0.02

# How much closer than this the ordinary words of a phrase must read to the part
# of the term they stand for: "side affects" (0.86) is "side effects", "her
# attack" (0.75) is not "heart attack". Losing a correction costs less than
# writing a finding nobody mentioned.
_ORDINARY_REST_RATIO = 0.75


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
    # The term's own words, casefolded: a medicine named in a window may be
    # rewritten only into a term that names it too.
    casefold_words: frozenset[str]
    # The stems of those words (medicine_names.word_stem): what a window's
    # protected words are compared with, so "hypoglycaemic" is named by a term
    # "hypoglycaemia" and by no other.
    stems: frozenset[str]
    # The term's parts split at spaces and hyphens ("follow", "up"), casefolded.
    parts: tuple[str, ...]
    # "hypo" or "hyper", when the term says one.
    prefixes: frozenset[str]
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
            stems=frozenset(word_stem(fold_word(word)) for word in casefold.split()),
            parts=tuple(part for part in _TERM_PART.split(casefold) if part),
            prefixes=frozenset(stated_prefixes([text])),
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
    if _another_word(window_letters, span, term, policy):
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


def _another_word(window_letters: str, span: int, term: _Term, policy: CorrectionPolicy) -> bool:
    """True when the window's shape says it is a different word, not a
    misrecognition of the term, however well it scores.

    * The window carries the whole term and more ("influenzae" against
      "influenza"): the speaker said the term inflected, or a longer word. A
      long medicine spelled with one stray final letter ("salbutamole") is
      still the medicine.
    * The term only adds letters at the edges of a short window ("ever" in
      "fever", "follow" in "follow-up"): a whole word that merely shares the
      term's letters. A long fragment ("paracetamo") is still a clipped term.
    * One word is a part of a multi-part term, inflected ("follows" against
      "follow-up"): that part said on its own.
    """
    if window_letters == term.letters:
        return False
    if term.letters in window_letters:
        return not _stray_final_letter(window_letters, span, term, policy)
    if window_letters in term.letters and len(window_letters) < policy.relaxed_length:
        return True
    if span == 1 and len(term.parts) > 1:
        for part in term.parts:
            if any(window_letters == part + ending for ending in _PART_INFLECTIONS):
                return True
    return False


def _misses_the_prefix(cores: list[str], term: _Term) -> bool:
    """True when the term says "hypo" or "hyper" and the window does not say the
    same one, or says the other as well. The window has to say it itself: a
    "thyroidism" after "hyper" is not "hypothyroidism", nor is one after
    nothing."""
    if len(term.prefixes) != 1 or _letters("".join(cores)) == term.letters:
        return False
    return frozenset(stated_prefixes(cores, any_remainder=True)) != term.prefixes


def _stray_final_letter(window_letters: str, span: int, term: _Term, policy: CorrectionPolicy) -> bool:
    """One word that is a long one-word term plus a doubled last letter or a
    silent "e" after a consonant: "ibuprofenn", "paracetamole"."""
    if span != 1 or len(term.parts) != 1 or len(term.letters) < policy.relaxed_length:
        return False
    last = term.letters[-1]
    if window_letters == term.letters + last:
        return True
    return window_letters == f"{term.letters}e" and last not in "aeiouy"


def _takes_a_neighbour(cores: list[str], match: _Match, term: _Term, policy: CorrectionPolicy) -> bool:
    """True when a window of several words includes one that is not part of the
    term, which the rewrite would delete from the transcript.

    * Dropping the first or last word reads about as close: "side effect is"
      is "side effect" followed by "is".
    * A multi-word term has some of its words said exactly and the rest of the
      window looks nothing like the rest of the term: "referral to your" is not
      "referral letter".
    """
    if len(cores) < 2:
        return False
    if match.span > len(term.words):
        for shorter in (cores[1:], cores[:-1]):
            if _misses_the_prefix(shorter, term):
                continue
            ratio = _ratio_against(term.letters_matcher, _letters("".join(shorter)))
            if ratio >= max(_WHOLE_WITHOUT_EDGE_RATIO, match.ratio - _EDGE_WORD_GAIN):
                return True
    said = [core.casefold() for core in cores]
    meant = term.casefold.split()
    stripped = False
    # Words ahead of the term's first word are judged with the rest.
    before: list[str] = []
    if len(meant) > 1 and meant[0] in said:
        before, said = said[: said.index(meant[0])], said[said.index(meant[0]) :]
    while said and meant and said[0] == meant[0]:
        said, meant, stripped = said[1:], meant[1:], True
    while said and meant and said[-1] == meant[-1]:
        said, meant, stripped = said[:-1], meant[:-1], True
    said = before + said
    if not (stripped and said and meant):
        return False
    rest = SequenceMatcher(None, _letters("".join(said)), _letters("".join(meant)))
    return rest.ratio() < policy.min_phonetic_char_ratio


def _says_ordinary_words(cores: list[str], term: _Term, policy: CorrectionPolicy) -> bool:
    """True when the window reads as plain English rather than as the term.

    * One ordinary word matches the term by itself: "injection" against
      "infection", said alone or with a neighbour ("an injection").
    * Every word is ordinary: "my gran had" is not "migraine". A word of the
      term's own ("side affects") lets the others stand for the rest of it, if
      they read close to that rest.

    A window with one word nobody says ("para set a mole", "nasal blog") is a
    misrecognition, and so is one that spells the term letter for letter ("heart
    burn") or says its "hypo" or "hyper" split in two ("hi per tension").
    """
    if len(cores) > 1 and _letters("".join(cores)) == term.letters:
        return False
    if term.prefixes and stated_prefixes(cores) != stated_prefixes(cores[1:]):
        return False
    if len(cores) > 1:
        others = [core for core in cores if core.casefold() not in term.casefold_words]
        if others and all(map(is_ordinary_word, others)):
            said = {core.casefold() for core in cores}
            unsaid = "".join(word for word in term.casefold.split() if word not in said)
            rest = SequenceMatcher(None, _letters("".join(others)), _letters(unsaid))
            relaxed = policy.relaxed_ratio_delta if len(_letters(unsaid)) >= policy.relaxed_length else 0.0
            if len(others) == len(cores) or rest.ratio() <= _ORDINARY_REST_RATIO - relaxed:
                return True
    for core in cores:
        letters = _letters(core)
        if (
            letters != term.letters
            and is_ordinary_word(core)
            and _evaluate(core, letters, 1, term, policy) is not None
        ):
            return True
    return False


def _repeats_neighbour(tokens: list[str | None], start: int, span: int, term: _Term) -> bool:
    """True when the rewrite would repeat the word beside it: "folloup up"
    rewritten to "follow-up up" says the last part twice."""
    if len(term.parts) < 2:
        return False
    if start > 0 and _core(str(tokens[start - 1]))[1].casefold() == term.parts[0]:
        return True
    end = start + span
    return end < len(tokens) and _core(str(tokens[end]))[1].casefold() == term.parts[-1]


class _ProtectedTerms:
    """Words a window already says correctly, which no rewrite may replace.

    Two kinds. A window carrying a correctly transcribed corpus term plus a
    neighbouring word ("nasal block or") is not a misrecognition of any term —
    it is the term, and rewriting it would delete the neighbour. And a window
    naming a real medicine or clinical term ([app/pipeline/medicine_names.py])
    said it: "quinine" is not a misheard "quinidine", nor "hypoglycaemia" a
    misheard "hyperglycaemia", whether or not the corpus lists them. Any form
    of such a word counts (``protected_stem``): "hypoglycaemic",
    "quinine's", "hypo-glycaemia", and "hypo glycaemia" across two words. One
    may stay inside a rewrite only when the term names it too, so "insulin glar
    jean" still becomes "insulin glargine", or when the window's letters spell
    the term exactly: "pseudo ephedrine" is "pseudoephedrine" split in two,
    though "ephedrine" said alone stays as said.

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
            answer = self._answers[key] = (self._scan(lowered), _protected_stems(cores))
        says_corpus_term, protected = answer
        if says_corpus_term or protected <= term.stems:
            return says_corpus_term
        return _letters("".join(cores)) != term.letters

    def _scan(self, lowered: list[str]) -> bool:
        for start in range(len(lowered)):
            for span in range(1, min(self._max_words, len(lowered) - start) + 1):
                if " ".join(lowered[start : start + span]) in self._spellings:
                    return True
        return False


def _protected_stems(cores: list[str]) -> frozenset[str]:
    """The protected words a window says, as stems: each word's own, and the
    whole window's read as one word ("hypo glycaemia")."""
    words = [word for core in cores for word in _WORD_JOINERS.split(core) if word]
    stems = {stem for stem in map(protected_stem, words) if stem is not None}
    if len(cores) > 1:
        joined = protected_stem("".join(cores))
        if joined is not None:
            stems.add(joined)
    return frozenset(stems)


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
    neither is a correctly spelled medicine the term does not name: either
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
        for match, start, window_text, window, term in _rank_candidates(
            tokens, prepared, protected, active_policy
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
    terms: list[_Term],
    protected: _ProtectedTerms,
    policy: CorrectionPolicy,
) -> list[tuple[_Match, int, str, list[tuple[str, str, str]], _Term]]:
    """Every accepted window for every term in one segment, best first.

    Candidates are ranked together rather than applied left to right or term by
    term: the first window that clears the threshold is not always the right
    one, and a greedy scan would let "a nasal blog" win before the exact "nasal
    blog" one word later is ever considered. Nor is the first term: tried
    longest first, "hyperthyroid" claimed "hypothyroyd" before the closer
    "hypothyroid" was asked, and a corpus listing both members of a pair gave
    the student's word to the opposite one. A tie still goes to the longer term
    (the corpus order), then to the earlier window.
    """
    candidates: list[tuple[tuple, _Match, int, str, list[tuple[str, str, str]], _Term]] = []
    for term_index, term in enumerate(terms):
        span_limit = len(term.words) + (policy.max_extra_span_words if policy.phonetic_enabled else 0)
        for start in range(len(tokens)):
            for span in range(1, span_limit + 1):
                if start + span > len(tokens):
                    break
                window = [_core(str(tokens[position])) for position in range(start, start + span)]
                cores = [core for _, core, _ in window]
                window_text = " ".join(cores)
                if not window_text or protected.within(cores, term):
                    continue
                match = _evaluate(window_text, _letters(window_text), span, term, policy)
                if (
                    match is None
                    or _misses_the_prefix(cores, term)
                    or _says_ordinary_words(cores, term, policy)
                    or _repeats_neighbour(tokens, start, span, term)
                    or _takes_a_neighbour(cores, match, term, policy)
                ):
                    continue
                order = (match.rank, -term_index, -start)
                candidates.append((order, match, start, window_text, window, term))
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    return [candidate[1:] for candidate in candidates]


def apply_replacements_to_file(path: Path, corrections: list[dict[str, Any]]) -> bool:
    """Best-effort apply of the substitution log to a subtitle file (SRT/VTT)
    so the player track agrees with the corrected transcript. Replacing every
    occurrence is safe: the "original" is a misrecognition — if it appears
    twice, it is wrong twice. Only cue text is touched, and only whole words:
    a cue number, a timing line ("00:00:01,000 --> ...") and the header are
    left alone, and "investigation" is not found inside "investigations"."""
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    patterns: list[tuple[re.Pattern[str], str]] = []
    for correction in corrections:
        original = str(correction.get("original") or "")
        corrected = str(correction.get("corrected") or "")
        if len(original) >= _MIN_TERM_LENGTH and original != corrected:
            patterns.append((re.compile(rf"(?<!\w){re.escape(original)}(?!\w)"), corrected))
    if not patterns:
        return False
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if not _is_cue_text(line):
            continue
        for pattern, corrected in patterns:
            line = pattern.sub(lambda _match, value=corrected: value, line)
        lines[index] = line
    updated = "\n".join(lines)
    if updated == text:
        return False
    write_text_atomic(path, updated)
    return True


def _is_cue_text(line: str) -> bool:
    """Whether a subtitle line is words a viewer reads, not structure."""
    stripped = line.strip()
    if not stripped or "-->" in stripped or stripped.isdigit():
        return False
    return not stripped.startswith(("WEBVTT", "NOTE", "STYLE", "REGION"))
