"""Provider 工厂与离线静态配置预检。"""

from __future__ import annotations

from typing import NoReturn
from urllib.parse import urlsplit

from src.config import LLMSettings
from src.llm.providers.anthropic import AnthropicProvider
from src.llm.providers.base import BaseProvider, _HEADER_NAME, _PROTECTED_HEADERS
from src.llm.providers.gemini import GeminiProvider
from src.llm.providers.openai import OpenAIProvider
from src.llm.transport import Transport
from src.llm.types import LLMConfigError, parse_scalar_mapping

_PROVIDERS: dict[str, type[BaseProvider]] = {
    "openai": OpenAIProvider,
    "gemini": GeminiProvider,
    "anthropic": AnthropicProvider,
}


def _fail(
    message: str,
    *,
    reason: str,
    field: str | None = None,
) -> NoReturn:
    raise LLMConfigError(
        message,
        stage="config_preflight",
        reason=reason,
        field=field,
    )


def _validate_endpoint(value: str, field: str) -> None:
    text = value.strip()
    if not text:
        return
    try:
        parsed = urlsplit(text.replace("{model}", "model"))
    except ValueError:
        _fail(f"{field} 不是合法 URL", reason="endpoint_invalid", field=field)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        _fail(
            f"{field} 必须使用 http/https 且包含主机",
            reason="endpoint_invalid",
            field=field,
        )


def _expected_headers(
    provider_cls: type[BaseProvider], settings: LLMSettings
) -> dict[str, str]:
    expected = {
        "content-type": "application/json",
        "accept": "text/event-stream" if settings.stream else "application/json",
    }
    for name, value in provider_cls.static_auth_headers(settings).items():
        expected[name.lower()] = value
    return expected


def validate_provider_settings(settings: LLMSettings) -> None:
    """不发起网络请求，校验当前 Provider 的静态配置。

    受保护 Header 与 Body 规则直接复用 Provider 类属性与认证头静态方法，
    不在配置层维护第二套字段清单。
    """

    provider_cls = _PROVIDERS.get(settings.format)
    if provider_cls is None:
        _fail("未知 LLM_FORMAT", reason="unknown_format", field="LLM_FORMAT")
    if not settings.model.strip():
        _fail("MODEL 不能为空", reason="model_empty", field="MODEL")
    _validate_endpoint(settings.base_url, "BASE_URL")
    _validate_endpoint(settings.endpoint, "LLM_ENDPOINT")

    headers = parse_scalar_mapping(settings.additional_header)
    body = parse_scalar_mapping(settings.body_argument)

    seen: dict[str, str] = {}
    for name in headers:
        if not _HEADER_NAME.fullmatch(name):
            _fail(
                f"附加请求头名称无效: {name}",
                reason="header_name_invalid",
                field=name[:64],
            )
        lowered = name.lower()
        if lowered in seen:
            _fail(
                f"附加请求头重复: {name}",
                reason="duplicate_header",
                field=name,
            )
        seen[lowered] = name

    expected = _expected_headers(provider_cls, settings)
    for name, value in headers.items():
        lowered = name.lower()
        if lowered not in _PROTECTED_HEADERS:
            continue
        expected_value = expected.get(lowered)
        if expected_value is not None and str(value) != expected_value:
            _fail(
                f"附加请求头不能覆盖 {name}",
                reason="protected_header_conflict",
                field=name,
            )

    for key in body:
        if key in provider_cls.protected_body_keys:
            _fail(
                f"BODY_ARGUMENT 不能覆盖 {key}",
                reason="protected_body_field",
                field=key,
            )


def create_provider(settings: LLMSettings, transport: Transport) -> BaseProvider:
    if settings.format == "openai":
        return OpenAIProvider(settings, transport)
    if settings.format == "gemini":
        return GeminiProvider(settings, transport)
    if settings.format == "anthropic":
        return AnthropicProvider(settings, transport)
    raise LLMConfigError(
        f"未知 LLM_FORMAT: {settings.format}",
        stage="config_preflight",
        reason="unknown_format",
        field="LLM_FORMAT",
    )
