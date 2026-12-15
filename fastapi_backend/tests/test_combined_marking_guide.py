"""A combined marking guide: station script, examiner notes, PART 1 content
checklist, PART 2 communication rubric and PART 3 feedback samples in one PDF.

Both readers used to take more than their own part. The content checklist ran
to the end of the document (only "References:" ended it), so its last criterion
swallowed the whole communication rubric -- and, through the pass rule's "MEET
ALL CRITICAL CRITERIA", was flagged critical. The communication parser kept the
first "1." it saw, so its criteria were the station script's numbered list.
The text below follows the layout pypdf extracts from such a guide.
"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import parse_communication_rubric as parser  # noqa: E402
from content_marking import extract_rubric_criteria_from_case_study_rubric  # noqa: E402
from rubric_section import split_case_study_context_and_rubric  # noqa: E402

from app.domain.communication_rubric import rubric_quality_issues  # noqa: E402

COMBINED_GUIDE = """[Page 1]
DESCRIPTION OF THE STATION
1. Students roleplay as community pharmacists.
2. A simulated patient presents with a problem.

[Page 4]
Marking Guide
NOTE TO EXAMINERS
1. All marking components are included in the Google Form.
2. The marking form is structured as follows:
○ Part 1 Analytical Checklist (mandatory)
Drop-down options: Yes, No
○ Part 2 OSCE Rubric (mandatory)
3. The station mark is calculated from Part 1 (Analytical Checklist) and Part 2 (OSCE Rubric).

[Page 5]
PART 1. ANALYTICAL CHECKLIST
GATHERING INFORMATION/ INTRODUCTION YES NO
1. Asks about the duration of the symptoms.
2. [CRITICAL CRITERIA] Recommends any ONE of the following: Loperamide OR
Diphenoxylate/Atropine
MONITORING/FOLLOW-UP YES NO
3. Advises the patient to seek medical attention if their symptoms do not improve.
TO PASS, STUDENT MUST SCORE ≥2 (OUT OF 3 POINTS) & MEET ALL CRITICAL CRITERIA.
5

[Page 6]
Monash University PHR1012 OSCE 2026
PART 2. OSCE RUBRICS
CRITERIA
PERFORMANCE INDICATORS FOR EACH CRITERION*
Communication
effectiveness
1. Displays behaviours appropriate
to a health professional and reinforce/enhance
communicative effectiveness.
• Greets audience and establishes rapport
• Uses written information to reinforce and supplement communicative effectiveness (When applicable)
2. Communication is easily
understood.
• Uses concise, easily understood language
Application of
interpersonal
communication
to address
problems
3.Elicits information effectively.
• Uses open and closed questioning technique
• Confirms list and screens for further problems
*For each criterion, student will score
● 3 marks if student demonstrated the criteria ALL OF THE TIME
● 0 mark if student demonstrated the criteria NONE OF THE TIME
6
Monash University PHR1012 OSCE 2026
PART 3. SAMPLE KEEP-START-STOP
Keep:
● Keep up your thorough history taking
"""


def test_checklist_starts_at_its_heading_not_the_examiner_notes() -> None:
    context, rubric = split_case_study_context_and_rubric(COMBINED_GUIDE)
    assert rubric.startswith("PART 1. ANALYTICAL CHECKLIST")
    assert "NOTE TO EXAMINERS" in context


def test_checklist_ends_at_the_next_part() -> None:
    _context, rubric = split_case_study_context_and_rubric(COMBINED_GUIDE)
    assert "TO PASS" in rubric
    assert "OSCE RUBRICS" not in rubric
    assert "Greets audience" not in rubric
    assert "KEEP-START-STOP" not in rubric


def test_last_content_criterion_stops_at_the_pass_rule_and_is_not_critical() -> None:
    _context, rubric = split_case_study_context_and_rubric(COMBINED_GUIDE)
    assert extract_rubric_criteria_from_case_study_rubric(rubric) == [
        {"label": "Asks about the duration of the symptoms", "is_critical": False},
        {
            "label": "Recommends any ONE of the following: Loperamide OR Diphenoxylate/Atropine",
            "is_critical": True,
        },
        {
            "label": "Advises the patient to seek medical attention if their symptoms do not improve",
            "is_critical": False,
        },
    ]


def test_communication_rubric_is_read_from_its_own_part() -> None:
    payload = parser.parse_rubric_text(COMBINED_GUIDE)
    assert rubric_quality_issues(payload) == []
    criteria = payload["criteria"]
    assert [c["id"] for c in criteria] == [1, 2, 3]
    assert criteria[0]["label"] == (
        "Displays behaviours appropriate to a health professional and reinforce/enhance "
        "communicative effectiveness."
    )
    assert criteria[0]["section"] == "Communicative effectiveness"
    # "3.Elicits" has no space after the number.
    assert criteria[2]["label"] == "Elicits information effectively."
    assert criteria[2]["section"] == "Application of interpersonal communication to address problems"
    assert criteria[2]["indicators"] == [
        "Uses open and closed questioning technique",
        "Confirms list and screens for further problems",
    ]
    assert payload["notes"].startswith("*For each criterion, student will score")
    assert "KEEP-START-STOP" not in payload["notes"]


def test_section_words_inside_a_criterion_are_kept() -> None:
    """Only a header before a criterion's number is a header; the same words in
    an indicator are its wording (they used to be deleted from it)."""
    payload = parser.parse_rubric_text(COMBINED_GUIDE)
    indicators = payload["criteria"][0]["indicators"]
    assert indicators == [
        "Greets audience and establishes rapport",
        "Uses written information to reinforce and supplement communicative effectiveness (When applicable)",
    ]
    # Header text never lands in the indicators of the criterion before it.
    assert payload["criteria"][1]["indicators"] == ["Uses concise, easily understood language"]


def test_standalone_rubric_shape_still_parses() -> None:
    text = (
        "PHR1012 COMMUNICATION RUBRICS\nCRITERIA\n"
        "Communicative effectiveness 1. Student displays behaviours.\n"
        "• Greets audience\n"
        "2. Communication is concise.\n• Uses concise language\n"
        "Application of interpersonal communication to\naddress problems\n"
        "3. Student elicits information.\n• Uses open questions\n"
        "Notes:\n3 marks: ALL\n"
    )
    payload = parser.parse_rubric_text(text)
    assert payload["title"] == "PHR1012 COMMUNICATION RUBRICS"
    assert [(c["id"], c["section"], c["label"], c["indicators"]) for c in payload["criteria"]] == [
        (1, "Communicative effectiveness", "Student displays behaviours.", ["Greets audience"]),
        (2, "Communicative effectiveness", "Communication is concise.", ["Uses concise language"]),
        (
            3,
            "Application of interpersonal communication to address problems",
            "Student elicits information.",
            ["Uses open questions"],
        ),
    ]
    assert payload["notes"] == "3 marks: ALL"
