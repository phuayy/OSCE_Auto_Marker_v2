"""An administrator's own corpus never rewrites an ordinary English word.

The seeded corpora were swept for this (test_transcript_correction_common_words),
but a corpus holds whatever is typed into it: "infection" turned a student's
"injection" into a finding nobody mentioned, "statin" a "station" into a drug.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.pipeline.medicine_names import PROTECTED_WORDS
from app.pipeline.ordinary_words import ORDINARY_WORDS, is_ordinary_word
from app.pipeline.transcript_correction import correct_segments
from app.repositories.corpus_repository import SEED_CORPORA

COMMON_WORDS_FILE = Path(__file__).parent / "data" / "common_english_words.txt"

# Plausible terms for a pharmacy station, none seeded, each of which used to
# swallow at least one word of the file above.
TERMS = """
    infection statin injection angina psoriasis migraine contraception pregnancy lactation gout
    fracture anxiety depression sedation dependence interaction ointment immunisation temperature
    bleeding scaling contagious prescription consent screening monitoring renal
""".split()


def corrected(text: str, terms: list[str]) -> str:
    segments = [{"id": 0, "text": text}]
    correct_segments(segments, terms)
    return segments[0]["text"]


@pytest.mark.parametrize(
    ("said", "terms"),
    [
        ("Have you had an injection for this before?", ["infection"]),
        ("I had two injections last year", ["infection"]),
        ("Do you have any infection?", ["injection"]),
        ("Which station did you get off at?", ["statin"]),
        ("Are you worried about the operation", ["aspiration"]),
        ("Is there a description on the box", ["prescription"]),
        ("That is a real problem for me", ["renal"]),
        ("I got it on Monday", ["gout"]),
        ("I was bending down, then climbing the stairs", ["bleeding", "clubbing"]),
        ("My \"station\" is near", ["statin"]),
        # Several ordinary words that only add up to the term.
        ("My gran had it too", ["migraine"]),
        ("It stings and does not stop", ["jaundice"]),
        ("I sleep badly most nights", ["salbutamol"]),
        ("and then this started", ["tinnitus"]),
        ("We walked and went home", ["ointment"]),
        ("a mate of mine", ["metformin"]),
        # One word of a phrase, and words that are not the rest of it.
        ("it was blocked no pain", ["blocked nose"]),
        ("so throat pain is new", ["sore throat"]),
        ("tell me about her attack", ["heart attack"]),
        ("your medical history please", ["medication history"]),
        ("respiratory the same", ["respiratory rate"]),
        # Protected beside any neighbour, a word no list knows included.
        ("Do I have the permission to examine you", ["depression"]),
        ("Is that permission Smithson", ["depression"]),
        ("Capillary refill to perfusion", ["depression"]),
        ("He said inflation is high", ["influenza"]),
    ],
)
def test_an_ordinary_word_is_left_as_said(said: str, terms: list[str]) -> None:
    assert corrected(said, terms) == said


def test_no_plausible_term_rewrites_a_common_english_word() -> None:
    words = COMMON_WORDS_FILE.read_text(encoding="utf-8").split()
    rewritten = [f"{word}->{term}" for term in TERMS for word in words if corrected(word, [term]).lower() != word.lower()]
    assert rewritten == []


@pytest.mark.parametrize(
    ("said", "terms", "expected"),
    [
        # Words that only together sound like the term, one of them not ordinary.
        ("Take para set a mole twice", ["paracetamol"], "Take paracetamol twice"),
        ("I have a nasal blog", ["nasal block"], "I have a nasal block"),
        ("the war far in dose", ["warfarin"], "the warfarin dose"),
        # A phrase that says one of the term's own words.
        ("your flood pressure is fine", ["blood pressure"], "your blood pressure is fine"),
        ("no side affects", ["side effects"], "no side effects"),
        # Cut in two, letter for letter.
        ("I get heart burn", ["heartburn"], "I get heartburn"),
        ("I take an anti histamine", ["antihistamine"], "I take an antihistamine"),
        # Not words at all.
        ("an ear infecton", ["infection"], "an ear infection"),
        ("I use an oitment", ["ointment"], "I use an ointment"),
        ("my migrane is back", ["migraine"], "my migraine is back"),
        # The term itself, joined.
        ("a followup visit", ["follow-up"], "a follow-up visit"),
    ],
)
def test_a_misrecognition_is_still_corrected(said: str, terms: list[str], expected: str) -> None:
    assert corrected(said, terms) == expected


@pytest.mark.parametrize("word", ["stations", "station's", "Feeding", "worried", "carries", "depends", "depths", "\u201creal\u201d"])
def test_every_regular_form_of_a_listed_word_counts(word: str) -> None:
    assert is_ordinary_word(word)


def test_a_term_heard_as_ordinary_words_stays_as_transcribed() -> None:
    """The price of the rule: nothing tells these from the same words said."""
    assert corrected("She takes met for men", ["metformin"]) == "She takes met for men"


def test_the_list_holds_words_not_clinical_names() -> None:
    assert ORDINARY_WORDS & PROTECTED_WORDS == frozenset()
    assert [word for word in ORDINARY_WORDS if not (word.isalpha() and word.islower())] == []


# What an administrator would type for a general, cardiac or endocrine station.
STATION_TERMS = """
    angina|heart attack|myocardial infarction|heart failure|atrial fibrillation|palpitations|chest pain
    |shortness of breath|syncope|statin|aspirin|warfarin|ramipril|cardiac arrest|pulmonary embolism|oedema
    |murmur|stent|angiogram|cholesterol|claudication|diabetes|insulin|metformin|polyuria|weight loss
    |ketoacidosis|neuropathy|foot ulcer|glucose|goitre|tremor|migraine|depression|anxiety|gout|stroke|rash
    |eczema|psoriasis|asthma|inhaler|salbutamol|steroid|infection|injection|vaccination|pregnancy
    |contraception|miscarriage|menopause|bleeding|discharge|constipation|diarrhoea|vomiting|nausea|reflux
    |ulcer|hernia|appendicitis|gallstones|jaundice|hepatitis|kidney stones|cystitis|incontinence|prostate
    |arthritis|sciatica|fracture|sprain|numbness|tingling|seizure|vertigo|tinnitus|cataract|conjunctivitis
    |tonsillitis|bronchitis|pneumonia|tuberculosis|dengue|malaria|sepsis|meningitis|laxative|codeine
    |allergy|safety net|red flags|side effects|loss of appetite|lower back pain|smoking cessation
    |informed consent|hypertension|hypotension
""".replace("\n", " ").split("|")
STATION_CORPORA = [terms for _, terms in SEED_CORPORA] + [[term.strip() for term in STATION_TERMS]]
STATION_WORDS_FILE = Path(__file__).parent / "data" / "station_words.txt"


def test_no_word_said_in_a_station_is_rewritten() -> None:
    """Symptoms, body parts, examination, history and everyday words, alone and
    in short sentences, against every shipped corpus and a typical own one."""
    words = STATION_WORDS_FILE.read_text(encoding="utf-8").split()
    rewritten = []
    for terms in STATION_CORPORA:
        segments = [{"id": f"{word}|{frame}", "text": frame.format(word)} for word in words for frame in ("{}", "the {} is", "I had a {}")]
        rewritten += [f"{c['segmentId']}: {c['original']} -> {c['corrected']}" for c in correct_segments(segments, terms)]
    assert rewritten == []


@pytest.mark.parametrize(
    "said",
    [
        "I've been having blackouts for a month",
        "The pain is in my groin",
        "I get a lot of bloating after meals",
        "I had a sprain last year",
        "I had my tonsils out as a child",
        "Now the percussion of the chest",
        "They are plotting against me",
        "It keeps seeping through the dressing",
    ],
)
def test_a_station_sentence_is_left_as_said(said: str) -> None:
    terms = [term for corpus in STATION_CORPORA for term in corpus if term != "sprain"]
    assert corrected(said, terms) == said
