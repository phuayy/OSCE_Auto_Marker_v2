"""``TRANSCRIPT_HALLUCINATION_DROP`` removes a segment only on evidence a real
speaker does not give. "Thank you.", "Goodbye." and "No, no, no, that is fine"
are things people say in a station: on their own they are flagged, never
deleted, whatever engine wrote them (Cohere Transcribe reports no confidence,
so it lost every one)."""
from __future__ import annotations

import pytest

from app.pipeline import hallucination_filter
from app.pipeline.hallucination_filter import screen_segments


def screened(text: str, **extra) -> tuple[bool, dict | None]:
    """(was the line kept, its flag record) with drop mode on, among real speech."""
    segments = [
        {"id": 1, "text": "What brings you in today?"},
        {"id": 2, "text": text, **extra},
        {"id": 3, "text": "Does the pain go anywhere else?"},
    ]
    kept, flags = screen_segments(segments, drop=True)
    return 2 in [segment["id"] for segment in kept], flags[0] if flags else None


@pytest.mark.parametrize("confidence", [{}, {"avgLogprob": -0.15}])
@pytest.mark.parametrize(
    "text", ["Thank you.", "Goodbye.", "Bye bye.", "Mm.", "Um", "You?", "Music.", "No, no, no, that is fine.", "No no no no no no.", "I'm sorry. " * 4]
)
def test_a_line_people_say_is_flagged_but_kept(text: str, confidence: dict) -> None:
    kept, flag = screened(text, **confidence)
    assert kept
    assert flag is not None and flag["action"] == "flagged"


@pytest.mark.parametrize(
    ("text", "extra"),
    [
        ("Thank you.", {"avgLogprob": -1.4}),
        ("No, no, no, that is fine.", {"avgLogprob": -1.4}),
        ("I understand, that must be difficult for you.", {"avgLogprob": -1.4}),
        ("Thank you for watching!", {}),
        ("Subtitles by the Amara.org community", {}),
        ("I understand. " * 8, {}),
        # Loops too short to compress well, and labels no speaker says.
        ("you " * 10, {}),
        ("No, " * 12, {}),
        ("[Music]", {}),
        ("(silence)", {}),
        ("*applause*", {"avgLogprob": -0.15}),
        ("Applause.", {}),
        ("Background noise", {}),
    ],
)
def test_a_hallucination_is_still_dropped(text: str, extra: dict) -> None:
    kept, flag = screened(text, **extra)
    assert not kept
    assert flag is not None and flag["action"] == "dropped"


def test_every_subtitle_phrase_is_a_filler_phrase() -> None:
    assert hallucination_filter.SUBTITLE_PHRASES < hallucination_filter.FILLER_PHRASES
