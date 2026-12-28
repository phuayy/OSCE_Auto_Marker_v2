"""Which marker sheets a restarted panel adopts, for every state the cached
criteria list can be in.

The scripts' own loading rules run for real, in process; only the model calls
are faked. ``Panel.calls`` holds what a real run would have paid for.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from app.core.process import CommandResult
from app.llm.routing import ROUTING_ENV_VAR, RoutingConfig
from app.pipeline.marking.reconciliation import check_sheet_labels
from tests.test_scoring_panel import build_pipeline, build_session, panel_dir, panel_plan, panel_sheet, valid_sheet

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import case_study_rubric  # noqa: E402
import rubric_llm_fallback  # noqa: E402

LABELS = ["Greets the patient warmly", "Checks for drug allergies", "Explains the treatment plan"]
PARSED = "Case\n\nRUBRIC\n" + "\n".join(f"{i}. {label}" for i, label in enumerate(LABELS, 1))
MARK_BOTH = ["mark-gemini", "mark-nvidia"]


class Panel:
    """The three scripts behind the CommandRunner seam."""

    def __init__(self, tmp_path: Path, monkeypatch, kind: str) -> None:
        self.kind, self.tmp_path, self.monkeypatch = kind, tmp_path, monkeypatch
        self.calls: list[str] = []
        self.llm_labels = LABELS
        self.fallback = "true"
        self.down: set[str] = set()
        self.provider = ""
        self.pipeline = build_pipeline(tmp_path, self, panel_plan())  # type: ignore[arg-type]
        self.session = build_session(tmp_path)
        self.cache = self.pipeline.settings.paths.output_case_study_rubrics_dir
        monkeypatch.setattr(case_study_rubric, "read_file_as_context_text", lambda _path: "text " * 50)
        monkeypatch.setattr(
            case_study_rubric,
            "split_case_study_context_and_rubric",
            lambda text: ("context", PARSED if self.kind == "parsed" else ""),
        )
        monkeypatch.setattr(
            case_study_rubric,
            "extract_rubric_criteria_from_case_study_rubric",
            lambda _text: [{"label": label, "is_critical": False} for label in LABELS],
        )
        monkeypatch.setattr(rubric_llm_fallback, "extract_rubric_with_llm", self._extract)
        monkeypatch.setattr(case_study_rubric, "load_env_file", lambda *_a, **_k: None)
        assert self.attempt() == "ok"
        self.calls.clear()

    def _extract(self, _kind: str, _text: str):
        if not rubric_llm_fallback.fallback_enabled():
            raise rubric_llm_fallback.RubricLlmFallbackUnavailable("off")
        if self.provider in self.down:
            raise rubric_llm_fallback.RubricLlmFallbackFailed(f"{self.provider} is down")
        self.calls.append("extract")
        return rubric_llm_fallback.LlmRubricExtraction(
            kind="content",
            payload={"criteria": [{"label": label} for label in self.llm_labels], "rubric_start_quote": None},
            model="m",
            provider=self.provider,
            warnings=[],
        )

    async def run(self, _command: str, args: list[str], _label: str, **kwargs: Any) -> CommandResult:
        flags = dict(zip(args[1::2], args[2::2]))
        script, env = Path(args[0]).name, kwargs["env"]
        routing = env.get(ROUTING_ENV_VAR)
        self.provider = RoutingConfig.from_json(routing, default_provider_id="x").primary.provider_id if routing else ""
        self.monkeypatch.setenv("RUBRIC_LLM_FALLBACK", self.fallback)
        case, cache = Path(flags["--case-study"]), Path(flags["--rubric-cache"])
        if script == "case_study_rubric.py":
            self.monkeypatch.setattr(sys, "argv", args)
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                case_study_rubric.main()
            return CommandResult(stdout=printed.getvalue(), stderr="")
        marker = script == "nvidia_osce_assessor.py"
        rubric = case_study_rubric.load_case_study_rubric(case, cache_dir=cache, allow_llm_fallback=marker)
        labels = [item["label"] for item in rubric.criteria]
        output = Path(flags["--output"])
        if marker:
            if self.provider in self.down:
                raise RuntimeError(f"{self.provider} is down")
            self.calls.append(f"mark-{self.provider}")
            model = RoutingConfig.from_json(routing, default_provider_id="x").primary.model
            sheet = valid_sheet(self.provider, model)
            sheet["criteria"] = [{**sheet["criteria"][1], "label": label} for label in labels]
            sheet["scoring_summary"].update(total_criteria=len(labels), critical_total=0)
            sheet["rubric_extraction"] = rubric.extraction
        else:
            for path in (args[i + 1] for i, flag in enumerate(args) if flag == "--marker"):
                payload = json.loads(Path(path).read_text(encoding="utf-8"))
                check_sheet_labels(Path(path).stem, labels, [item["label"] for item in payload["criteria"]])
            sheet = panel_sheet()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(sheet), encoding="utf-8")
        return CommandResult(stdout="", stderr="")

    def attempt(self) -> str:
        try:
            asyncio.run(self.pipeline.run_content_marking(self.session, panel_plan()))
        except Exception as error:  # noqa: BLE001 - the message is what is asserted
            return str(error)
        return "ok"

    @property
    def entry(self) -> Path:
        digest = case_study_rubric.file_digest(self.tmp_path / "case.pdf")
        return case_study_rubric.entry_path(self.cache, digest)

    def edit(self, **changes: Any) -> None:
        payload = json.loads(self.entry.read_text(encoding="utf-8"))
        self.entry.write_text(json.dumps({**payload, **changes}), encoding="utf-8")

    def retire(self) -> None:
        extraction = json.loads(self.entry.read_text(encoding="utf-8"))["extraction"]
        self.edit(extraction={**extraction, "prompt_version": "rubric-extraction-v0"})

    def beside(self, version: str, age: float) -> None:
        """Another build's entry for the same PDF, with a list of its own."""
        payload = json.loads(self.entry.read_text(encoding="utf-8"))
        payload.update(extractorVersion=version, criteria=payload["criteria"][:2])
        other = self.entry.with_name(self.entry.name.replace(case_study_rubric.EXTRACTOR_VERSION, version))
        other.write_text(json.dumps(payload), encoding="utf-8")
        stamp = self.entry.stat().st_mtime + age
        os.utime(other, (stamp, stamp))

    def forget(self, key: str) -> None:
        (panel_dir(self.tmp_path) / f"{key}.json").unlink()


STATES = {
    "unchanged": lambda p: None,
    "no entry": lambda p: p.entry.unlink(),
    "no cache folder": lambda p: shutil.rmtree(p.cache),
    "half-written": lambda p: p.entry.write_bytes(p.entry.read_bytes()[:40]),
    "not text": lambda p: p.entry.write_bytes(b"\xff\xfe{"),
    "empty list": lambda p: p.edit(criteria=[]),
    "no labels": lambda p: p.edit(criteria=[{}, {}, {}]),
    "malformed provenance": lambda p: p.edit(extraction="x"),
    "a newer build's beside it": lambda p: p.beside("case-study-rubric-v99", 60),
    "an older build's beside it": lambda p: p.beside("case-study-rubric-v0", 60),
    "only an older build's": lambda p: (p.beside("case-study-rubric-v0", 0), p.entry.unlink()),
}
UNUSABLE = set(STATES) - {"unchanged", "a newer build's beside it", "an older build's beside it"}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("kind", ["parsed", "ai"])
def test_the_same_criteria_never_cost_a_second_marking(tmp_path, monkeypatch, kind, state) -> None:
    panel = Panel(tmp_path, monkeypatch, kind)
    STATES[state](panel)

    assert panel.attempt() == "ok"
    assert panel.calls == (["extract"] if kind == "ai" and state in UNUSABLE else [])


def test_a_retired_ai_list_is_replaced_and_its_sheets_marked_again(tmp_path, monkeypatch) -> None:
    panel = Panel(tmp_path, monkeypatch, "ai")
    panel.retire()
    panel.llm_labels = LABELS[:2]

    assert panel.attempt() == "ok"
    assert sorted(panel.calls) == ["extract", *MARK_BOTH]


@pytest.mark.parametrize(("labels", "marked"), [(LABELS, ["mark-gemini"]), (LABELS[:2], MARK_BOTH)])
def test_one_sheet_on_disk_is_judged_after_the_missing_marker_ran(tmp_path, monkeypatch, labels, marked) -> None:
    """The missing marker extracts anyway; the other sheet is marked again only
    when that list turns out different, and in the same attempt."""
    panel = Panel(tmp_path, monkeypatch, "ai")
    panel.retire()
    panel.llm_labels = labels
    panel.forget("gemini__gemini-pro")

    assert panel.attempt() == "ok"
    assert sorted(panel.calls) == ["extract", *marked]


def test_a_new_parser_marks_again_in_the_first_attempt(tmp_path, monkeypatch) -> None:
    panel = Panel(tmp_path, monkeypatch, "parsed")
    panel.beside("case-study-rubric-v0", 0)
    panel.entry.unlink()
    monkeypatch.setattr(
        case_study_rubric,
        "extract_rubric_criteria_from_case_study_rubric",
        lambda _text: [{"label": label, "is_critical": False} for label in LABELS[:2]],
    )

    assert panel.attempt() == "ok"
    assert sorted(panel.calls) == MARK_BOTH


def test_an_ai_list_is_not_used_once_the_fallback_is_off(tmp_path, monkeypatch) -> None:
    """The PDF has no rubric the parser can read, which is the reason given; no
    model is called, and switching the fallback back on adopts everything."""
    panel = Panel(tmp_path, monkeypatch, "ai")
    panel.fallback = "false"
    assert "rubric" in panel.attempt()
    panel.fallback = "true"
    assert panel.attempt() == "ok"
    assert panel.calls == []


def test_a_lost_list_is_extracted_by_whichever_marker_can(tmp_path, monkeypatch) -> None:
    panel = Panel(tmp_path, monkeypatch, "ai")
    panel.entry.unlink()
    panel.down = {"nvidia"}
    assert panel.attempt() == "ok"
    assert panel.calls == ["extract"]


def test_a_lost_list_nobody_can_extract_fails_for_that_reason(tmp_path, monkeypatch) -> None:
    panel = Panel(tmp_path, monkeypatch, "ai")
    panel.entry.unlink()
    panel.down = {"nvidia", "gemini"}
    assert "gemini is down" in panel.attempt()
    assert panel.calls == []


def test_a_lone_sheet_needs_no_criteria(tmp_path, monkeypatch) -> None:
    """The other marker failed, so nothing is aligned and nothing is extracted."""
    panel = Panel(tmp_path, monkeypatch, "ai")
    panel.entry.unlink()
    panel.forget("gemini__gemini-pro")
    panel.down = {"gemini"}
    assert panel.attempt() == "ok"
    assert panel.calls == []


def _restamp(panel: Panel, key: str, version: str, age: float = 0) -> None:
    path = panel_dir(panel.tmp_path) / f"{key}.json"
    path.write_text(
        json.dumps({**json.loads(path.read_text(encoding="utf-8")), "prompt_version": version}), encoding="utf-8"
    )
    stamp = path.stat().st_mtime + age
    os.utime(path, (stamp, stamp))


def test_a_half_finished_panel_never_mixes_two_prompt_wordings(tmp_path, monkeypatch) -> None:
    """An upgrade changed the marking prompt between the two markers' runs."""
    panel = Panel(tmp_path, monkeypatch, "parsed")
    _restamp(panel, "nvidia__nemotron", "content-marking-v0")
    panel.forget("gemini__gemini-pro")

    assert panel.attempt() == "ok"
    assert sorted(panel.calls) == MARK_BOTH


def test_two_wordings_already_on_disk_keep_the_newer_sheet(tmp_path, monkeypatch) -> None:
    """The earlier attempt stopped before it could mark the older sheet again."""
    panel = Panel(tmp_path, monkeypatch, "parsed")
    _restamp(panel, "nvidia__nemotron", "content-marking-v0", age=-60)

    assert panel.attempt() == "ok"
    assert panel.calls == ["mark-nvidia"]


def test_finished_marker_sheets_of_an_older_wording_are_not_marked_again(tmp_path, monkeypatch) -> None:
    panel = Panel(tmp_path, monkeypatch, "parsed")
    for key in ("nvidia__nemotron", "gemini__gemini-pro"):
        _restamp(panel, key, "content-marking-v0")

    assert panel.attempt() == "ok"
    assert panel.calls == []
