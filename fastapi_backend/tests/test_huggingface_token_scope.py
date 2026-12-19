"""The HuggingFace token reaches exactly the subprocesses that fetch gated
weights, and no other.

Pyannote diarisation, and the run and the weight prefetch of a speech engine
whose weights are gated, are handed the token the deployment resolved
(``AuthService.runtime.whisperx_hf_token``), explicitly. Everything else the
pipeline launches (ffmpeg, the scorers, the detectors, an engine's
availability probe) starts from ``Settings.subprocess_env`` and must not see
the token, even when this API process holds one in its own environment.

These run the real ``CommandRunner`` against stub scripts that report the
environment they were started with, so what is asserted is what the child
process actually receives.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.process import CommandRunner
from app.core.resources import ResourceLease
from app.pipeline.media import MediaPipeline
from app.pipeline.transcription.diarization import DIARIZATION_SCHEMA, PyannoteDiarizer
from tests.fixtures.events import RecordingEvents
from tests.fixtures.plain_text_engine import PlainTextEngine

RESOLVED_TOKEN = "hf_resolved_by_auth_service"

# Each stub appends the HuggingFace credentials it can see to env-<name>.jsonl
# beside itself, then answers the way the real script would.
_STUB = r"""
import json, os, sys
from pathlib import Path

seen = {key: os.environ.get(key) for key in ("HF_TOKEN", "HUGGINGFACE_HUB_TOKEN", "HF_HOME")}
log = Path(__file__).with_name("env-" + Path(__file__).stem + ".jsonl")
with log.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:], "env": seen}) + "\n")
if "--check" in sys.argv:
    print("plain-ready")
elif "--download" in sys.argv:
    print("model-ready")
elif "--output" in sys.argv:
    output = Path(sys.argv[sys.argv.index("--output") + 1])
    output.write_text(json.dumps({"schema": SCHEMA, "turns": []}), encoding="utf-8")
"""


def _seen(scripts_dir: Path, stem: str) -> list[dict]:
    log = scripts_dir / f"env-{stem}.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def stack(tmp_path: Path, monkeypatch):
    # The API process's own environment holds a token: what an operator who
    # exported HF_TOKEN, or a platform that injects one, leaves behind.
    monkeypatch.setenv("HF_TOKEN", "hf_from_the_api_process_env")
    monkeypatch.setenv("HUGGINGFACE_HUB_TOKEN", "hf_legacy_from_the_api_process_env")
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf-cache"))

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    stub = _STUB.replace("SCHEMA", repr(DIARIZATION_SCHEMA))
    for name in ("plain_text_transcribe.py", "pyannote_diarize.py"):
        (scripts_dir / name).write_text(stub, encoding="utf-8")

    settings = Settings(
        root_dir=tmp_path,
        backend_root=tmp_path,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        scorer_python_bin=sys.executable,
    )
    runner = CommandRunner(tmp_path)
    events = RecordingEvents()
    auth = SimpleNamespace(runtime=SimpleNamespace(whisperx_hf_token=RESOLVED_TOKEN))
    media = MediaPipeline(settings, runner, events, auth, gpu=ResourceLease.unbounded())
    diarizer = PyannoteDiarizer(settings, runner, events, auth)
    engine = PlainTextEngine(settings, runner, events, media, diarizer)
    return SimpleNamespace(
        settings=settings,
        runner=runner,
        engine=engine,
        diarizer=diarizer,
        scripts_dir=scripts_dir,
        tmp_path=tmp_path,
    )


def test_a_gated_prefetch_receives_only_the_resolved_token(stack) -> None:
    result = asyncio.run(stack.engine.prefetch())

    assert result.ready is True
    probe, download = _seen(stack.scripts_dir, "plain_text_transcribe")
    assert "--check" in probe["argv"]
    assert probe["env"] == {
        "HF_TOKEN": None,
        "HUGGINGFACE_HUB_TOKEN": None,
        "HF_HOME": str(stack.tmp_path / "hf-cache"),
    }
    assert "--download" in download["argv"]
    assert download["env"] == {
        "HF_TOKEN": RESOLVED_TOKEN,
        "HUGGINGFACE_HUB_TOKEN": None,
        "HF_HOME": str(stack.tmp_path / "hf-cache"),
    }


def test_diarization_receives_only_the_resolved_token(stack) -> None:
    audio = stack.tmp_path / "session.wav"
    audio.write_bytes(b"RIFF")

    turns = asyncio.run(
        stack.diarizer.run("session-1", audio, stack.tmp_path / "turns.json")
    )

    assert turns == []
    (call,) = _seen(stack.scripts_dir, "pyannote_diarize")
    assert call["env"] == {
        "HF_TOKEN": RESOLVED_TOKEN,
        "HUGGINGFACE_HUB_TOKEN": None,
        "HF_HOME": str(stack.tmp_path / "hf-cache"),
    }


def test_a_subprocess_started_from_the_base_environment_sees_no_token(stack) -> None:
    """ffmpeg, the scorers and the detectors all start from
    Settings.subprocess_env; none of them downloads gated weights."""
    script = (
        "import json, os, sys; sys.stdout.write(json.dumps("
        "{k: os.environ.get(k) for k in ('HF_TOKEN', 'HUGGINGFACE_HUB_TOKEN', 'HF_HOME')}))"
    )

    result = asyncio.run(
        stack.runner.run(
            sys.executable, ["-c", script], "probe", env=stack.settings.subprocess_env()
        )
    )

    assert json.loads(result.stdout) == {
        "HF_TOKEN": None,
        "HUGGINGFACE_HUB_TOKEN": None,
        "HF_HOME": str(stack.tmp_path / "hf-cache"),
    }
