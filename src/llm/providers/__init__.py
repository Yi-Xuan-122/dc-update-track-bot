"""Provider 工厂。"""

from __future__ import annotations

from src.config import LLMSettings
from src.llm.providers.anthropic import AnthropicProvider
from src.llm.providers.base import BaseProvider
from src.llm.providers.gemini import GeminiProvider
from src.llm.providers.openai import OpenAIProvider
from src.llm.transport import Transport
from src.llm.types import LLMConfigError


def create_provider(settings: LLMSettings, transport: Transport) -> BaseProvider:
    if settings.format == "openai":
        return OpenAIProvider(settings, transport)
    if settings.format == "gemini":
        return GeminiProvider(settings, transport)
    if settings.format == "anthropic":
        return AnthropicProvider(settings, transport)
    raise LLMConfigError(f"未知 LLM_FORMAT: {settings.format}")
