"""No error the LLM layer raises holds a credential of the provider it called.

A script writes that text into files a marker can read (a sheet's warnings, the
rubric's provenance), where no mask on the subprocess's output reaches it.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import traceback
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from app.core.process import CommandRunner
from app.llm.base import AllTargetsFailedError, ChatRequest, LLMDeadlineError, LLMProvider, ProviderCredentials
from app.llm.custom import CustomProviderSpec
from app.llm.providers.anthropic_provider import AnthropicProvider
from app.llm.providers.custom import build_custom_provider
from app.llm.providers.openai_provider import OpenAIProvider
from app.llm.router import LLMRouter
from app.llm.routing import LLMTarget, RetryPolicy, RoutingConfig

ROOT = Path(__file__).resolve().parents[2]
KEY = "sk-fake-ECHOED/0123456789+abcdef"
GATEWAY = "gw-0123456789-token"
EXTRAS = {
    "extraHeaders": {"Authorization": f"Bearer {GATEWAY}", "X-Campus": "odd-name-header"},
    "extraQuery": {"sig": "query-signature-01"},
    "extraBody": {"auth": {"tokens": ["body-credential-01"]}},
}
# What a request carries that the vendor may quote back.
SENT = (KEY, GATEWAY, "odd-name-header", "query-signature-01", "body-credential-01")


class _Vendor:
    """Answers every request from ``replies`` (the last one repeats)."""

    def __init__(self) -> None:
        self.replies: list[tuple[int, str]] = []
        vendor = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["content-length"]))
                status, text = vendor.replies.pop(0) if len(vendor.replies) > 1 else vendor.replies[0]
                raw = text.encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json" if text.startswith("{") else "text/html")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args: Any) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def vendor(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Vendor]:
    monkeypatch.setenv("NO_PROXY", "*")
    served = _Vendor()
    yield served
    served.server.shutdown()
    served.server.server_close()


def _provider(kind: str, url: str) -> LLMProvider:
    credentials = ProviderCredentials(api_key=KEY, base_url=url)
    if kind == "openai":
        return OpenAIProvider(credentials)
    if kind == "anthropic":
        return AnthropicProvider(credentials)
    spec = CustomProviderSpec.from_raw(
        {"id": "campus", "label": "Campus", "baseUrl": "https://campus.example/v1", "apiFormat": kind.removeprefix("custom-"), **EXTRAS}
    )
    provider = build_custom_provider(spec, credentials)
    provider.address_policy = None  # the vendor of this test is on loopback
    return provider


def _fail(
    providers: dict[str, LLMProvider],
    expected: type[AllTargetsFailedError] = AllTargetsFailedError,
    *,
    backoff: float | None = None,
    **request: Any,
) -> str:
    """Everything an error can be written from: its text, its attempts, its chain."""
    names = list(providers)
    router = LLMRouter(
        providers,
        RoutingConfig(
            primary=LLMTarget(names[0], "m"),
            fallbacks=tuple(LLMTarget(name, "m") for name in names[1:]),
            retry=RetryPolicy(
                max_attempts_per_mode=3 if backoff else 1,
                initial_backoff_seconds=backoff or 0.0,
                max_backoff_seconds=backoff or 0.0,
            ),
        ),
    )
    with pytest.raises(expected) as caught:
        router.complete(ChatRequest(messages=[{"role": "user", "content": "hi"}], **request))
    texts = [str(caught.value), "".join(traceback.format_exception(caught.value))]
    texts += [record.error for record in caught.value.attempts]
    seen: BaseException | None = caught.value
    while seen is not None:
        texts += [str(seen), str(getattr(seen, "message", ""))]
        seen = seen.__cause__ or seen.__context__
    return "\n".join(texts)


def _assert_clean(text: str, *values: str) -> None:
    for value in values:
        for form in (value, quote(value, safe=""), json.dumps(value)[1:-1]):
            left = [form[i : i + 8] for i in range(len(form) - 7) if form[i : i + 8] in text]
            assert not left, f"{form}: {left} in {text[:600]}"


# OpenRouter relays an upstream failure as a 200 whose body is the error.
@pytest.mark.parametrize(
    ("kind", "status"), [("openai", 200), *((k, s) for k in ("openai", "anthropic") for s in (401, 422, 500))]
)
def test_a_vendor_that_quotes_the_key_back(vendor: _Vendor, kind: str, status: int) -> None:
    message = f"Incorrect API key provided: {KEY}. {quote(KEY, safe='')}"
    vendor.replies = [(status, json.dumps({"error": {"message": message}}))]
    text = _fail({"p": _provider(kind, vendor.url)})
    assert "Incorrect API key provided" in text
    _assert_clean(text, KEY)


@pytest.mark.parametrize("kind", ["custom-openai", "custom-anthropic"])
def test_a_gateway_that_quotes_its_extra_credentials_back(vendor: _Vendor, kind: str) -> None:
    vendor.replies = [(403, json.dumps({"error": {"message": f"refused: {' | '.join(SENT)}"}}))]
    text = _fail({"p": _provider(kind, vendor.url)})
    assert "refused" in text
    _assert_clean(text, *SENT)


@pytest.mark.parametrize("as_json", [False, True])
def test_a_page_clipped_in_the_middle_of_the_key(vendor: _Vendor, as_json: bool) -> None:
    """The Anthropic adapter keeps 2,000 characters of an error it cannot read."""
    for pad in (1950, 1969, 1975, 1985):
        page = "x" * pad + KEY + "y" * 50
        vendor.replies = [(401, json.dumps({"error": page}) if as_json else f"<html>{page}")]
        _assert_clean(_fail({"p": _provider("anthropic", vendor.url)}), KEY)


def test_an_error_over_several_targets_hides_each_target_s_own_key(vendor: _Vendor) -> None:
    other = "sk-other-9876543210-zyxw"
    second = AnthropicProvider(ProviderCredentials(api_key=other, base_url=vendor.url))
    vendor.replies = [(401, json.dumps({"error": {"message": f"bad key {key}"}})) for key in (KEY, other)]
    text = _fail({"a": _provider("openai", vendor.url), "b": second})
    assert text.count("bad key") >= 2
    _assert_clean(text, KEY, other)


def test_the_error_a_deadline_is_raised_from(vendor: _Vendor) -> None:
    vendor.replies = [(429, json.dumps({"error": {"message": f"slow down {KEY}"}}))]
    text = _fail({"p": _provider("openai", vendor.url)}, LLMDeadlineError, backoff=60.0, total_timeout_seconds=5.0)
    assert "slow down" in text
    _assert_clean(text, KEY)


def test_a_communication_sheet_written_after_a_refused_repair(vendor: _Vendor, tmp_path: Path) -> None:
    """The key was revoked between the first reply and the repair call."""
    criteria = [{"id": i, "label": f"Criterion {i}", "indicators": ["x"]} for i in range(1, 7)]
    first = {
        "criteria": [
            {**c, "score_label": "All", "evidence": "Clear and polite greeting.", "timestamp": "01:00:00"} for c in criteria
        ],
        "overall_summary": "Good.",
    }
    choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(first)}}
    vendor.replies = [
        (200, json.dumps({"id": "x", "object": "chat.completion", "created": 0, "model": "m", "choices": [choice]})),
        (401, json.dumps({"error": {"message": f"Incorrect API key provided: {KEY}."}})),
    ]
    transcript, rubric, sheet = (tmp_path / name for name in ("t.json", "r.json", "sheet.json"))
    segment = {"id": 1, "start": 0, "end": 5, "speaker": "A", "text": "Hello, I am the student."}
    transcript.write_text(json.dumps({"schema": "whisperx-segments-v1", "segments": [segment]}), encoding="utf-8")
    rubric.write_text(json.dumps({"schema": "communication-rubric-v1", "pass_threshold": 6, "criteria": criteria}))
    env = {
        "OPENAI_API_KEY": KEY,
        "OPENAI_BASE_URL": vendor.url,
        "OSCE_LLM_ROUTING": json.dumps({"primary": {"providerId": "openai", "model": "gpt-4o"}}),
    }
    args = [str(ROOT / "scripts/nvidia_osce_communication.py"), "--transcript", str(transcript)]
    args += ["--parsed-rubric", str(rubric), "--output", str(sheet)]

    asyncio.run(CommandRunner(ROOT).run(sys.executable, args, "Communication scoring", env=env))

    written = sheet.read_text(encoding="utf-8")
    assert "Incorrect API key provided" in written
    _assert_clean(written, KEY)
