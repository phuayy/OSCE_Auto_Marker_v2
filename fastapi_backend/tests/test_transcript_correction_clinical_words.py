"""A clinical word the transcript already spells is never corrected into a different one.

The corpus lists what a case expects to hear. A student who names a different,
similar medicine or condition has said something the examiner must see:
rewriting "quinine" into the corpus's "quinidine", or "hypotension" into
"hypertension", hands the scorers something the student never said, and always
in the direction of the expected answer.
"""
from __future__ import annotations

import re

import pytest

from app.pipeline.transcript_correction import correct_segments
from app.repositories.corpus_repository import SEED_CORPORA


def make_segment(text: str, segment_id: int = 1) -> dict:
    return {"id": segment_id, "text": text}


@pytest.mark.parametrize(
    ("said", "corpus_term"),
    [
        # Orthographic channel.
        ("quinine", "quinidine"),
        ("amoxicillin", "ampicillin"),
        ("prednisolone", "prednisone"),
        ("sulfasalazine", "sulfadiazine"),
        ("noradrenaline", "adrenaline"),
        ("famciclovir", "aciclovir"),
        # Phonetic channel.
        ("cefuroxime", "cefixime"),
        ("rabeprazole", "aripiprazole"),
    ],
)
def test_a_different_medicine_said_correctly_is_left_as_said(said: str, corpus_term: str) -> None:
    text = f"I am taking {said} twice a day."
    segment = make_segment(text)

    corrections = correct_segments([segment], [corpus_term])

    assert corrections == []
    assert segment["text"] == text


@pytest.mark.parametrize(
    ("said", "corpus_term"),
    [
        ("hypotension", "hypertension"),
        ("hypoglycaemia", "hyperglycaemia"),
        ("dysphasia", "dysphagia"),
        ("bronchiolitis", "bronchitis"),
    ],
)
def test_a_different_condition_said_correctly_is_left_as_said(said: str, corpus_term: str) -> None:
    text = f"The patient has {said} today."
    segment = make_segment(text)

    corrections = correct_segments([segment], [corpus_term])

    assert corrections == []
    assert segment["text"] == text


@pytest.mark.parametrize(
    ("text", "corpus_term"),
    [
        ("Give no adrenaline yet.", "noradrenaline"),
        ("Start the morphine.", "diamorphine"),
    ],
)
def test_a_clinical_word_is_not_fused_with_its_neighbour_into_a_different_term(text: str, corpus_term: str) -> None:
    segment = make_segment(text)

    corrections = correct_segments([segment], [corpus_term])

    assert corrections == []
    assert segment["text"] == text


def test_the_seeded_corpus_leaves_a_question_about_palpitations_alone() -> None:
    # "General OSCE" lists "palpation"; the student asked about a symptom.
    terms = [term for _, corpus_terms in SEED_CORPORA for term in corpus_terms]
    segment = make_segment("Have you had any palpitations?")

    corrections = correct_segments([segment], terms)

    assert corrections == []
    assert segment["text"] == "Have you had any palpitations?"


def test_a_capitalised_medicine_beside_punctuation_is_left_as_said() -> None:
    segment = make_segment("Quinine, twice a day.")

    assert correct_segments([segment], ["quinidine"]) == []
    assert segment["text"] == "Quinine, twice a day."


def test_a_misheard_corpus_term_is_still_recovered() -> None:
    segments = [
        make_segment("I took para set a mole for the fever.", 1),
        make_segment("I took parasitamol for the fever.", 2),
        make_segment("A moxie sillin three times a day.", 3),
        make_segment("Any history of hyper tension?", 4),
        make_segment("I have a nasal blog.", 5),
    ]

    correct_segments(segments, ["paracetamol", "amoxicillin", "hypertension", "nasal block"])

    assert [segment["text"] for segment in segments] == [
        "I took paracetamol for the fever.",
        "I took paracetamol for the fever.",
        "Amoxicillin three times a day.",
        "Any history of hypertension?",
        "I have a nasal block.",
    ]


@pytest.mark.parametrize(
    ("heard", "corpus_term", "corrected"),
    [
        ("I take insulin glar jean at night.", "insulin glargine", "I take insulin glargine at night."),
        ("Any penicillin a lurgy?", "penicillin allergy", "Any penicillin allergy?"),
        # The window is the term split at a clinical word, so re-joining it keeps the word.
        ("Give nor adrenaline now.", "noradrenaline", "Give noradrenaline now."),
        ("Start hydroxy chloroquine.", "hydroxychloroquine", "Start hydroxychloroquine."),
    ],
)
def test_a_term_that_names_the_clinical_word_still_repairs_the_words_around_it(
    heard: str, corpus_term: str, corrected: str
) -> None:
    # The rewrite keeps the clinical word in the window: the term says it, so
    # only the misheard words beside it change.
    segment = make_segment(heard)

    corrections = correct_segments([segment], [corpus_term])

    assert segment["text"] == corrected
    assert [correction["corrected"] for correction in corrections] == [corpus_term]


def test_every_clinical_word_is_one_lowercase_token() -> None:
    # The corrector compares one transcript word at a time; an entry with a
    # space or a capital would never match anything.
    from app.pipeline.clinical_words import CLINICAL_WORDS

    assert [word for word in CLINICAL_WORDS if not re.fullmatch(r"[a-z][a-z-]*", word)] == []
