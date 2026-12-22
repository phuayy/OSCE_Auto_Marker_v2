"""Gaps found reviewing the corpus corrector: opposite prefixes, punctuation
around a protected word, ordinary words and phrases a seeded corpus swallowed,
and medicine spellings the superstring rule had stopped correcting."""
from __future__ import annotations

import pytest

from app.pipeline.transcript_correction import correct_segments
from app.repositories.corpus_repository import SEED_CORPORA

SEED = dict(SEED_CORPORA)
GENERAL = SEED["General OSCE"]
COLD = SEED["Common Cold (URTI)"]


def corrected(text: str, terms: list[str]) -> str:
    segments = [{"id": 0, "text": text}]
    correct_segments(segments, terms)
    return segments[0]["text"]


@pytest.mark.parametrize(
    "said, term",
    [
        ("she is hypothyroid", "hyperthyroid"),
        ("two hypothyroids", "hyperthyroidism"),
        ("he is hypotensive", "hypertensive"),
        ("he is hyperglycaemic", "hypoglycaemic"),
        ("a hypovolaemic patient", "hypervolaemic"),
    ],
)
def test_hypo_is_never_rewritten_into_hyper_or_back(said: str, term: str) -> None:
    assert corrected(said, [term]) == said


@pytest.mark.parametrize(
    "said, term",
    [
        ("\u201chypoglycaemic\u201d", "hyperglycaemia"),
        ("\u2018quinine\u2019", "quinidine"),
        ("\u201cquinine\u2019s\u201d", "quinidine"),
        ("the hypoglycaemia\u2014again", "hyperglycaemia"),
        ("quinine/chloroquine", "quinidine"),
        ("the perineal area", "peroneal"),
    ],
)
def test_punctuation_does_not_hide_a_protected_word(said: str, term: str) -> None:
    assert corrected(said, [term]) == said


@pytest.mark.parametrize(
    "said, terms",
    [
        ("I am seeing a doctor", COLD),
        ("I was seeking help", COLD),
        ("an influential person", COLD),
        ("I was influenced by it", COLD),
        ("let me communicate that", COLD),
        ("we can conclude there", COLD),
        ("a history of Parkinson", GENERAL),
        ("are you purchasing it", GENERAL),
        ("with your permission", GENERAL),
        ("the antibodies were raised", GENERAL),
        ("I need to investigate further", GENERAL),
        ("I spoke to a solicitor", GENERAL),
        ("we can make a referral to your doctor", GENERAL),
        ("our estimations of litigation and mitigation", GENERAL),
        ("I was squeezing it and it was seizing", COLD),
        ("after two sunsets in the lounges", COLD),
    ],
)
def test_the_seeded_corpora_leave_these_as_said(said: str, terms: list[str]) -> None:
    assert corrected(said, terms) == said


def test_a_rewrite_does_not_swallow_the_word_after_the_term() -> None:
    assert corrected("the side effect is rare", GENERAL) == "the side effects is rare"


@pytest.mark.parametrize(
    "said, term",
    [
        ("paracetamole", "paracetamol"),
        ("salbutamole", "salbutamol"),
        ("salbutamoll", "salbutamol"),
        ("ibuprofenn", "ibuprofen"),
        ("tramadole", "tramadol"),
    ],
)
def test_a_medicine_with_one_stray_final_letter_is_still_corrected(said: str, term: str) -> None:
    assert corrected(said, [term]) == term


@pytest.mark.parametrize(
    "said, term, expected",
    [
        ("on metform in daily", "metformin", "on metformin daily"),
        ("start a moxicillin", "amoxicillin", "start amoxicillin"),
        ("Start insulin glar jean", "insulin glargine", "Start insulin glargine"),
    ],
)
def test_split_words_are_still_joined(said: str, term: str, expected: str) -> None:
    assert corrected(said, [term]) == expected
