"""The shipped corpora never rewrite an ordinary English word.

A seeded term is a whole clinical word, and an ordinary word that resembles it
is what the speaker said: "Have you ever" is not "Have you fever", and turning
it into one hands the content scorer evidence of a question that was never
asked. Three general rules and one list keep that true:

* a term that only adds letters at the edges of a short word ("ever" ->
  "fever", "follow" -> "follow-up"), or a word that only adds letters to the
  term ("influenzae" -> "influenza"), is a different word, not a mishearing;
* a single word that carries one whole part of a hyphenated or multi-word term
  ("follows" in "follow-up") is that part, inflected, not the term;
* a rewrite never repeats the word beside it ("follow-up up");
* ``COMMON_WORDS`` in medicine_names.py lists the plain words a seeded term would
  swallow whole ("constant" -> "decongestant"), protected in every window, and
  ``ORDINARY_WORDS`` in ordinary_words.py the plain words that only together
  sound like a term.

``tests/data/common_english_words.txt`` is every word of three or more letters
the repository's own prose used at least three times: a sweep of ordinary
English a seeded corpus must leave alone.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.pipeline.medicine_names import COMMON_WORDS
from app.pipeline.ordinary_words import is_ordinary_word
from app.pipeline.transcript_correction import correct_segments
from app.repositories.corpus_repository import SEED_CORPORA

SEED = dict(SEED_CORPORA)
GENERAL = SEED["General OSCE"]
COLD = SEED["Common Cold (URTI)"]
COMMON_WORDS_FILE = Path(__file__).parent / "data" / "common_english_words.txt"


def corrected(text: str, terms: list[str]) -> tuple[str, list[dict]]:
    segments = [{"id": 0, "text": text}]
    log = correct_segments(segments, terms)
    return segments[0]["text"], log


@pytest.mark.parametrize(
    "said, terms",
    [
        ("Have you ever had this before?", COLD),
        ("Have you ever smoked?", COLD),
        ("Is the headache constant or does it come and go", COLD),
        ("Do you ever drive under the influence", COLD),
        ("Haemophilus influenzae vaccine", COLD),
        ("We will arrange a follow up appointment", GENERAL),
        ("Can you follow my finger with your eyes", GENERAL),
        ("He follows the plan", GENERAL),
        ("capillary perfusion is normal", GENERAL),
        ("We discussed escalation of care", GENERAL),
    ],
)
def test_the_seeded_corpora_leave_an_ordinary_word_as_said(said: str, terms: list[str]) -> None:
    text, log = corrected(said, terms)
    assert text == said, log


def test_a_rewrite_never_repeats_the_word_beside_it() -> None:
    text, log = corrected("Book a folloup up visit", ["follow-up"])
    assert "follow-up up" not in text, log


@pytest.mark.parametrize("corpus", SEED_CORPORA, ids=[name for name, _ in SEED_CORPORA])
def test_no_seeded_corpus_rewrites_a_common_english_word(corpus: tuple[str, list[str]]) -> None:
    _, terms = corpus
    words = COMMON_WORDS_FILE.read_text(encoding="utf-8").split()
    rewritten = []
    for word in words:
        text, _ = corrected(word, terms)
        if text != word:
            rewritten.append(f"{word}->{text}")
    assert rewritten == []


@pytest.mark.parametrize("corpus", SEED_CORPORA, ids=[name for name, _ in SEED_CORPORA])
def test_no_seeded_corpus_rewrites_common_words_said_together(corpus: tuple[str, list[str]]) -> None:
    """Every window of two words and more, not only single ones: common words
    strung between function words, and each protected word between neighbours."""
    _, terms = corpus
    common = [word for word in COMMON_WORDS_FILE.read_text(encoding="utf-8").split() if is_ordinary_word(word)]
    function_words = "the is of a to and in it for i have my was you this on no with do your".split()
    said = [
        f"{function_words[i % 20]} {word} {function_words[i // 20 % 20]}"
        for i, word in enumerate(sorted(COMMON_WORDS) * 4 + common[::2])
    ]
    rewritten = [f"{text}->{after}" for text in said if (after := corrected(text, terms)[0]) != text]
    assert rewritten == []


@pytest.mark.parametrize(
    "said, terms, expected",
    [
        ("Do you have a nasal blog or", COLD, "Do you have a nasal block or"),
        ("Take para set a mole twice a day", GENERAL, "Take paracetamol twice a day"),
        ("Take parasitamol twice a day", GENERAL, "Take paracetamol twice a day"),
        ("Start insulin glar jean", ["insulin glargine"], "Start insulin glargine"),
        ("Use a decongestent spray", COLD, "Use a decongestant spray"),
        ("We will arrange a folowup", GENERAL, "We will arrange a follow-up"),
        ("Take the paracetamo now", GENERAL, "Take the paracetamol now"),
    ],
)
def test_genuine_misrecognitions_are_still_corrected(said: str, terms: list[str], expected: str) -> None:
    text, log = corrected(said, terms)
    assert text == expected, log
