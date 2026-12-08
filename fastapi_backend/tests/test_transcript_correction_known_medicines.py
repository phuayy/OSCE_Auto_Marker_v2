"""A correctly spoken medicine is never corrected into a different one.

The corpus lists the medicines a case expects. A student who names a
different, similar medicine has said something the examiner must see: rewriting
"quinine" into the corpus's "quinidine" hands the scorers a drug the student
never said, and credits them for it.
"""
from __future__ import annotations

import pytest

from app.pipeline.transcript_correction import correct_segments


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


def test_a_capitalised_medicine_beside_punctuation_is_left_as_said() -> None:
    segment = make_segment("Quinine, twice a day.")

    assert correct_segments([segment], ["quinidine"]) == []
    assert segment["text"] == "Quinine, twice a day."


def test_the_corpus_medicine_is_still_recovered_when_it_was_misheard() -> None:
    segments = [
        make_segment("I took para set a mole for the fever.", 1),
        make_segment("I took parasitamol for the fever.", 2),
        make_segment("A moxie sillin three times a day.", 3),
    ]

    correct_segments(segments, ["paracetamol", "amoxicillin"])

    assert [segment["text"] for segment in segments] == [
        "I took paracetamol for the fever.",
        "I took paracetamol for the fever.",
        "Amoxicillin three times a day.",
    ]


@pytest.mark.parametrize(
    ("heard", "corpus_term", "corrected"),
    [
        ("I take insulin glar jean at night.", "insulin glargine", "I take insulin glargine at night."),
        ("Any penicillin a lurgy?", "penicillin allergy", "Any penicillin allergy?"),
    ],
)
def test_a_term_that_names_the_medicine_still_repairs_the_words_around_it(
    heard: str, corpus_term: str, corrected: str
) -> None:
    # The medicine in the window is the term's own word, so the rewrite keeps
    # it; only the misheard words beside it change.
    segment = make_segment(heard)

    corrections = correct_segments([segment], [corpus_term])

    assert segment["text"] == corrected
    assert [correction["corrected"] for correction in corrections] == [corpus_term]


@pytest.mark.parametrize(
    ("heard", "corpus_term"),
    [
        ("pseudo ephedrine", "pseudoephedrine"),
        ("hydro cortisone", "hydrocortisone"),
        ("benzyl penicillin", "benzylpenicillin"),
        ("levo thyroxine", "levothyroxine"),
        ("val aciclovir", "valaciclovir"),
        ("es omeprazole", "esomeprazole"),
    ],
)
def test_a_corpus_medicine_split_in_two_is_joined_again(heard: str, corpus_term: str) -> None:
    """Half of a split compound is often a medicine of its own ("ephedrine"),
    but the window as a whole spells the corpus term: it was never said."""
    segment = make_segment(f"I would start {heard} today.")

    correct_segments([segment], [corpus_term])

    assert segment["text"] == f"I would start {corpus_term} today."


@pytest.mark.parametrize(
    ("said", "corpus_term"),
    [("aciclovir", "valaciclovir"), ("omeprazole", "esomeprazole"), ("cortisone", "hydrocortisone")],
)
def test_the_medicine_inside_a_compound_said_alone_is_left_as_said(said: str, corpus_term: str) -> None:
    text = f"I would start {said} today."
    segment = make_segment(text)

    assert correct_segments([segment], [corpus_term]) == []
    assert segment["text"] == text
