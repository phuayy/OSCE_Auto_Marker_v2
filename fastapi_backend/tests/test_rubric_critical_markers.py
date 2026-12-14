"""A critical flag stands only on what the document says about that item.

A critical "No" fails the whole content sheet, so neither rubric reader may
flag an item the rubric calls non-critical. Both used to read a marker word as
a flag whatever surrounded it: the LLM fallback's check accepted a model's
critical claim on "(non-critical)" and "Not essential", the deterministic
parser flagged "[NON-CRITICAL CRITERIA]", and the fallback's look-behind read
the previous item's marker when two items shared a line, while a dash between
a marker and its own label was read as the start of another item. Cached
extractions made by those rules must not outlive them.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import case_study_rubric  # noqa: E402
import rubric_llm_fallback as fb  # noqa: E402

WASH = "Washes hands before the examination"
IDENTITY = "Confirms the identity of the patient"
CREAM = "Advises the patient not to stop the cream early"

PREAMBLE = (
    "[Page 1]\nCase study: a farm worker asks the pharmacist about an itchy, peeling rash "
    "between the toes. The student takes a focused history, explains the likely cause and "
    "counsels the patient on treatment and prevention in plain language.\n\n"
)


class FakeRouter:
    def __init__(self, reply):
        self.reply = reply

    def resolved_targets(self):
        return ["fake:model"]

    def complete(self, request, validate=None):
        content = json.dumps(self.reply)
        if validate is not None:
            validate(content)
        return SimpleNamespace(content=content, model="fake-model", provider_id="fake")


def llm_document(*items: str) -> str:
    """A layout the deterministic parser does not know, so only the LLM reads it."""
    return PREAMBLE + "[Page 3]\nMarking guide for examiners\n" + "\n".join(items) + "\nPass mark 60 percent.\n"


def claims_all_critical(*labels: str) -> dict:
    return {
        "rubric_start_quote": "Marking guide for examiners",
        "criteria": [{"label": label, "is_critical": True} for label in labels],
    }


def extract(document: str, reply: dict):
    return fb.extract_rubric_with_llm("content", document, router=FakeRouter(reply))


@pytest.fixture(autouse=True)
def _fallback_enabled(monkeypatch):
    monkeypatch.delenv(fb.FALLBACK_ENV_VAR, raising=False)


# --- the LLM fallback's check of a model's critical claim -----------------------


@pytest.mark.parametrize(
    "washing_item",
    [
        f"1. {WASH} (non-critical)",
        f"1. {WASH} (non critical)",
        f"1. {WASH} (non-essential)",
        f"1. {WASH}. Not essential for this station.",
        f"1. {WASH} (not mandatory)",
        f"1. {WASH} (not a must-pass item)",
        f"1. {WASH} (not considered critical)",
        f"1. [NON-CRITICAL CRITERIA] {WASH}",
    ],
)
def test_a_negated_marker_does_not_back_a_critical_claim(washing_item: str) -> None:
    document = llm_document(washing_item, f"2. {IDENTITY} (critical)", f"3. {CREAM} (essential)")

    result = extract(document, claims_all_critical(WASH, IDENTITY, CREAM))

    # The two genuinely flagged items keep their flag; "not to stop" in item 3
    # is the item's own wording, not a negated marker.
    assert [c["is_critical"] for c in result.payload["criteria"]] == [False, True, True]
    assert len(result.warnings) == 1 and WASH in result.warnings[0]


def test_the_audit_reproduction_keeps_only_the_items_the_document_flags() -> None:
    document = PREAMBLE + (
        "Station rubric\n"
        "1. Washes hands before examination (non-critical)\n"
        "2. Introduces self and confirms patient identity\n"
        "3. Obtains consent. Not essential for this station.\n"
        "4. Checks allergies\n"
        "5. Explains the procedure (essential)\n"
    )
    labels = (
        "Washes hands before examination",
        "Introduces self and confirms patient identity",
        "Obtains consent",
        "Checks allergies",
        "Explains the procedure",
    )

    result = extract(document, claims_all_critical(*labels))

    assert [c["is_critical"] for c in result.payload["criteria"]] == [False, False, False, False, True]


def test_the_previous_items_marker_on_the_same_line_does_not_back_a_claim() -> None:
    document = llm_document(f"1. {WASH} (critical) 2. {IDENTITY} 3. {CREAM}")

    result = extract(document, claims_all_critical(WASH, IDENTITY, CREAM))

    assert [c["is_critical"] for c in result.payload["criteria"]] == [True, False, False]


def test_a_marker_before_the_label_on_its_own_item_still_backs_the_claim() -> None:
    document = llm_document(f"1. {WASH} 2. [CRITICAL CRITERIA] {IDENTITY} 3. {CREAM}")

    result = extract(document, claims_all_critical(WASH, IDENTITY, CREAM))

    assert [c["is_critical"] for c in result.payload["criteria"]] == [False, True, False]


@pytest.mark.parametrize(
    "washing_item",
    [
        f"1. CRITICAL - {WASH}",
        f"1. [CRITICAL CRITERIA] - {WASH}",
        f"1. {WASH} - critical",
        f"1. {WASH} - essential for this station",
    ],
)
def test_a_marker_set_off_from_its_label_by_a_dash_backs_the_claim(washing_item: str) -> None:
    """A dash inside one item separates its marker from its label; it does not
    start another item."""
    document = llm_document(washing_item, f"2. {IDENTITY}", f"3. {CREAM}")

    result = extract(document, claims_all_critical(WASH, IDENTITY, CREAM))

    assert [c["is_critical"] for c in result.payload["criteria"]] == [True, False, False]


def test_a_bullet_glyph_on_a_shared_line_still_ends_the_item_before_it() -> None:
    document = llm_document(f"\u2022 {WASH} (critical) \u2022 {IDENTITY} \u2022 {CREAM}")

    result = extract(document, claims_all_critical(WASH, IDENTITY, CREAM))

    assert [c["is_critical"] for c in result.payload["criteria"]] == [True, False, False]


# --- the deterministic parser ---------------------------------------------------


def deterministic_case(tmp_path: Path, first_item: str) -> Path:
    path = tmp_path / "case.txt"
    path.write_text(
        PREAMBLE
        + "[Page 4]\nAnalytical Checklist\nGATHERING INFORMATION/ INTRODUCTION YES NO\n"
        + f"1. {first_item}\n"
        + "2. [CRITICAL CRITERIA] Recommends a topical antifungal\n"
        + "3. Counsels on how to apply the chosen product\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    "first_item",
    [
        f"[NON-CRITICAL CRITERIA] {WASH}",
        f"{WASH} (non-critical criteria)",
        f"{WASH} (non critical criteria)",
        f"{WASH} (not a critical criteria)",
    ],
)
def test_the_deterministic_parser_reads_a_negated_tag_as_not_critical(tmp_path: Path, first_item: str) -> None:
    rubric = case_study_rubric.load_case_study_rubric(deterministic_case(tmp_path, first_item))

    assert rubric.method == "deterministic"
    assert [c["is_critical"] for c in rubric.criteria] == [False, True, False]


@pytest.mark.parametrize(
    "first_item",
    [
        "Does not use jargon [CRITICAL CRITERIA]",
        "Must not prescribe penicillin critical criteria",
        "Doesn't reassure falsely [CRITICAL CRITERIA]",
    ],
)
def test_a_criterion_worded_as_a_prohibition_keeps_its_tag(tmp_path: Path, first_item: str) -> None:
    """"not" in the criterion's own wording is what the student must avoid,
    not a negation of the tag after it."""
    rubric = case_study_rubric.load_case_study_rubric(deterministic_case(tmp_path, first_item))

    assert [c["is_critical"] for c in rubric.criteria] == [True, True, False]


def test_a_heading_naming_non_critical_criteria_does_not_unflag_the_tagged_item_above_it(tmp_path: Path) -> None:
    """The parser reads everything up to the next number as one item, so a
    section heading lands on the item before it. A negated marker there must
    not cancel that item's own tag."""
    path = deterministic_case(tmp_path, f"[CRITICAL CRITERIA] {WASH}\nNON-CRITICAL CRITERIA")

    rubric = case_study_rubric.load_case_study_rubric(path)

    assert [c["is_critical"] for c in rubric.criteria] == [True, True, False]


# --- extractions cached under the old rules are not reused ----------------------


def _cache_entry(digest: str, extractor_version: str, criteria: list[dict], extraction: dict) -> dict:
    """An entry in the shape ``case_study_rubric`` publishes."""
    return {
        "schema": case_study_rubric.CACHE_SCHEMA,
        "extractorVersion": extractor_version,
        "digest": digest,
        "criteriaCount": len(criteria),
        "criteria": criteria,
        "rubricSectionText": "\n".join(f"{i}. {c['label']}" for i, c in enumerate(criteria, start=1)),
        "contextText": PREAMBLE,
        "extraction": extraction,
    }


def test_a_deterministic_entry_cached_before_negation_was_read_is_not_reused(tmp_path: Path) -> None:
    path = deterministic_case(tmp_path, f"[NON-CRITICAL CRITERIA] {WASH}")
    cache = tmp_path / "cache"
    cache.mkdir()
    digest = case_study_rubric.file_digest(path)
    # What the parser before this fix published for these bytes.
    stale = [
        {"label": f"{WASH} [NON-CRITICAL CRITERIA]", "is_critical": True},
        {"label": "Recommends a topical antifungal", "is_critical": True},
        {"label": "Counsels on how to apply the chosen product", "is_critical": False},
    ]
    (cache / f"case-study-rubric-v1-{digest}.json").write_text(
        json.dumps(_cache_entry(digest, "case-study-rubric-v1", stale, {"method": "deterministic"})),
        encoding="utf-8",
    )

    rubric = case_study_rubric.load_case_study_rubric(path, cache_dir=cache)

    assert [c["is_critical"] for c in rubric.criteria] == [False, True, False]


def test_an_llm_entry_validated_before_negation_was_read_is_re_extracted(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "case.txt"
    path.write_text(
        llm_document(f"{WASH} (non-critical)", f"{IDENTITY} (critical)", f"{CREAM}"),
        encoding="utf-8",
    )
    cache = tmp_path / "cache"
    digest = case_study_rubric.file_digest(path)
    entry = case_study_rubric.entry_path(cache, digest)
    entry.parent.mkdir(parents=True)
    # Accepted by the validator before this fix ("rubric-extraction-v2").
    stale = [
        {"label": WASH, "is_critical": True},
        {"label": IDENTITY, "is_critical": True},
        {"label": CREAM, "is_critical": False},
    ]
    extraction = {"method": "llm", "model": "m", "provider": "p", "prompt_version": "rubric-extraction-v2", "warnings": []}
    entry.write_text(
        json.dumps(_cache_entry(digest, case_study_rubric.EXTRACTOR_VERSION, stale, extraction)),
        encoding="utf-8",
    )
    reply = {
        "rubric_start_quote": "Marking guide for examiners",
        "criteria": [
            {"label": WASH, "is_critical": True},
            {"label": IDENTITY, "is_critical": True},
            {"label": CREAM, "is_critical": False},
        ],
    }
    monkeypatch.setattr(fb, "build_router_from_env", lambda: FakeRouter(reply))

    rubric = case_study_rubric.load_case_study_rubric(path, cache_dir=cache)

    assert rubric.method == "llm"
    assert [c["is_critical"] for c in rubric.criteria] == [False, True, False]


def test_an_llm_entry_that_read_a_dash_as_a_new_item_is_re_extracted(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "case.txt"
    path.write_text(llm_document(f"1. CRITICAL - {WASH}", f"2. {IDENTITY}", f"3. {CREAM}"), encoding="utf-8")
    cache = tmp_path / "cache"
    digest = case_study_rubric.file_digest(path)
    entry = case_study_rubric.entry_path(cache, digest)
    entry.parent.mkdir(parents=True)
    # What the validator before this fix ("rubric-extraction-v3") kept: the
    # flag downgraded, because the dash cut the marker off from its label.
    stale = [
        {"label": WASH, "is_critical": False},
        {"label": IDENTITY, "is_critical": False},
        {"label": CREAM, "is_critical": False},
    ]
    extraction = {"method": "llm", "model": "m", "provider": "p", "prompt_version": "rubric-extraction-v3", "warnings": []}
    entry.write_text(
        json.dumps(_cache_entry(digest, case_study_rubric.EXTRACTOR_VERSION, stale, extraction)),
        encoding="utf-8",
    )
    monkeypatch.setattr(fb, "build_router_from_env", lambda: FakeRouter(claims_all_critical(WASH, IDENTITY, CREAM)))

    rubric = case_study_rubric.load_case_study_rubric(path, cache_dir=cache)

    assert rubric.method == "llm"
    assert [c["is_critical"] for c in rubric.criteria] == [True, False, False]
