from __future__ import annotations

from typing import Any, cast

from src.config import LLMSettings
from src.llm.providers.anthropic import AnthropicProvider
from src.llm.types import LLMRequest


def make_provider(body_argument: str = "") -> AnthropicProvider:
    settings = LLMSettings(
        format="anthropic",
        model="claude-test",
        body_argument=body_argument,
    )
    return AnthropicProvider(settings, cast(Any, None))


def test_anthropic_default_max_tokens_is_16384() -> None:
    body = make_provider()._build_body(LLMRequest(messages=()), stream=False)
    assert body["max_tokens"] == 16384


def test_anthropic_body_argument_can_override_max_tokens() -> None:
    body = make_provider("\n - max_tokens : 2048\n")._build_body(
        LLMRequest(messages=()),
        stream=False,
    )
    assert body["max_tokens"] == 2048
