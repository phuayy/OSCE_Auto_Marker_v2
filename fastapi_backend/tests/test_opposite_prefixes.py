"""The corpus corrector never writes "hypo" where "hyper" was said, or the reverse.

They are opposite findings two letters apart, and a transcriber splits and
respells them ("hi per tension", "high po glycaemia"), so the rule is checked
over every such word the project knows, in every split, whichever of the two the
corpus lists.
"""
from __future__ import annotations

import pytest

from app.pipeline.medicine_names import CLINICAL_TERMS, stated_prefixes
from app.pipeline.transcript_correction import correct_segments
from app.repositories.corpus_repository import SEED_CORPORA

KINDS = ("hypo", "hyper")
OPPOSITE = {"hypo": "hyper", "hyper": "hypo"}
# As a transcriber splits each prefix, then respellings only the ear explains.
SPLITS = {
    "hypo": ["hypo ", "hy po ", "hi po ", "high po ", "hypo-", "hypo", "hy-po "],
    "hyper": ["hyper ", "hy per ", "hi per ", "high per ", "hyper-", "hyper", "hy-per "],
}
RESPELLINGS = {
    "hypo": ["hip o ", "high pole ", "hype o ", "hipo", "hippo ", "hi poe "],
    "hyper": ["hype are ", "higher per ", "high pair ", "hiper", "hipper ", "hi pur ", "hypre", "hypr", "hypor "],
}
FRAMES = ("she has {} now", "{}", "is it from the {} or not", "no hyper hypo {} at all")


def _known_words() -> set[str]:
    seeded = {word for _, terms in SEED_CORPORA for term in terms for word in term.casefold().split()}
    return {word for word in CLINICAL_TERMS | seeded if word.startswith(KINDS)}


REMAINDERS = sorted({word.removeprefix("hyper").removeprefix("hypo") for word in _known_words()})


def corrected(text: str, terms: list[str]) -> str:
    segments = [{"id": 0, "text": text}]
    correct_segments(segments, terms)
    return segments[0]["text"]


def _spellings(rest: str) -> list[str]:
    middle = len(rest) // 2
    return [rest, rest[:-1], f"{rest[:middle]} {rest[middle:]}", rest.replace("ension", "enshun"), rest[:1] + rest[2:]]


def test_the_sweep_covers_the_words_it_is_about() -> None:
    assert {"tension", "glycaemia", "thyroidism"} <= set(REMAINDERS)


@pytest.mark.parametrize("rest", REMAINDERS)
def test_no_split_or_respelling_is_rewritten_into_the_opposite(rest: str) -> None:
    opposites = []
    for said in KINDS:
        wrong = OPPOSITE[said]
        for terms in ([wrong + rest], [said + rest, wrong + rest], [wrong + rest, "tension", "ramipril"]):
            for prefix in SPLITS[said] + RESPELLINGS[said]:
                for spelled in _spellings(rest):
                    for frame in FRAMES:
                        text = frame.format(prefix + spelled)
                        result = corrected(text, terms)
                        if result.count(wrong) > text.count(wrong):
                            opposites.append(f"{terms}: {text} -> {result}")
    assert opposites == []


@pytest.mark.parametrize("rest", REMAINDERS)
def test_a_remainder_said_without_its_prefix_gains_none(rest: str) -> None:
    for kind in KINDS:
        for text in (f"her {rest} is fine", f"her {rest[:-1]} is fine"):
            assert corrected(text, [kind + rest]) == text


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("rest", REMAINDERS)
def test_a_split_prefix_is_still_joined_to_the_right_term(rest: str, kind: str) -> None:
    pair = [prefix + rest for prefix in KINDS]
    for prefix in SPLITS[kind]:
        for terms in ([kind + rest], pair):
            assert corrected(f"she has {prefix}{rest} now", terms) in (
                f"she has {kind}{rest} now",
                # Already the word, only joined by a hyphen.
                f"she has {kind}-{rest} now",
            ), (prefix, terms)


def test_a_refused_better_match_does_not_leave_the_opposite_standing() -> None:
    said = "My dad has hi per tension and takes ramipril."
    meant = "My dad has hypertension and takes ramipril."
    assert corrected(said, ["hypertension", "hypotension", "ramipril"]) == meant
    assert corrected(said, ["hypotension", "ramipril"]) == said


@pytest.mark.parametrize(
    ("text", "kinds"),
    [
        ("hypertension and hypoglycaemia", ["hyper", "hypo"]),
        ("hi per tension", ["hyper"]),
        ("high po thyroidism", ["hypo"]),
        ("hip o glycaemia", ["hypo"]),
        ("hype are ten shun", ["hyper"]),
        # Ordinary words that only start like a prefix.
        ("his hip operation", []),
        ("the hip or the knee", []),
        ("a high potassium", []),
        ("a high potential risk", []),
        ("high per the chart", []),
        ("a high power hospital", []),
        ("high pressure and high protein", []),
        ("hip ointment", []),
        ("the hippocampus", []),
        ("he is happy", []),
    ],
)
def test_a_prefix_is_read_only_where_it_is_one(text: str, kinds: list[str]) -> None:
    assert stated_prefixes(text.split()) == kinds
