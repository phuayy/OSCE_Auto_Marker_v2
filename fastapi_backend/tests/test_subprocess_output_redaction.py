"""A credential handed to a child is masked in everything the child prints.

What a subprocess writes becomes the job's error, the session document, the log
and the event stream, and vendors do echo the key they were sent.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

from app.core.process import CommandResult, CommandRunner
from app.core.subprocess_env import credentials_given
from app.llm.custom import extras_env_name

KEY = "sk-fake-ECHOED/0123456789+abcdef"


def _run(
    tmp_path: Path, code: str, env: dict[str, str], *, args: tuple[str, ...] = ()
) -> tuple[CommandResult | None, str, str]:
    """The result, the error text and everything the observer saw."""
    lines: list[str] = []
    try:
        result = asyncio.run(
            CommandRunner(tmp_path).run(
                sys.executable,
                ["-X", "utf8", "-c", "import os, sys, json, urllib.parse\n" + code, *args],
                "probe",
                env=env,
                on_output=lambda _stream, text: lines.append(text),
            )
        )
    except RuntimeError as error:
        return None, str(error), "".join(lines)
    return result, "", "".join(lines)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "OSCE_LLM_KEY_CAMPUS", "HF_TOKEN"])
def test_an_echoed_key_is_masked_in_the_error_and_the_lines(tmp_path: Path, name: str, stream: str) -> None:
    code = f"print('401: bad key ' + os.environ['{name}'] + '.', file=sys.{stream}); sys.exit(1)"

    _, error, lines = _run(tmp_path, code, {name: KEY})

    assert "exit code 1" in error and "401: bad key" in error and "401: bad key" in lines
    assert KEY not in error and KEY not in lines


def test_a_successful_run_is_masked_too(tmp_path: Path) -> None:
    code = "k = os.environ['OPENAI_API_KEY']; print(k); print(k, file=sys.stderr)"
    result, _, _ = _run(tmp_path, code, {"OPENAI_API_KEY": KEY})
    assert result is not None and KEY not in result.stdout + result.stderr


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_gateway_token_in_the_extra_headers_is_masked_with_or_without_its_scheme(tmp_path: Path, stream: str) -> None:
    token = "gw-0123456789-token"
    extras = {"extraHeaders": {"Authorization": f"Bearer {token}", "X-Campus": "odd-name-credential"}}
    code = f"print('refused {token}; x-campus odd-name-credential', file=sys.{stream}); sys.exit(1)"

    _, error, lines = _run(tmp_path, code, {extras_env_name("campus-gateway"): json.dumps(extras)})

    assert "refused" in error
    for value in (token, "odd-name-credential"):
        assert value not in error and value not in lines


@pytest.mark.parametrize(
    "written",
    [
        "json.dumps({'key': k})",
        "urllib.parse.quote(k, safe='')",
        "urllib.parse.quote(k)",
        "repr(k)",
    ],
)
def test_an_escaped_or_encoded_key_is_masked(tmp_path: Path, written: str) -> None:
    key = KEY + '"quoted'
    code = f"k = os.environ['OPENAI_API_KEY']; print({written}, file=sys.stderr); sys.exit(1)"

    _, error, lines = _run(tmp_path, code, {"OPENAI_API_KEY": key})

    for text in (error, lines):
        for form in (key, json.dumps(key)[1:-1], quote(key, safe=""), quote(key)):
            assert form not in text
            assert not [form[i : i + 8] for i in range(len(form) - 7) if form[i : i + 8] in text]


def test_a_key_written_in_two_chunks_is_one_line(tmp_path: Path) -> None:
    code = (
        "import time; k = os.environ['OPENAI_API_KEY']\n"
        "sys.stderr.write(k[:9]); sys.stderr.flush(); time.sleep(0.2); sys.stderr.write(k[9:]); sys.exit(1)"
    )
    _, error, lines = _run(tmp_path, code, {"OPENAI_API_KEY": KEY})
    assert KEY not in error + lines and KEY[9:] not in error + lines


def test_a_key_that_contains_another_is_masked_whole(tmp_path: Path) -> None:
    env = {"OPENAI_API_KEY": KEY, "NVIDIA_API_KEY": KEY[:14]}
    _, error, _ = _run(tmp_path, "print(os.environ['OPENAI_API_KEY'], file=sys.stderr); sys.exit(1)", env)
    assert KEY[14:28] not in error and KEY[:14] not in error


def test_a_short_value_leaves_ordinary_text_alone(tmp_path: Path) -> None:
    text = "the test model has 1 error in tests"
    _, error, lines = _run(tmp_path, f"print('{text}', file=sys.stderr); sys.exit(1)", {"OPENAI_API_KEY": "test"})
    assert text in error and text in lines


def test_whisperx_token_argument_is_masked(tmp_path: Path) -> None:
    code = "print('unrecognized arguments:', *sys.argv[1:], file=sys.stderr); sys.exit(2)"
    _, error, _ = _run(tmp_path, code, {}, args=("--hf_token", "hf_fakefakefake", "--model", "large-v3-turbo"))
    assert "hf_fakefakefake" not in error and "large-v3-turbo" in error


def test_a_script_s_json_on_stdout_stays_the_same_data(tmp_path: Path) -> None:
    """A provider's extra values may be ordinary words a sheet also uses."""
    extras = {
        "extraBody": {"provider": {"order": ["anthropic"]}, "prompt_cache_key": "session-01"},
        "extraQuery": {"api-version": "2026-10-21"},
        "extraHeaders": {"Authorization": "Negotiate 0123456789"},
    }
    env = {extras_env_name("relay"): json.dumps(extras), "OPENAI_API_KEY": KEY, "LLM_MAX_TOKENS": "245760000"}
    sheet = {"session_id": "session-01", "skill": "Negotiates a plan", "model_provider": "anthropic", "created": "2026-10-21", "tokens": 245760000, "why": "said \"hé\" \\ 5"}

    result, _, _ = _run(tmp_path, f"print(json.dumps({sheet!r}, ensure_ascii=False, indent=2))", env)

    assert result is not None and json.loads(result.stdout) == sheet


def test_settings_are_not_credentials() -> None:
    env = {"LLM_MAX_TOKENS": "24576000000", "HF_HUB_DISABLE_IMPLICIT_TOKEN": "true-true-true", "PATH": "C:/Windows"}
    assert credentials_given(env, ["--model", "large-v3-turbo"]) == ((), ())
