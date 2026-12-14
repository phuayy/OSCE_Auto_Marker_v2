"""A correctly spoken clinical term is never corrected into a different one.

The corpus lists what a case expects to hear. A student who asks about a
different, similar-looking symptom or sign has said something the examiner must
see: rewriting "palpitations" into the seeded corpus's "palpation" turns a
question about a symptom into an examination technique the student never named.
"""
from __future__ import annotations

import re

import pytest

from app.pipeline.medicine_names import PROTECTED_WORDS
from app.pipeline.transcript_correction import correct_segments
from app.repositories.corpus_repository import SEED_CORPORA


def make_segment(text: str, segment_id: int = 1) -> dict:
    return {"id": segment_id, "text": text}


@pytest.mark.parametrize(
    "text",
    [
        "Have you had any palpitations?",
        "Any palpitation when you climb stairs?",
        "I noticed fasciculation in the calf.",
        "Have you taken any antipyretics?",
        "Clean the wound with antiseptics first.",
        "Any earache with the cold?",
    ],
)
@pytest.mark.parametrize("corpus", SEED_CORPORA, ids=[name for name, _ in SEED_CORPORA])
def test_the_seeded_corpora_leave_a_different_clinical_term_as_said(
    corpus: tuple[str, list[str]], text: str
) -> None:
    _, terms = corpus
    segment = make_segment(text)

    corrections = correct_segments([segment], terms)

    assert corrections == []
    assert segment["text"] == text


@pytest.mark.parametrize(
    ("said", "corpus_term"),
    [
        ("palpitations", "palpation"),
        ("palpitation", "palpation"),
        ("palpation", "palpitations"),
        ("fasciculation", "auscultation"),
        ("auscultation", "fasciculations"),
        ("antipyretics", "antibiotics"),
        ("antibiotics", "antipyretics"),
        ("antiseptics", "antibiotics"),
        ("antibiotic", "antiseptic"),
        ("earache", "headache"),
        ("headache", "earache"),
    ],
)
def test_either_side_of_a_confusable_pair_is_left_as_said(said: str, corpus_term: str) -> None:
    # Both sides are protected, so a corpus that lists either one cannot pull
    # the other towards it.
    text = f"The patient mentioned {said} today."
    segment = make_segment(text)

    corrections = correct_segments([segment], [corpus_term])

    assert corrections == []
    assert segment["text"] == text


@pytest.mark.parametrize(
    ("heard", "corrected"),
    [
        ("Have you taken any anti biotics?", "Have you taken any antibiotics?"),
        ("Any history of hyper tension?", "Any history of hypertension?"),
        ("I have a nasal blog.", "I have a nasal block."),
        ("I took para set a mole for the fever.", "I took paracetamol for the fever."),
    ],
)
def test_the_seeded_corpus_still_recovers_a_misheard_term(heard: str, corrected: str) -> None:
    terms = [term for _, corpus_terms in SEED_CORPORA for term in corpus_terms] + ["hypertension"]
    segment = make_segment(heard)

    correct_segments([segment], terms)

    assert segment["text"] == corrected


def test_every_protected_word_is_one_lowercase_token() -> None:
    # The corrector compares one transcript word at a time; an entry with a
    # space or a capital would never match anything.
    assert [word for word in PROTECTED_WORDS if not re.fullmatch(r"[a-z][a-z-]*", word)] == []
