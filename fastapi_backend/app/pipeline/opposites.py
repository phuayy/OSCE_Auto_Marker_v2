"""Words that state opposite things a mark or a diagnosis can turn on.

"Left" and "right", "before" and "after", "started" and "stopped" survive every
check on how much of a sentence changed: one word for one word, often a letter or
two apart. ``llm_preprocess`` reads both texts through ``stated_sides`` and refuses
a correction that puts one side where another was said.

Many of these words have a second meaning ("right, so", "well, I", "it lasts"), so
one on its own proves nothing: only a swap counts, never a word gained or dropped.
That is also why a word may stand in several rows. A side is listed when a clean-up
model could plausibly write it for the other one, with the common words for the
same side beside it: left out, a swap that also changes the wording ("increased" ->
"reduced") would pass. Regular endings need no entry (``base_form``); irregular
forms do. Pronouns are left out on purpose: "he" for "she" is a common mishearing,
and who is meant is plain from the rest of the consultation. Negations have a check
of their own.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from app.pipeline.medicine_names import read_words, stated_prefixes
from app.pipeline.ordinary_words import base_form, with_base_forms

# One question ("which side?"), one string per answer to it.
Row = tuple[str, ...]

OPPOSITES: tuple[Row, ...] = (
    # Where
    ("left", "right"),
    ("up upper upward top", "down lower downward bottom"),
    ("above", "below beneath"),
    ("over", "under"),
    ("front anterior", "back behind posterior"),
    ("in inside inner internal inward", "out outside outer external outward"),
    ("inhale inspiration inspiratory", "exhale expiration expiratory"),
    ("inpatient", "outpatient"),
    ("on", "off"),
    ("medial", "lateral"),
    ("proximal", "distal"),
    ("unilateral", "bilateral"),
    ("abduct abduction", "adduct adduction"),
    ("flex flexion", "extend extension"),
    ("systolic", "diastolic"),
    # When
    ("before prior", "after afterwards"),
    ("first", "last previous", "next"),
    ("early earlier earliest", "late later latest"),
    ("yesterday", "today", "tomorrow"),
    ("morning", "afternoon", "evening night tonight"),
    ("day daytime daily", "night nighttime"),
    ("sudden", "gradual"),
    ("acute", "chronic"),
    ("constant continuous", "intermittent"),
    ("always", "often frequent", "sometimes occasional", "rare seldom infrequent"),
    # Start, stop and change
    (
        "start begin began begun beginning commence",
        "continue",
        "stop stopped finish end quit cease discontinue",
    ),
    (
        "increase raise rise rising rose risen elevate",
        "decrease reduce reduction lower fall fell fallen drop dropped decline",
    ),
    ("more", "less fewer"),
    ("most", "least"),
    ("gain", "lose losing lost loss"),
    ("better best improve improvement", "worse worst worsen deteriorate deterioration"),
    # How much, and of what kind
    ("high", "low lower"),
    ("mild", "moderate", "severe"),
    ("minor", "major"),
    ("strong strength", "weak weakness"),
    ("fast quick rapid", "slow"),
    ("long", "short"),
    ("heavy", "light"),
    ("thick", "thin"),
    ("hot warm", "cold cool"),
    ("wet productive", "dry"),
    ("hard", "soft"),
    ("tight", "loose"),
    ("sharp", "dull"),
    ("full", "empty"),
    ("open", "close"),
    ("constipation constipated", "diarrhoea diarrhea"),
    # Whether it is there, and whether it is well
    ("present", "absent"),
    ("positive", "negative"),
    ("normal", "abnormal"),
    ("benign", "malignant cancerous"),
    ("good", "bad"),
    ("well", "unwell"),
    ("healthy", "unhealthy"),
    ("safe", "unsafe dangerous"),
    ("correct right", "incorrect wrong"),
    ("regular", "irregular"),
    ("typical", "atypical"),
    ("usual", "unusual"),
    ("likely", "unlikely"),
    ("possible", "impossible"),
    ("complete", "incomplete"),
    ("active", "inactive"),
    ("overactive", "underactive"),
    ("conscious", "unconscious"),
    ("symptomatic", "asymptomatic"),
    ("continent", "incontinent"),
    ("painful", "painless"),
    ("comfortable", "uncomfortable"),
    ("steady", "unsteady"),
    ("able", "unable"),
    ("aware", "unaware"),
    ("controlled", "uncontrolled"),
    ("explained", "unexplained"),
    ("changed", "unchanged"),
    ("treated", "untreated"),
    ("protected", "unprotected"),
    ("vaccinated", "unvaccinated"),
    ("smoker", "nonsmoker"),
    ("compliant", "noncompliant"),
    # Consent and report
    ("agree agreement accept consent", "disagree disagreement refuse refusal decline"),
    ("admit report", "deny denied"),
    ("remember", "forget forgot forgotten"),
    # Whose history
    ("mother mum mom", "father dad", "sister", "brother"),
    ("male", "female"),
)

_PREFIXES: Row = ("hypo", "hyper")


def _index(rows: Iterable[Row]) -> dict[str, dict[Row, str]]:
    index: dict[str, dict[Row, str]] = defaultdict(dict)
    for row in rows:
        for side in row:
            for form in with_base_forms(side.split()):
                index[form][row] = side
    return dict(index)


_SIDES_BY_FORM = _index(OPPOSITES)


def _sides_of(word: str) -> dict[Row, str]:
    return _SIDES_BY_FORM.get(word) or _SIDES_BY_FORM.get(base_form(word), {})


def stated_sides(words: list[str]) -> dict[Row, list[str]]:
    """The sides the words take on each row they speak to, in order said.

    Where two words spell one ("un well"), its side goes before a side its parts
    take on the same row, and beside those they take on others.
    """
    stated: dict[Row, list[str]] = defaultdict(list)
    stated[_PREFIXES] = stated_prefixes(words)
    for reading in read_words(words, lambda word: bool(_sides_of(word))):
        sides = {row: side for word in reading for row, side in _sides_of(word).items()}
        for row, side in sides.items():
            stated[row].append(side)
    return stated
