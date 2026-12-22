"""A rubric with no critical criterion is an ordinary rubric.

The content-sheet reuse predicate compared the sheet's own counts with
``int(summary.get(...) or -1)``, and ``0 or -1`` is ``-1``: every sheet whose
rubric has no critical item read as malformed. Panel marking then failed every
marker's freshly written sheet ("Every panel marker failed"), and in single
mode the sheet on disk was never reused, so a communication-only Re-score
re-marked content with the model. A zero is a count, not a gap.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from content_marking import compute_scoring_summary  # noqa: E402

from app.core.process import CommandResult  # noqa: E402
from app.llm.routing import ROUTING_ENV_VAR, RoutingConfig  # noqa: E402
from app.pipeline.marking.base import MarkingPlan  # noqa: E402
from app.pipeline.marking.sheets import final_sheet_needs_refresh, sheet_needs_refresh  # noqa: E402
from tests.test_scoring_panel import (  # noqa: E402
    FakeScorerRunner,
    build_pipeline,
    build_session,
    panel_plan,
)
from tests.test_session_rescore import (  # noqa: E402
    COMMUNICATION,
    _container,
    _FakeScoring,
    _run_queued_job,
    _scored_session,
    _write_json,
    run,
)

LABELS = ["Introduces self", "Asks about allergies", "Explains the plan"]


def real_sheet(*, critical: bool, provider: str = "nvidia", model: str = "m") -> dict[str, Any]:
    """A sheet shaped as the assessor writes it, summary from the real helper."""
    criteria = [
        {"label": label, "is_critical": critical and index == 0, "value": "Yes", "timestamp": "00:00:05", "reason": "seen"}
        for index, label in enumerate(LABELS)
    ]
    return {
        "session_id": "s1",
        "rubric_file": "embedded_in_case_study_pdf",
        "rubric_source": "case.pdf#rubric-section",
        "criteria": criteria,
        "keep_start_stop": {"keep": "k", "start": "s", "stop": "t"},
        "overall_summary": "summary",
        "model": model,
        "model_provider": provider,
        "prompt_version": "content-marking-v3",
        "scoring_summary": compute_scoring_summary(criteria),
    }


@pytest.mark.parametrize("critical", [True, False], ids=["one-critical", "no-critical"])
def test_a_well_formed_sheet_is_reusable_whatever_its_critical_count(critical: bool) -> None:
    sheet = real_sheet(critical=critical)
    assert sheet["scoring_summary"]["critical_total"] == (1 if critical else 0)
    assert sheet_needs_refresh(sheet) is False


@pytest.mark.parametrize(
    "summary_patch",
    [
        {"critical_total": None},
        {"critical_total": "x"},
        {"critical_total": 2},
        {"total_criteria": 0},
        {"total_criteria": None},
        {"total_criteria": True},
    ],
    ids=["critical-missing", "critical-garbage", "critical-wrong", "total-zero", "total-missing", "total-bool"],
)
def test_a_summary_count_that_is_absent_or_wrong_still_refreshes(summary_patch: dict[str, Any]) -> None:
    sheet = real_sheet(critical=False)
    sheet["scoring_summary"].update(summary_patch)
    assert sheet_needs_refresh(sheet) is True


class _NoCriticalRunner(FakeScorerRunner):
    """The panel fake, except each marker writes a no-critical-rubric sheet."""

    async def run(self, command: str, args: list[str], label: str, **kwargs: Any) -> CommandResult:
        if Path(args[0]).name == "nvidia_osce_assessor.py":
            env = dict(kwargs.get("env") or {})
            routing = RoutingConfig.from_json(env[ROUTING_ENV_VAR], default_provider_id="nvidia")
            output = Path(self._flag(args, "--output"))
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(real_sheet(critical=False, provider=routing.primary.provider_id, model=routing.primary.model)),
                encoding="utf-8",
            )
            self.calls.append({"script": "nvidia_osce_assessor.py", "args": list(args)})
            return CommandResult(stdout="", stderr="")
        return await super().run(command, args, label, **kwargs)


def test_panel_marking_succeeds_for_a_rubric_with_no_critical_criterion(tmp_path: Path) -> None:
    runner = _NoCriticalRunner()
    pipeline = build_pipeline(tmp_path, runner, panel_plan())
    asyncio.run(pipeline.run_content_marking(build_session(tmp_path), panel_plan()))
    assert len(runner.spawned("osce_panel_adjudicator.py")) == 1


class _RealPredicateScoring(_FakeScoring):
    @staticmethod
    def should_refresh_score_payload(payload: Any) -> bool:
        return final_sheet_needs_refresh(payload, MarkingPlan.single_only())


@pytest.mark.parametrize("critical", [True, False], ids=["one-critical", "no-critical"])
def test_a_communication_rescore_keeps_the_content_marks(tmp_path: Path, critical: bool) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        _, files = await _scored_session(container)
        _write_json(files.content, real_sheet(critical=critical))
        await container.session_maintenance.rescore_session("s1", COMMUNICATION)
        scoring = _RealPredicateScoring(container)
        await _run_queued_job(container, scoring)
        await container.shutdown()
        assert "content" not in scoring.calls, "content was re-marked by a communication-only re-score"

    run(_run)
