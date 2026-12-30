"""The clean-up may not change what was said by moving words around, by swapping
a word for its opposite, or by writing one medicine or condition for another:
every word count, negation and number can survive a rewrite that says the reverse
("I don't drink, I smoke" -> "I drink, I don't smoke"). An ASR error is a
near-miss in place; it never moves a word."""
from __future__ import annotations

import pytest

from app.pipeline.llm_preprocess import judge_correction, merge_corrected_segments
from app.pipeline.opposites import OPPOSITES
from app.pipeline.ordinary_words import with_base_forms


@pytest.mark.parametrize(
    ("original", "proposed"),
    [
        ("I don't drink, I smoke", "I drink, I don't smoke"),
        ("I don't drink but I do smoke", "I do drink but I don't smoke"),
        (
            "Take aspirin five milligrams and warfarin two milligrams",
            "Take warfarin five milligrams and aspirin two milligrams",
        ),
        ("I have pain in my left arm not my right arm", "I have pain in my right arm not my left arm"),
        (
            "The patient should stop ibuprofen and start paracetamol",
            "The patient should start ibuprofen and stop paracetamol",
        ),
        (
            "the headache started first and then the fever",
            "the fever started first and then the headache",
        ),
        ("my mother has diabetes and my father has asthma", "my father has diabetes and my mother has asthma"),
        ("it is hypotension not hypertension", "it is hypertension not hypotension"),
    ],
)
def test_a_moved_word_is_refused(original: str, proposed: str) -> None:
    rejected: list[dict] = []
    transcript = {"segments": [{"id": 3, "text": original}]}
    assert merge_corrected_segments(transcript, [{"id": 3, "text": proposed}], rejected=rejected) == []
    assert transcript["segments"][0]["text"] == original
    assert [item["reason"] for item in rejected] == ["words_reordered"]


@pytest.mark.parametrize(
    ("original", "proposed"),
    [
        ("Have you had hypotension before", "Have you had hypertension before"),
        ("Your sugar is low so this is hypoglycaemia", "Your sugar is low so this is hyperglycaemia"),
        ("You have an overactive hyper thyroid gland", "You have an overactive hypothyroid gland"),
        # Two findings that trade places: nothing is gained or lost in number.
        ("she has hypotension and hyperkalaemia", "she has hypertension and hypokalaemia"),
        # Split and respelled prefixes.
        ("she has hy per tension", "she has hypotension"),
        ("she has hi po tension", "she has hypertension"),
        ("she has high per tension", "she has hypotension"),
        ("she has hype are tension", "she has hypotension"),
        # Words that only start like a prefix hide nothing when they are reworded.
        ("he had hypertension after his hip operation", "he had hypotension after his hip surgery"),
        ("she has hypertension and a high potassium", "she has hypotension and a raised potassium"),
        ("he had hypotension and high per the chart", "he had hypertension and high on the chart"),
    ],
)
def test_the_opposite_finding_is_refused(original: str, proposed: str) -> None:
    assert judge_correction(original, proposed) == "opposite_finding"


@pytest.mark.parametrize(
    ("original", "proposed"),
    [
        ("I have pain in my left arm", "I have pain in my right arm"),
        ("take it before food", "take it after food"),
        ("the ECG was normal", "the ECG was abnormal"),
        ("the pulses are present", "the pulses are absent"),
        ("your thyroid is over active", "your thyroid is underactive"),
        ("your potassium is higher than it should be", "your potassium is lower than it should be"),
        ("the pain is mild", "the pain is severe"),
        ("I agree to the operation", "I refuse the operation"),
        ("breathe in for me", "breathe out for me"),
        ("my mother had a heart attack", "my father had a heart attack"),
        # Any form of the word, and any word for the same side.
        ("I started smoking last year", "I stopped smoking last year"),
        ("the swelling increased after that", "the swelling was reducing after that"),
        ("we are stopping the tablets", "we will start the tablets"),
        ("weight gain or fevers", "weight loss or fevers"),
        # One of three.
        ("it came on yesterday", "it came on today"),
        ("the pain is moderate", "the pain is severe"),
        # A prefix the transcriber split off still belongs to its word.
        ("his pulse was ir regular", "his pulse was regular"),
        ("he is a non smoker", "he is a smoker"),
        ("she is un able to walk", "she is able to walk"),
        # Two words that spell a third by chance are still themselves.
        ("your potassium may be low", "your potassium may be high"),
        # The other side is said elsewhere in the segment.
        ("the left arm is weaker than the right arm", "the right arm is weaker than the right arm"),
    ],
)
def test_a_word_is_not_replaced_by_its_opposite(original: str, proposed: str) -> None:
    assert judge_correction(original, proposed) == "opposite_finding"


@pytest.mark.parametrize("row", OPPOSITES)
def test_no_word_answers_a_question_both_ways(row: tuple[str, ...]) -> None:
    sides = [with_base_forms(side.split()) for side in row]
    assert sum(map(len, sides)) == len(frozenset().union(*sides))


@pytest.mark.parametrize(
    ("original", "proposed"),
    [
        ("I take amlodipine", "I take amitriptyline"),
        ("I take quinine for cramps", "I take quinidine for cramps"),
        ("take prednisolone in the morning", "take prednisone in the morning"),
        ("I take co codamol", "I take co-dydramol"),
        ("she has dysphagia", "she has dysphasia"),
        ("have you had palpitations", "have you had palpation"),
        # Not only by another listed term, and not by nothing.
        ("I take aspirin every day", "I take vitamins every day"),
        ("I take aspirin and metformin", "I take metformin"),
        # Every one of them, not the set of them.
        ("aspirin at night then ibuprofen then aspirin", "aspirin at night then ibuprofen then ibuprofen"),
    ],
)
def test_a_medicine_or_condition_said_stays_said(original: str, proposed: str) -> None:
    rejected: list[dict] = []
    transcript = {"segments": [{"id": 3, "text": original}]}
    assert merge_corrected_segments(transcript, [{"id": 3, "text": proposed}], rejected=rejected) == []
    assert transcript["segments"][0]["text"] == original
    assert [item["reason"] for item in rejected] == ["clinical_term_changed"]


@pytest.mark.parametrize(
    ("original", "proposed"),
    [
        # Repeated words, dropped stutters and restarts keep their order.
        ("the pain is in my chess and it goes to my left arm", "the pain is in my chest and it goes to my left arm"),
        ("I just want to to confirm your name and your age", "I just want to confirm your name and your age"),
        ("so you you said you have a headache on the the left side", "so you said you have a headache on the left side"),
        ("I do not take it in the morning and I do not take it at night",
         "I don't take it in the morning and I don't take it at night"),
        ("take 10mg at night and 5mg of para set a mole", "take 10 mg at night and 5 mg of paracetamol"),
        ("is there any history of high per tension or hypo tension", "is there any history of hypertension or hypotension"),
        ("hypo hypotension and high per kalaemia", "hypotension and hyperkalaemia"),
        ("a high potassium and hi per tension", "a high potassium and hypertension"),
        # An article is not what was said about anything.
        ("I had the pain in chest yesterday", "I had pain in the chest yesterday"),
        # Known limit: no rule here can tell this from a misheard word.
        ("Do you have any pain", "Do you have any rain"),
        # One side of a pair may be gained or dropped; only a swap is refused.
        ("the pain is on my write not my left", "the pain is on my right not my left"),
        ("right so the pain is in your left arm", "so the pain is in your left arm"),
        ("the pain is on the the left left side", "the pain is on the left side"),
        ("it is worse in the mourning than at night", "it is worse in the morning than at night"),
        # Another form of the word, or another word for the same side.
        ("it start two days ago", "it started two days ago"),
        ("it is worst in the evening", "it is worse in the evening"),
        # A prefix the transcriber split off.
        ("the scan was ab normal", "the scan was abnormal"),
        ("his pulse is ir regular", "his pulse is irregular"),
        ("I have been un well", "I have been unwell"),
        # Medicines and conditions: misspelled, split, repeated, UK and US spelling.
        ("he is on amlodopine five", "he is on amlodipine five"),
        ("I had hydro cortisone cream", "I had hydrocortisone cream"),
        ("I bought pseudo ephedrine", "I bought pseudoephedrine"),
        ("I take aspirin um aspirin every day", "I take aspirin every day"),
        ("you have anemia and hypoglycemia", "you have anaemia and hypoglycaemia"),
        ("I took amoxycillin and cephalexin", "I took amoxicillin and cefalexin"),
        ("she is a bit anemia", "she is a bit anaemic"),
        # Ordinary words that the corpus corrector protects are what a transcriber writes for a term.
        ("any inflation of the joints", "any inflammation of the joints"),
        ("did you have the influence a jab", "did you have the influenza jab"),
    ],
)
def test_an_asr_fix_in_place_is_still_applied(original: str, proposed: str) -> None:
    assert judge_correction(original, proposed) is None
