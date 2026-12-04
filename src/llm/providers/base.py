"""Provider 公共逻辑：端点、认证头、扩展字段保护。"""

from __future__ import annotations

import re
from typing import Any, AsyncIterator, Iterable, Mapping

from src.config import LLMSettings
from src.llm.transport import Transport
from src.llm.types import (
    LLMConfigError,
    LLMDelta,
    LLMRequest,
    LLMResponse,
    parse_scalar_mapping,
)

_PROTECTED_HEADERS = frozenset(
    {
        "content-type",
        "accept",
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "anthropic-version",
    }
)
# HTTP 头名称的字符集；预检与运行时使用同一份规则。
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}")


def normalize_model(value: str) -> str:
    """按 Provider 既有规则归一化模型名。"""

    model = value.strip()
    return model[:-1] if model.endswith("#") else model


def resolve_endpoint(
    settings: LLMSettings,
    default_base_url: str,
    model: str,
    path: str,
) -> str:
    """按 Provider 既有规则展开实际请求地址。

    预检与运行时共用同一份拼接逻辑，避免两套规则产生偏差。
    """

    endpoint = settings.endpoint.strip()
    if endpoint:
        return endpoint.replace("{model}", model)
    base = (settings.base_url.strip() or default_base_url).rstrip("/")
    if base.endswith("#"):
        return base[:-1].replace("{model}", model)
    if base.endswith("/v1") and path.startswith("/v1/"):
        path = path[3:]
    if base.endswith("/v1beta") and path.startswith("/v1beta/"):
        path = path[len("/v1beta") :]
    return f"{base}{path}".replace("{model}", model)


def merge_headers(
    stream: bool,
    auth_headers: Mapping[str, str],
    extra: Iterable[tuple[str, str]],
) -> dict[str, str]:
    """生成最终请求头。预检与运行时共用同一份合并规则。"""

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }
    headers.update(auth_headers)
    for key, value in extra:
        lower = key.lower()
        if lower in _PROTECTED_HEADERS:
            for existing in list(headers):
                if existing.lower() != lower:
                    continue
                if headers[existing] != value:
                    raise LLMConfigError(
                        f"附加请求头不能覆盖 {key}",
                        stage="request_build",
                        reason="protected_header_conflict",
                        field=key,
                    )
                headers.pop(existing)
        headers[key] = value
    return headers


class BaseProvider:
    format_name = ""
    default_base_url = ""
    protected_body_keys: frozenset[str] = frozenset(
        {"model", "messages", "contents", "tools", "stream", "system", "systemInstruction"}
    )

    def __init__(self, settings: LLMSettings, transport: Transport) -> None:
        self.settings = settings
        self.transport = transport
        self.model = normalize_model(settings.model)
        if not self.model:
            raise LLMConfigError("MODEL 不能为空")
        self.base_headers = parse_scalar_mapping(settings.additional_header)
        self.base_body = parse_scalar_mapping(settings.body_argument)

    @staticmethod
    def static_auth_headers(settings: LLMSettings) -> dict[str, str]:
        """不实例化 Provider 即可复用的认证头规则。"""

        del settings
        return {}

    async def complete(self, request: LLMRequest) -> LLMResponse:
        raise NotImplementedError

    def stream(self, request: LLMRequest) -> AsyncIterator[LLMDelta]:
        raise NotImplementedError

    def _endpoint(self, path: str) -> str:
        return resolve_endpoint(
            self.settings, self.default_base_url, self.model, path
        )

    def _auth_headers(self) -> dict[str, str]:
        return self.static_auth_headers(self.settings)

    def _headers(self, request: LLMRequest, stream: bool) -> dict[str, str]:
        return merge_headers(
            stream, self._auth_headers(), self._merge_headers(request)
        )

    def _merge_headers(self, request: LLMRequest) -> list[tuple[str, str]]:
        merged = dict(self.base_headers)
        merged.update(request.extra_headers)
        return [(str(key), str(value)) for key, value in merged.items()]

    def _body(self, request: LLMRequest, body: dict[str, Any]) -> dict[str, Any]:
        for key in self.base_body:
            if key in self.protected_body_keys:
                raise LLMConfigError(
                    f"BODY_ARGUMENT 不能覆盖 {key}",
                    stage="request_build",
                    reason="protected_body_field",
                    field=key,
                )
        body.update(self.base_body)
        for key in request.extra_body:
            if key in self.protected_body_keys:
                raise LLMConfigError(
                    f"原生扩展不能覆盖 {key}",
                    stage="request_build",
                    reason="protected_body_field",
                    field=key,
                )
        body.update(request.extra_body)
        return body

    @staticmethod
    def _tool_schema(parameters: Mapping[str, Any]) -> dict[str, Any]:
        return dict(parameters)
