"""Provider 工厂与离线静态配置预检。"""

from __future__ import annotations

import ipaddress
import re
from typing import NoReturn

import httpx

from src.config import LLMSettings
from src.llm.providers.anthropic import AnthropicProvider
from src.llm.providers.base import (
    BaseProvider,
    _HEADER_NAME,
    merge_headers,
    normalize_model,
    resolve_endpoint,
)
from src.llm.providers.gemini import GeminiProvider
from src.llm.providers.openai import OpenAIProvider
from src.llm.transport import Transport
from src.llm.types import LLMConfigError, parse_scalar_mapping

_PROVIDERS: dict[str, type[BaseProvider]] = {
    "openai": OpenAIProvider,
    "gemini": GeminiProvider,
    "anthropic": AnthropicProvider,
}

# 每个 Provider 在实际请求中会拼接的路径；预检逐条展开并校验。
_ENDPOINT_PATHS: dict[str, tuple[str, ...]] = {
    "openai": ("/v1/chat/completions",),
    "anthropic": ("/v1/messages",),
    "gemini": (
        "/v1beta/models/{model}:generateContent",
        "/v1beta/models/{model}:streamGenerateContent?alt=sse",
    ),
}

# URL 中不允许出现的控制字符。
_URL_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# HTTP 头值允许 HTAB，但拒绝 CR、LF、NUL 等控制字符。
_HEADER_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
# 主机名单个标签；允许下划线以兼容 Docker 服务名与内部主机名。
_HOST_LABEL = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")
_DOTTED_NUMERIC = re.compile(r"\d+(?:\.\d+){3}")
_HEADER_VALUE_MAX = 8192
# 模型名会直接替换到 URL 路径；空白、控制字符与片段标记不属于合法模型名。
_MODEL_FORBIDDEN = re.compile(r"[\x00-\x20\x7f#]")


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


def _validate_endpoint(value: str, field: str, model: str) -> None:
    text = value.strip()
    if not text:
        return
    if _URL_CONTROL_CHARS.search(text):
        _fail(f"{field} 包含控制字符", reason="endpoint_invalid", field=field)
    _validate_url(text.replace("{model}", model), field)


def _validate_url(text: str, field: str) -> None:
    """使用底层 HTTP 客户端的 URL 解析能力做静态校验。"""

    try:
        url = httpx.URL(text)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        _fail(f"{field} 不是合法 URL", reason="endpoint_invalid", field=field)
    if url.scheme not in {"http", "https"}:
        _fail(
            f"{field} 必须使用 http/https",
            reason="endpoint_invalid",
            field=field,
        )
    host = url.host
    if not host:
        _fail(
            f"{field} 缺少主机",
            reason="endpoint_host_missing",
            field=field,
        )
    try:
        port = url.port
    except ValueError:
        _fail(f"{field} 端口无效", reason="endpoint_port_invalid", field=field)
    if port is not None and not 1 <= port <= 65535:
        _fail(
            f"{field} 端口超出有效范围",
            reason="endpoint_port_invalid",
            field=field,
        )
    _validate_host(host, field)


def _validate_host(host: str, field: str) -> None:
    """校验主机名；不发起 DNS 查询，也不限制公网或私有地址。"""

    try:
        ascii_host = host.encode("ascii").decode("ascii")
    except UnicodeEncodeError:
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            _fail(
                f"{field} 主机名不是合法的国际化域名",
                reason="endpoint_host_invalid",
                field=field,
            )
    if ":" in ascii_host:
        try:
            ipaddress.IPv6Address(ascii_host)
        except ValueError:
            _fail(
                f"{field} IPv6 主机无效",
                reason="endpoint_host_invalid",
                field=field,
            )
        return
    candidate = ascii_host[:-1] if ascii_host.endswith(".") else ascii_host
    if not candidate or len(candidate) > 253:
        _fail(
            f"{field} 主机名长度无效",
            reason="endpoint_host_invalid",
            field=field,
        )
    if _DOTTED_NUMERIC.fullmatch(candidate):
        try:
            ipaddress.IPv4Address(candidate)
        except ValueError:
            _fail(
                f"{field} IPv4 主机无效",
                reason="endpoint_host_invalid",
                field=field,
            )
        return
    for label in candidate.split("."):
        if not _HOST_LABEL.fullmatch(label):
            _fail(
                f"{field} 主机名包含非法字符",
                reason="endpoint_host_invalid",
                field=field,
            )


def _validate_header_value(
    value: object, *, value_name: str, field: str
) -> None:
    """校验 Header 值能否被底层 HTTP 客户端编码并发送。"""

    text = str(value)
    if len(text) > _HEADER_VALUE_MAX:
        _fail(
            f"{value_name} 的值超过请求头上限",
            reason="header_value_too_long",
            field=field,
        )
    if _HEADER_CONTROL_CHARS.search(text):
        _fail(
            f"{value_name} 的值包含控制字符",
            reason="header_value_invalid",
            field=field,
        )
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        _fail(
            f"{value_name} 的值无法由 HTTP 客户端编码",
            reason="header_value_invalid",
            field=field,
        )


def validate_provider_settings(settings: LLMSettings) -> None:
    """不发起网络请求，校验当前 Provider 的静态配置。

    受保护 Header 与 Body 规则直接复用 Provider 类属性与认证头静态方法，
    不在配置层维护第二套字段清单。
    """

    provider_cls = _PROVIDERS.get(settings.format)
    if provider_cls is None:
        _fail("未知 LLM_FORMAT", reason="unknown_format", field="LLM_FORMAT")

    model = normalize_model(settings.model)
    if not model:
        _fail("MODEL 不能为空", reason="model_empty", field="MODEL")
    if _MODEL_FORBIDDEN.search(model):
        _fail("MODEL 包含非法字符", reason="model_invalid", field="MODEL")

    endpoint = settings.endpoint.strip()
    base_url = settings.base_url.strip()
    if base_url:
        _validate_endpoint(base_url, "BASE_URL", model)
    if endpoint:
        _validate_endpoint(endpoint, "LLM_ENDPOINT", model)
    else:
        # BASE_URL 会与 Provider 固定路径拼接；逐条校验实际请求地址。
        for path in _ENDPOINT_PATHS.get(settings.format, ()):
            _validate_url(
                resolve_endpoint(
                    settings, provider_cls.default_base_url, model, path
                ),
                "BASE_URL",
            )

    headers = parse_scalar_mapping(settings.additional_header)
    body = parse_scalar_mapping(settings.body_argument)

    seen: dict[str, str] = {}
    for name, value in headers.items():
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
        _validate_header_value(
            value, value_name=f"附加请求头 {name}", field=name[:64]
        )

    auth_headers = provider_cls.static_auth_headers(settings)
    for value in auth_headers.values():
        _validate_header_value(value, value_name="认证请求头", field="API_KEY")

    pairs = [(str(key), str(value)) for key, value in headers.items()]
    # 流式与非流式请求都会实际发生；两种模式下均不得发生固定 Header 冲突。
    for stream in (False, True):
        try:
            merge_headers(stream, auth_headers, pairs)
        except LLMConfigError as exc:
            _fail(
                exc.message,
                reason="protected_header_conflict",
                field=(exc.field or "")[:64] or None,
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
