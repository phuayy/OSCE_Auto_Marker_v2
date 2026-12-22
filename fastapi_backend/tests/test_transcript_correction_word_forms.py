"""A protected word is protected in every form it is said in, and the closest
corpus term wins a window, not the longest.

The protected-word guard used to compare exact tokens, so an adjective, a
possessive or a hyphenated spelling of a protected word slipped past it and
was rewritten into the opposite finding: "hypoglycaemic" became a corpus's
"hyperglycaemia". And the corrector tried terms longest first, so a corpus
listing both members of a pair still gave a window to the longer one.
"""
from __future__ import annotations

import pytest

from app.pipeline.transcript_correction import correct_segments


def corrected(text: str, terms: list[str]) -> tuple[str, list[dict]]:
    segments = [{"id": 0, "text": text}]
    log = correct_segments(segments, terms)
    return segments[0]["text"], log


@pytest.mark.parametrize(
    "terms, said",
    [
        (["hyperglycaemia"], "Have you had any hypoglycaemic episodes"),
        (["hyperglycaemia"], "the hypoglycaemia's symptoms"),
        (["hyperglycaemia"], "any hypo-glycaemia"),
        (["hyperglycaemia"], "any hypo glycaemia"),
        (["hyperkalaemia"], "she was hypokalaemic"),
        (["hyperkalemia"], "she was hypokalemic"),
        (["quinidine"], "the quinine's side effects"),
        (["quinidine"], "the quinine\u2019s side effects"),
    ],
)
def test_an_inflected_possessive_or_hyphenated_protected_word_is_left_as_said(terms, said) -> None:
    text, log = corrected(said, terms)
    assert text == said, log
    assert log == []


@pytest.mark.parametrize(
    "terms, said",
    [
        (["hypoglycaemia", "hyperglycaemia"], "Any hypoglycaemic episodes"),
        (["hypoglycemia", "hyperglycemia"], "Any hypoglycemic episodes"),
        (["hyperthyroid", "hypothyroid"], "she is hypothyroyd"),
        (["hyperthyroid", "hypothyroid"], "she is hypo thyroid"),
    ],
)
def test_the_closest_term_wins_a_window_not_the_longest(terms, said) -> None:
    text, log = corrected(said, terms)
    assert "hyper" not in text.casefold(), log


def test_a_misspelling_of_the_longer_term_still_goes_to_the_longer_term() -> None:
    text, _ = corrected("she is hyperthyroyd", ["hyperthyroid", "hypothyroid"])
    assert text == "she is hyperthyroid"


def test_a_protected_word_named_by_the_term_still_corrects_its_neighbour() -> None:
    text, _ = corrected("Start insulin glar jean tonight", ["insulin glargine"])
    assert text == "Start insulin glargine tonight"
