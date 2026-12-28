"""The clean-up may not change what was said by moving words around, or by
swapping a finding for its opposite: every word count, negation and number can
survive a rewrite that says the reverse ("I don't drink, I smoke" -> "I drink,
I don't smoke"). An ASR error is a near-miss in place; it never moves a word."""
from __future__ import annotations

import pytest

from app.pipeline.llm_preprocess import judge_correction, merge_corrected_segments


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
        ("it is hypotension not hypertension", "it is hypertension not hypotension"),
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
        ("Do you have any pain", "Do you have any rain"),
    ],
)
def test_an_asr_fix_in_place_is_still_applied(original: str, proposed: str) -> None:
    assert judge_correction(original, proposed) is None
