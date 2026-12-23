"""What a scoring subprocess is given: every model-call setting the deployment
documents, and no API key but the ones its routing names. It must not depend on
a ``.env`` file beside the scripts."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import Settings
from app.core.process import CommandRunner
from app.core.subprocess_env import inherited_env
from app.database.orm import OrmDatabase
from app.pipeline.llm_preprocess import TranscriptPreprocessor
from app.pipeline.scoring import ScoringPipeline
from app.repositories.app_settings_repository import AppSettingsRepository
from app.repositories.user_settings_repository import UserSettingsRepository
from app.services.llm_settings_service import LLMSettingsService
from app.services.preferences_service import PreferencesService
from app.services.rubric_service import RubricService
from tests.fixtures.events import RecordingEvents
from tests.test_scoring_panel import valid_sheet

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import scorer_env_allowlist  # noqa: E402

ROUTING = {"OSCE_LLM_ROUTING": '{"primary":{"providerId":"openai","model":"gpt-4o"}}', "OPENAI_API_KEY": "sk-fake-routed"}

# Reaches a script by a road of its own: the routing and its credentials from
# LLMSettingsService, the switch from Settings.subprocess_env.
_ELSEWHERE = {"OSCE_LLM_ROUTING", "OSCE_LLM_CUSTOM_PROVIDERS", "RUBRIC_LLM_FALLBACK"}

# What each script asks the router for, read the way the script itself does.
_REQUEST = {
    "nvidia_osce_assessor": "from llm_bootstrap import build_chat_request as b; r = b([], label='x')",
    "osce_panel_adjudicator": "from llm_bootstrap import build_chat_request as b; r = b([], label='x')",
    "parse_communication_rubric": "from llm_bootstrap import build_chat_request as b; r = b([], label='x')",
    "nvidia_osce_communication": "from llm_bootstrap import build_chat_request as b; k = m.create_completion.keywords; "
    "r = b([], label='x', timeout_seconds=k['timeout_seconds'], reasoning=k['reasoning'])",
    "nemotron_transcript_preprocessor": "from llm_bootstrap import build_chat_request as b; "
    "r = b([], label='x', timeout_seconds=m.REQUEST_TIMEOUT_SECONDS)",
}


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _tuning_names():
        monkeypatch.delenv(name, raising=False)


def _tuning_names() -> set[str]:
    names = (
        scorer_env_allowlist.LLM_SCORER_ENV_ALLOWLIST
        | scorer_env_allowlist.NVIDIA_OSCE_COMMUNICATION_ENV_ALLOWLIST
        | scorer_env_allowlist.NEMOTRON_PREPROCESSOR_ENV_ALLOWLIST
    )
    return {name for name in names if not name.endswith(("_API_KEY", "_BASE_URL"))} - _ELSEWHERE


def _child(tmp_path: Path, module: str, expression: str, *, env: dict[str, str] | None = None, dotenv: str = "") -> Any:
    """Import a scorer as CommandRunner starts it, beside a ``.env`` of ours."""
    (tmp_path / ".env").write_text(dotenv, encoding="utf-8")
    code = (
        f"import sys, json, os; sys.path.insert(0, {str(SCRIPTS)!r}); import env_loader\n"
        f"load = env_loader.load_env_file; env_loader.load_env_file = lambda root, **k: load({str(tmp_path)!r}, **k)\n"
        f"import {module} as m\n"
        "if hasattr(m, 'main') and m.__name__ == 'parse_communication_rubric':\n"
        "    from scorer_env_allowlist import RUBRIC_PARSER_ENV_ALLOWLIST as names\n"
        "    env_loader.load_env_file(None, allowed_keys=names)\n"
        f"{_REQUEST[module]}\n"
        f"print(json.dumps({expression}))"
    )
    result = asyncio.run(CommandRunner(ROOT).run(sys.executable, ["-c", code], module, env=env or {}))
    return json.loads(result.stdout.splitlines()[-1])


def test_every_setting_a_script_reads_is_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    names = _tuning_names()
    for name in names:
        monkeypatch.setenv(name, "7")
    assert {name for name in names if name not in inherited_env()} == set()


@pytest.mark.parametrize("spelling", ["LLM", "NVIDIA"])
@pytest.mark.parametrize("module", sorted(_REQUEST))
def test_the_request_timeout_reaches_every_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, spelling: str
) -> None:
    monkeypatch.setenv(f"{spelling}_REQUEST_TIMEOUT_SECONDS", "123")
    monkeypatch.setenv("LLM_TOTAL_TIMEOUT_SECONDS", "456")
    monkeypatch.setenv(f"{spelling}_REASONING_BUDGET", "789")
    seen = _child(tmp_path, module, "[r.timeout_seconds, r.total_timeout_seconds, r.reasoning.budget_tokens]")
    assert seen == [123, 456, 789]


def test_the_neutral_spelling_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_REQUEST_TIMEOUT_SECONDS", "123")
    monkeypatch.setenv("NVIDIA_REQUEST_TIMEOUT_SECONDS", "45")
    assert _child(tmp_path, "nvidia_osce_communication", "r.timeout_seconds") == 123


def test_unset_a_hung_connection_leaves_the_fallback_its_turn(tmp_path: Path) -> None:
    assert _child(tmp_path, "nvidia_osce_assessor", "[r.timeout_seconds, r.deadline_seconds()]") == [360, 900]
    assert _child(tmp_path, "nvidia_osce_communication", "[r.timeout_seconds, r.deadline_seconds()]") == [1800, 3600]


@pytest.mark.parametrize("module", sorted(_REQUEST))
@pytest.mark.parametrize("unusable", ["0", "-5", "nan", "inf", "ten"])
def test_a_timeout_nothing_can_wait_for_counts_as_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, unusable: str
) -> None:
    default = 1800 if module == "nvidia_osce_communication" else 360
    monkeypatch.setenv("LLM_REQUEST_TIMEOUT_SECONDS", unusable)
    monkeypatch.setenv("LLM_TOTAL_TIMEOUT_SECONDS", unusable)
    seen = "[r.timeout_seconds, r.total_timeout_seconds]"
    assert _child(tmp_path, module, seen) == [default, None]
    monkeypatch.setenv("NVIDIA_REQUEST_TIMEOUT_SECONDS", "45")
    assert _child(tmp_path, module, seen) == [45, None]


def test_a_retry_setting_survives_beside_another_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One LLM_* name makes a script take its retry policy from the environment."""
    monkeypatch.setenv("LLM_MAX_ATTEMPTS_PER_MODE", "5")
    monkeypatch.setenv("LLM_REQUEST_TIMEOUT_SECONDS", "123")
    routing = {"OSCE_LLM_ROUTING": json.dumps({"primary": {"providerId": "openai"}, "retry": {"maxAttemptsPerMode": 5}})}
    expression = "__import__('app.llm.runtime').llm.runtime.routing_from_env().retry.max_attempts_per_mode"
    assert _child(tmp_path, "nvidia_osce_assessor", expression, env=routing) == 5


KEYS = "[n for n in sorted(os.environ) if n.endswith('_API_KEY')]"
DOTENV = "".join(f"{v}_API_KEY=sk-fake-dotenv\n" for v in ("NVIDIA", "OPENAI", "ANTHROPIC", "DEEPSEEK", "GEMINI"))


@pytest.mark.parametrize("module", sorted(_REQUEST))
def test_dotenv_cannot_readmit_a_key_the_parent_withheld(tmp_path: Path, module: str) -> None:
    dotenv = DOTENV + "LLM_TEMPERATURE=0.7\n"
    seen = _child(tmp_path, module, f"[{KEYS}, r.temperature]", env=dict(ROUTING), dotenv=dotenv)
    assert seen == [["OPENAI_API_KEY"], 0.7]


def test_a_script_run_by_hand_still_reads_its_keys_from_dotenv(tmp_path: Path) -> None:
    code = (
        f"import sys, os; sys.path.insert(0, {str(SCRIPTS)!r}); import env_loader, scorer_env_allowlist as a\n"
        f"env_loader.load_env_file({str(tmp_path)!r}, allowed_keys=a.LLM_SCORER_ENV_ALLOWLIST); print({KEYS})"
    )
    (tmp_path / ".env").write_text(DOTENV, encoding="utf-8")
    import subprocess

    printed = subprocess.run([sys.executable, "-c", code], env=inherited_env(), capture_output=True, text=True, check=True)
    assert "NVIDIA_API_KEY" in printed.stdout and "ANTHROPIC_API_KEY" in printed.stdout


NVIDIA = "nvapi-fake-deployment"


class _Recorder:
    """A runner that keeps the environment of each run and starts nothing."""

    def __init__(self) -> None:
        self.envs: dict[str, dict[str, str]] = {}

    async def run(self, _command: str, args: list[str], label: str, *, env: dict[str, str], **_kwargs: Any) -> None:
        self.envs[f"{label} --without-adjudicator" if "--without-adjudicator" in args else label] = env
        if label.startswith("Content scoring ("):  # a panel marker: let the panel go on to its adjudicator
            target = json.loads(env["OSCE_LLM_ROUTING"])["primary"]
            sheet = json.dumps(valid_sheet(target["providerId"], target["model"]))
            Path(args[args.index("--output") + 1]).write_text(sheet, encoding="utf-8")
            return
        raise RuntimeError("recorded")


def _llm_settings(tmp_path: Path, state: str, *, panel: bool, adjudicator: str) -> LLMSettingsService | None:
    if state == "no llm_settings":
        return None
    database = OrmDatabase(tmp_path / "settings.sqlite3")
    preferences = PreferencesService(AppSettingsRepository(database), UserSettingsRepository(database))
    service = LLMSettingsService(
        preferences, key_overrides=lambda: {"nvidia": NVIDIA, "openai": "sk-fake-o", "gemini": "fake-g", "deepseek": "fake-d"}
    )
    markers = [{"providerId": "openai", "model": "gpt-4o"}, {"providerId": "gemini", "model": "gemini-2.5-pro"}]
    values = {
        "llmPrimary": markers[0],
        "llmFallbacks": [],
        "llmMarkingMode": "panel" if panel else "single",
        "llmPanel": {"markers": markers, "adjudicator": {"providerId": adjudicator, "model": "m"}, "tieBreak": "lenient"},
    }
    asyncio.run(AppSettingsRepository(database).set_values(values))
    if state == "routing failed":

        async def unreachable(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("settings database unreachable")

        service.resolve = unreachable  # type: ignore[method-assign]
    return service


def _keys_handed_out(tmp_path: Path, state: str, *, panel: bool = False, adjudicator: str = "deepseek") -> dict[str, set[str]]:
    """Every script that may call a model, started by the code that starts it."""
    settings = Settings(root_dir=ROOT, scorer_python_bin="python")
    assert settings.paths.storage_root == tmp_path
    settings.paths.ensure_layout()
    llm_settings = _llm_settings(tmp_path, state, panel=panel, adjudicator=adjudicator)
    auth = SimpleNamespace(runtime=SimpleNamespace(nvidia_api_key=NVIDIA, whisperx_hf_token=""))
    recorder, events = _Recorder(), RecordingEvents()
    document = tmp_path / "input.json"
    document.write_text(json.dumps({"segments": [{"text": "hi"}]}), encoding="utf-8")
    file = {"absolutePath": str(document)}
    session = {"id": "s1", "files": {"caseStudy": file}, "outputs": {"transcript": file}}

    class Rubric:
        async def scoring_rubric(self, _choice: Any) -> tuple[dict[str, Any], Path]:
            return {"criteria": []}, document

    scoring = ScoringPipeline(settings, recorder, events, auth, Rubric(), llm_settings=llm_settings)  # type: ignore[arg-type]
    rubrics = RubricService(settings, recorder, None, None, None, llm_settings, auth)  # type: ignore[arg-type]
    preprocessor = TranscriptPreprocessor(settings, recorder, events, auth, llm_settings)  # type: ignore[arg-type]
    for run in (
        lambda: scoring.run_content_scoring(session),
        lambda: scoring.run_communication_scoring(session, None),
        lambda: rubrics.run_parser(document, tmp_path / "rubric.json"),
        lambda: preprocessor.run(session, document),
    ):
        with pytest.raises(RuntimeError, match="recorded"):
            asyncio.run(run())
    return {label: {name for name in env if name.endswith("_API_KEY")} for label, env in recorder.envs.items()}


SCRIPTS_THAT_CALL_A_MODEL = {
    "Content scoring", "Communication scoring", "Communication rubric parser", "LLM transcript preprocess"
}


@pytest.mark.parametrize(
    ("state", "keys"),
    [
        ("routing resolved", {"OPENAI_API_KEY"}),
        # No routing: the scripts fall back to their NVIDIA defaults.
        ("routing failed", {"NVIDIA_API_KEY"}),
        ("no llm_settings", {"NVIDIA_API_KEY"}),
    ],
)
def test_every_caller_hands_out_the_keys_its_routing_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, keys: set[str]
) -> None:
    monkeypatch.setenv("STORAGE_ROOT", str(tmp_path))
    for name in ("NVIDIA_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert _keys_handed_out(tmp_path, state) == dict.fromkeys(SCRIPTS_THAT_CALL_A_MODEL, keys)


@pytest.mark.parametrize(
    ("adjudicator", "expected"),
    [
        ("deepseek", {"Panel adjudication": {"DEEPSEEK_API_KEY"}}),
        # Not usable here: it settles disputes by rule and calls no model.
        ("anthropic", {"Panel adjudication --without-adjudicator": set()}),
    ],
)
def test_each_script_of_a_panel_holds_its_own_key_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adjudicator: str, expected: dict[str, set[str]]
) -> None:
    monkeypatch.setenv("STORAGE_ROOT", str(tmp_path))
    for name in ("NVIDIA_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    handed = _keys_handed_out(tmp_path, "routing resolved", panel=True, adjudicator=adjudicator)
    assert {label: keys for label, keys in handed.items() if label.startswith(("Content", "Panel"))} == {
        "Content scoring (openai:gpt-4o)": {"OPENAI_API_KEY"},
        "Content scoring (gemini:gemini-2.5-pro)": {"GEMINI_API_KEY"},
        **expected,
    }
