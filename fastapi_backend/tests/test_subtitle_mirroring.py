"""Mirroring a correction into the subtitle file touches cue text, whole words only.

The corrected transcript's log is replayed onto the SRT/VTT the player shows.
A raw ``str.replace`` turned "investigations" into "investigationss" (the
correction "investigation" -> "investigations" matched inside it), every
"never" / "every" into "nfever" / "fevery", and the LLM preprocessor's
"1,000" -> "1000" into a broken SRT timing line.
"""
from __future__ import annotations

from pathlib import Path

from app.pipeline.llm_preprocess import diff_replacements
from app.pipeline.transcript_correction import apply_replacements_to_file


def test_a_correction_is_not_replayed_inside_a_longer_word(tmp_path: Path) -> None:
    srt = tmp_path / "s.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nHave you had any investigation done\n\n"
        "2\n00:00:02,000 --> 00:00:04,000\nWe will order investigations today\n",
        encoding="utf-8",
    )
    log = [{"original": "investigation", "corrected": "investigations"}]
    assert apply_replacements_to_file(srt, log) is True
    out = srt.read_text(encoding="utf-8")
    assert "investigationss" not in out
    assert "Have you had any investigations done" in out


def test_a_short_correction_leaves_words_that_contain_it(tmp_path: Path) -> None:
    vtt = tmp_path / "s.vtt"
    vtt.write_text(
        "WEBVTT\n\n00:00.000 --> 00:02.000\nHave you fevar had this\n\n"
        "00:02.000 --> 00:04.000\nI never smoke, fevarish every day\n",
        encoding="utf-8",
    )
    apply_replacements_to_file(vtt, [{"original": "fevar", "corrected": "fever"}])
    out = vtt.read_text(encoding="utf-8")
    assert "Have you fever had this" in out
    assert "fevarish" in out


def test_timing_lines_are_never_rewritten(tmp_path: Path) -> None:
    srt = tmp_path / "s.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nI take 1,000 milligrams a day\n",
        encoding="utf-8",
    )
    replacements = diff_replacements("I take 1,000 milligrams a day", "I take 1000 milligrams a day")
    apply_replacements_to_file(srt, replacements)
    out = srt.read_text(encoding="utf-8")
    assert "00:00:01,000 --> 00:00:04,000" in out
    assert "I take 1000 milligrams a day" in out
