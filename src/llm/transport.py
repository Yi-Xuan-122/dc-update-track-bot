"""HTTP Transport 与 SSE 解析。

Transport 只负责有界读取、超时、状态码分类与事件分帧，不负责
供应商字段映射。认证头由 Provider 生成，重定向默认关闭。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping

import httpx

from src.llm.types import (
    LLMAuthError,
    LLMError,
    LLMProtocolError,
    LLMRateLimitError,
    LLMTimeoutError,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TransportConfig:
    connect_timeout: float = 10.0
    read_timeout: float = 300.0
    write_timeout: float = 30.0
    pool_timeout: float = 10.0
    total_timeout: float = 300.0
    max_request_bytes: int = 64 * 1024 * 1024
    max_response_bytes: int = 64 * 1024 * 1024
    max_error_bytes: int = 16 * 1024
    max_event_bytes: int = 1024 * 1024
    max_connections: int = 32
    max_keepalive: int = 16


@dataclass(frozen=True)
class SSEEvent:
    event: str
    data: str
    id: str | None = None


class Transport:
    def __init__(
        self,
        config: TransportConfig | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config or TransportConfig()
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=self.config.connect_timeout,
                read=self.config.read_timeout,
                write=self.config.write_timeout,
                pool=self.config.pool_timeout,
            ),
            follow_redirects=False,
            trust_env=False,
            http2=False,
            limits=httpx.Limits(
                max_connections=self.config.max_connections,
                max_keepalive_connections=self.config.max_keepalive,
            ),
        )

    async def post_json(
        self,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if len(payload) > self.config.max_request_bytes:
            raise LLMProtocolError("请求体超过上限")
        try:
            async with asyncio.timeout(timeout or self.config.total_timeout):
                request = self._client.build_request(
                    "POST", url, headers=dict(headers), content=payload
                )
                response = await self._client.send(request, stream=True)
                try:
                    if not 200 <= response.status_code < 300:
                        raw_error = await self._read_limited(
                            response, self.config.max_error_bytes
                        )
                        raise _status_error(
                            response.status_code,
                            response.headers,
                            raw_error,
                        )
                    raw = await self._read_limited(
                        response, self.config.max_response_bytes
                    )
                finally:
                    await response.aclose()
        except TimeoutError as exc:
            raise LLMTimeoutError("LLM 请求超时") from exc
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError("LLM 请求超时") from exc
        except httpx.HTTPError as exc:
            raise LLMError(
                f"LLM 网络错误: {type(exc).__name__}", retryable=True
            ) from exc
        if not raw:
            raise LLMProtocolError("LLM 返回空响应体")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMProtocolError("LLM 返回不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise LLMProtocolError("LLM 返回顶层必须是对象")
        return data

    async def post_sse(
        self,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> AsyncIterator[SSEEvent]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if len(payload) > self.config.max_request_bytes:
            raise LLMProtocolError("请求体超过上限")
        try:
            async with asyncio.timeout(timeout or self.config.total_timeout):
                async with self._client.stream(
                    "POST", url, headers=dict(headers), content=payload
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raw_error = await self._read_limited(
                            response, self.config.max_error_bytes
                        )
                        raise _status_error(
                            response.status_code,
                            response.headers,
                            raw_error,
                        )
                    async for event in iter_sse(
                        response.aiter_bytes(),
                        max_event_bytes=self.config.max_event_bytes,
                        max_total_bytes=self.config.max_response_bytes,
                    ):
                        yield event
        except TimeoutError as exc:
            raise LLMTimeoutError("LLM 流式请求超时") from exc
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError("LLM 流式请求超时") from exc
        except httpx.HTTPError as exc:
            raise LLMError(
                f"LLM 流式网络错误: {type(exc).__name__}", retryable=True
            ) from exc

    async def _read_limited(
        self, response: httpx.Response, limit: int
    ) -> bytes:
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > limit:
                raise LLMProtocolError("响应体超过上限")
        return bytes(data)

    async def close(self) -> None:
        await self._client.aclose()


async def iter_sse(
    chunks: AsyncIterator[bytes],
    *,
    max_event_bytes: int = 1024 * 1024,
    max_total_bytes: int = 64 * 1024 * 1024,
) -> AsyncIterator[SSEEvent]:
    buffer = b""
    total = 0
    async for chunk in chunks:
        total += len(chunk)
        if total > max_total_bytes:
            raise LLMProtocolError("SSE 总字节超过上限")
        buffer += chunk
        buffer = buffer.replace(b"\r\n", b"\n")
        while True:
            boundary = buffer.find(b"\n\n")
            if boundary < 0:
                if len(buffer) > max_event_bytes:
                    raise LLMProtocolError("SSE 单事件超过上限")
                break
            raw, buffer = buffer[:boundary], buffer[boundary + 2 :]
            if len(raw) > max_event_bytes:
                raise LLMProtocolError("SSE 单事件超过上限")
            event = parse_sse_block(raw)
            if event is not None:
                yield event
    if buffer.strip():
        if len(buffer) > max_event_bytes:
            raise LLMProtocolError("SSE 单事件超过上限")
        event = parse_sse_block(buffer)
        if event is not None:
            yield event


def parse_sse_block(raw: bytes) -> SSEEvent | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LLMProtocolError("SSE 不是合法 UTF-8") from exc
    event_name = "message"
    event_id: str | None = None
    data_lines: list[str] = []
    for line in text.split("\n"):
        line = line.rstrip("\r")
        if not line or line.startswith(":"):
            continue
        field, separator, value = line.partition(":")
        if not separator:
            continue
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event_name = value
        elif field == "data":
            data_lines.append(value)
        elif field == "id":
            event_id = value
    if not data_lines:
        return None
    return SSEEvent(event=event_name, data="\n".join(data_lines), id=event_id)


def _status_error(
    status: int, headers: Mapping[str, str], raw_body: bytes
) -> LLMError:
    # 只提取结构化的错误类型/代码；不回显上游正文，避免私人提示词、
    # 对话内容或请求回显进入异常消息与日志。
    hint = _error_hint(raw_body)
    suffix = f" type={hint}" if hint else ""
    retry_after = _parse_retry_after(headers)
    if status in (401, 403):
        return LLMAuthError(f"LLM 认证失败: {status}{suffix}", status=status)
    if status == 429:
        return LLMRateLimitError(
            f"LLM 限流: {status}{suffix}", retry_after=retry_after
        )
    if status >= 500:
        return LLMError(
            f"LLM 服务端错误: {status}{suffix}",
            status=status,
            retryable=True,
        )
    return LLMError(
        f"LLM 请求失败: {status}{suffix}",
        status=status,
        retryable=False,
    )


def _error_hint(raw_body: bytes) -> str:
    if not raw_body:
        return ""
    try:
        data = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    if isinstance(error, dict):
        for key in ("type", "code"):
            value = error.get(key)
            if isinstance(value, str) and _SAFE_ERROR_TOKEN.fullmatch(
                value.strip()
            ):
                return value.strip()
    for key in ("type", "code"):
        value = data.get(key)
        if isinstance(value, str) and _SAFE_ERROR_TOKEN.fullmatch(value.strip()):
            return value.strip()
    return ""


_SAFE_ERROR_TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,80}")


def _parse_retry_after(headers: Mapping[str, str]) -> float | None:
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None
