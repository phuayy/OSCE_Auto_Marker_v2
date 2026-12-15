"""Locate and extract the embedded rubric ('Analytical Checklist') section from
a case-study PDF's text.

Dependency-free (stdlib ``re`` only) so it is importable both by the scorer
subprocess (``nvidia_osce_assessor.py``) and by unit tests under any interpreter.
"""
from __future__ import annotations

import re

# "PART 1." / "Part 2:" opening a heading in a combined marking guide.
_PART_PREFIX = r"part\s*\d+\s*[.:)\-\u2013]"

# Ordered regex markers that identify the start of the embedded rubric section.
# The first is the checklist's own heading, alone on its line ("Analytical
# Checklist", "PART 1. ANALYTICAL CHECKLIST"): a combined marking guide names
# the checklist earlier, in its examiner notes ("o Part 1 Analytical Checklist
# (mandatory)"), and the section must not start there. The next two are the
# unanchored forms; the last tolerates the header being split across a page
# boundary (e.g. "Analytical\n\n[Page 5]\nChecklist").
RUBRIC_SECTION_MARKERS: tuple[str, ...] = (
    rf"^[ \t]*(?:{_PART_PREFIX}\s*)?analytical\s+checklist[ \t]*$",
    r"analytical\s+checklist",
    r"gathering\s+information\s*/\s*introduction\s+yes\s+no",
    r"analytical(?:\s|\[page[^\]]*\])+checklist",
)

# A case-study PDF that yields fewer than this many characters of real text
# (after stripping the synthetic "[Page N]" markers) is treated as scanned/image
# only — extraction, not the rubric, is the problem.
MIN_EXTRACTABLE_TEXT_CHARS = 200

_PAGE_MARKER_RE = re.compile(r"\[page\s*\d+\]", flags=re.IGNORECASE)
# Where the checklist ends: its references, or -- in a combined marking guide --
# the next part's heading ("PART 2. OSCE RUBRICS") or the communication rubric's
# own title. Without the last two, the final criterion swallowed the whole
# communication rubric and the feedback samples after it.
_RUBRIC_SECTION_END_RE = re.compile(
    r"\breferences?\s*:"
    rf"|^[ \t]*{_PART_PREFIX}"
    r"|^[ \t]*(?:PHR\d{4}\s+)?(?:OSCE|COMMUNICATION)\s+RUBRICS?[ \t]*$",
    flags=re.IGNORECASE | re.MULTILINE,
)

# Words that turn the flag right after them into its opposite: "non-critical",
# "non critical", "not essential", "not a must-pass item", "isn't mandatory",
# "not considered critical". Only linking words may sit between "not" and the
# flag: in "Does not use jargon [CRITICAL CRITERIA]" the "not" is the
# criterion's own wording, and the tag still stands.
_NEGATION_BEFORE_FLAG_RE = re.compile(
    r"(?:\bnon[\s-]*|(?:\bnot|n['\u2019]t)\s+"
    r"(?:(?:a|an|the|be|been|being|considered|deemed|regarded|treated|classed|classified|as)\s+){0,2})$",
    flags=re.IGNORECASE,
)
_NEGATION_LOOKBEHIND_CHARS = 40


def split_case_study_context_and_rubric(case_study_text: str) -> tuple[str, str]:
    """Split case-study text into (clinical context, rubric section).

    Returns ``(full_text, "")`` when no rubric marker is found, so callers can
    detect the missing-rubric condition and surface an actionable error.
    """
    full_text = str(case_study_text or "").strip()
    if not full_text:
        return "", ""

    rubric_start_index = -1
    for pattern in RUBRIC_SECTION_MARKERS:
        marker_match = re.search(pattern, full_text, flags=re.IGNORECASE | re.MULTILINE)
        if marker_match:
            rubric_start_index = marker_match.start()
            break

    if rubric_start_index < 0:
        return full_text, ""

    case_context = full_text[:rubric_start_index].strip()
    rubric_end_index = len(full_text)
    # Searched from the end of the marker, so "PART 1. ANALYTICAL CHECKLIST"
    # does not end the section it opens.
    end_match = _RUBRIC_SECTION_END_RE.search(full_text, marker_match.end())
    if end_match:
        rubric_end_index = end_match.start()
    rubric_section = full_text[rubric_start_index:rubric_end_index].strip()

    return case_context, rubric_section


def extractable_text(text: str) -> str:
    """The document's real text: the synthetic "[Page N]" markers removed."""
    return _PAGE_MARKER_RE.sub(" ", str(text or "")).strip()


def has_extractable_text(text: str) -> bool:
    """False for a scanned/image-only PDF: too little text for any parser, or
    any model, to read a rubric from."""
    return len(extractable_text(text)) >= MIN_EXTRACTABLE_TEXT_CHARS


def locate_phrase(text: str, phrase: str) -> int | None:
    """Start index of ``phrase`` in ``text``, matched case-insensitively and
    tolerant of any whitespace (PDF line breaks) between its words."""
    words = str(phrase or "").split()
    if not words:
        return None
    match = re.search(r"\s+".join(re.escape(word) for word in words), str(text or ""), flags=re.IGNORECASE)
    return match.start() if match else None


def affirmed_flags(text: str, flag: re.Pattern[str], start: int = 0, end: int | None = None) -> list[re.Match[str]]:
    """The matches of ``flag`` in ``text[start:end]`` that the words just before
    them, within that range, do not negate ("non-critical", "not essential").

    Offsets stay absolute, so a caller can pass the whole document with one
    item's bounds and the negation look-behind never reaches into the item above.
    """
    end = len(text) if end is None else end
    return [
        match
        for match in flag.finditer(text, start, end)
        if _NEGATION_BEFORE_FLAG_RE.search(text, max(start, match.start() - _NEGATION_LOOKBEHIND_CHARS), match.start())
        is None
    ]


def diagnose_missing_rubric_section(case_study_text: str) -> str:
    """Return an actionable explanation for why the rubric could not be located.

    Distinguishes the three real-world causes so the operator knows what to do:
    a scanned/image PDF, a wrong/unrelated PDF, or a present-but-unparseable
    rubric header.
    """
    body = extractable_text(case_study_text)

    if len(body) < MIN_EXTRACTABLE_TEXT_CHARS:
        return (
            "The case-study PDF yielded almost no extractable text "
            f"({len(body)} chars), so it is most likely a scanned/image-only PDF. "
            "Re-export it as a text-based PDF (or run OCR) before scoring."
        )

    lower = body.lower()
    if "analytical" in lower or "checklist" in lower:
        return (
            "The case-study PDF contains rubric-like wording but the "
            "'Analytical Checklist' section header could not be located "
            "(it may be reordered, reformatted, or split by the PDF layout). "
            "Confirm the rubric table is intact at the end of the document."
        )

    headings = [
        line.strip()
        for line in body.splitlines()
        if 3 <= len(line.strip()) <= 60 and line.strip()[:1].isupper()
    ]
    sample = "; ".join(headings[-8:]) or "none detected"
    return (
        "No embedded rubric ('Analytical Checklist') section was found. The "
        "case-study PDF must contain the rubric at the end; you may have uploaded "
        "the wrong file (e.g. the standalone rubric PDF or an unrelated document). "
        f"Section headings detected near the end: {sample}."
    )
