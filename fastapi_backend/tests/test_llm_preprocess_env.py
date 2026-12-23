"""The clean-up script holds the key of the provider it calls, and no other."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from app.pipeline.llm_preprocess import TranscriptPreprocessor


class Routing:
    def __init__(self, env: dict[str, str] | Exception) -> None:
        self.env = env

    async def subprocess_env(self, _user_id: str | None = None) -> dict[str, str]:
        if isinstance(self.env, Exception):
            raise self.env
        return self.env


def environment(llm_settings: Any) -> dict[str, str]:
    auth = SimpleNamespace(runtime=SimpleNamespace(nvidia_api_key="nvidia-from-secrets"))
    preprocessor = TranscriptPreprocessor(None, None, None, auth, llm_settings=llm_settings)
    return asyncio.run(preprocessor.preprocess_env("user-1"))


def test_a_run_routed_elsewhere_is_not_handed_the_nvidia_key() -> None:
    env = environment(Routing({"OSCE_LLM_ROUTING": "{}", "OPENAI_API_KEY": "openai"}))
    assert env["OPENAI_API_KEY"] == "openai"
    assert "NVIDIA_API_KEY" not in env


def test_a_run_routed_to_nvidia_gets_the_key_the_routing_resolved() -> None:
    env = environment(Routing({"OSCE_LLM_ROUTING": "{}", "NVIDIA_API_KEY": "saved-in-settings"}))
    assert env["NVIDIA_API_KEY"] == "saved-in-settings"


def test_a_run_with_no_routing_still_gets_the_key_its_nvidia_default_needs() -> None:
    assert environment(None)["NVIDIA_API_KEY"] == "nvidia-from-secrets"
    assert environment(Routing(RuntimeError("db down")))["NVIDIA_API_KEY"] == "nvidia-from-secrets"
