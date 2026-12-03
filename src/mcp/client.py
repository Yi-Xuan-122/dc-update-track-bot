"""官方 MCP Python SDK 的会话封装。"""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

import asyncio
import base64
import json
import os

import httpx2
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import (
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    Implementation,
    PaginatedRequestParams,
    ResourceLink,
    TextContent,
    Tool,
)

from src.mcp.config import MCPServerConfig
from src.llm.types import ImagePart
from src.tools.models import Effect


class MCPClientError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        permanent: bool = False,
        outcome_unknown: bool = False,
        denied: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.permanent = permanent
        self.outcome_unknown = outcome_unknown
        self.denied = denied


@dataclass(frozen=True)
class MCPCallOutput:
    text: str
    structured: Any | None
    is_error: bool
    native: Any
    images: tuple[ImagePart, ...] = ()


class MCPSession:
    def __init__(
        self,
        config: MCPServerConfig,
        *,
        response_max_bytes: int = 16 * 1024 * 1024,
        connect_timeout: float = 30.0,
    ) -> None:
        self.config = config
        self.response_max_bytes = response_max_bytes
        self.connect_timeout = connect_timeout
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    async def __aenter__(self) -> "MCPSession":
        stack = AsyncExitStack()
        try:
            async with asyncio.timeout(self.connect_timeout):
                if self.config.transport == "streamable_http":
                    async def _check_declared_size(response: Any) -> None:
                        value = response.headers.get("content-length")
                        if not value:
                            return
                        try:
                            declared = int(value)
                        except ValueError:
                            return
                        if declared > self.response_max_bytes:
                            raise httpx2.ReadError(
                                "MCP response content-length exceeds limit"
                            )

                    http_client = httpx2.AsyncClient(
                        headers=dict(self.config.headers),
                        timeout=httpx2.Timeout(
                            connect=self.connect_timeout,
                            read=self.config.timeout,
                            write=self.config.timeout,
                            pool=self.connect_timeout,
                        ),
                        trust_env=False,
                        follow_redirects=False,
                        event_hooks={"response": [_check_declared_size]},
                    )
                    await stack.enter_async_context(http_client)
                    streams = await stack.enter_async_context(
                        streamable_http_client(
                            self.config.url,
                            http_client=http_client,
                            # SSE 事件在 SDK 接收阶段即受限；JSON 响应在解析后另行检查。
                            max_sse_event_size=self.response_max_bytes,
                        )
                    )
                    read_stream, write_stream = streams
                else:
                    params = StdioServerParameters(
                        command=self.config.command,
                        args=list(self.config.args),
                        env=_stdio_env(self.config.env),
                        cwd=self.config.cwd or None,
                    )
                    read_stream, write_stream = await stack.enter_async_context(
                        stdio_client(params)
                    )
                session = await stack.enter_async_context(
                    ClientSession(
                        read_stream,
                        write_stream,
                        read_timeout_seconds=self.config.timeout,
                        client_info=Implementation(name="dcbot", version="1.0"),
                    )
                )
                await session.initialize()
        except Exception as exc:
            await stack.aclose()
            raise MCPClientError(
                f"MCP 连接失败: {type(exc).__name__}",
                retryable=_is_retryable(exc),
                permanent=_is_permanent(exc),
            ) from exc
        self._stack = stack
        self._session = session
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.close()

    async def close(self) -> None:
        stack, self._stack = self._stack, None
        self._session = None
        if stack is not None:
            await stack.aclose()

    async def list_tools(self, max_tools: int) -> tuple[Tool, ...]:
        if self._session is None:
            raise MCPClientError("MCP 会话尚未建立")
        cursor: str | None = None
        seen: set[str] = set()
        tools: list[Tool] = []
        for _ in range(100):
            params = PaginatedRequestParams(cursor=cursor) if cursor else None
            try:
                result = await self._session.list_tools(params=params)
            except Exception as exc:
                raise MCPClientError(
                    f"MCP 工具发现失败: {type(exc).__name__}",
                    retryable=_is_retryable(exc),
                    permanent=_is_permanent(exc),
                ) from exc
            tools.extend(result.tools)
            _check_response_size(result, self.response_max_bytes)
            if len(tools) > max_tools:
                raise MCPClientError("MCP 工具数量超过上限", permanent=True)
            cursor = result.next_cursor
            if not cursor:
                return tuple(tools)
            if cursor in seen:
                raise MCPClientError("MCP 分页 cursor 重复", permanent=True)
            seen.add(cursor)
        raise MCPClientError("MCP 工具发现分页超过上限", permanent=True)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        effect: Effect | None = None,
    ) -> MCPCallOutput:
        if self._session is None:
            raise MCPClientError("MCP 会话尚未建立")
        try:
            result = await self._session.call_tool(
                name,
                arguments,
                read_timeout_seconds=self.config.timeout,
            )
        except Exception as exc:
            outcome_unknown = (
                effect is not Effect.READ_ONLY
                if effect is not None
                else True
            )
            raise MCPClientError(
                f"MCP 工具调用失败: {type(exc).__name__}",
                retryable=_is_retryable(exc),
                permanent=_is_permanent(exc),
                outcome_unknown=outcome_unknown,
            ) from exc
        if not isinstance(result, CallToolResult):
            raise MCPClientError(
                "MCP 返回非工具结果",
                outcome_unknown=(
                    effect is not Effect.READ_ONLY
                    if effect is not None
                    else True
                ),
            )
        _check_response_size(result, self.response_max_bytes)
        text, images = _content_text(result)
        return MCPCallOutput(
            text=text,
            structured=result.structured_content,
            is_error=bool(result.is_error),
            native=result,
            images=images,
        )


def _content_text(
    result: CallToolResult,
) -> tuple[str, tuple[ImagePart, ...]]:
    parts: list[str] = []
    images: list[ImagePart] = []
    for block in result.content:
        if isinstance(block, TextContent):
            parts.append(block.text)
        elif isinstance(block, ImageContent):
            try:
                data = base64.b64decode(block.data, validate=True)
            except Exception:
                parts.append(f"[invalid image mime={block.mime_type}]")
                continue
            images.append(ImagePart(data=data, mime_type=block.mime_type))
            parts.append(f"[image mime={block.mime_type}]")
        elif isinstance(block, ResourceLink):
            parts.append(f"[resource link {block.name} {block.uri}]")
        elif isinstance(block, EmbeddedResource):
            resource = block.resource
            text = getattr(resource, "text", None)
            if isinstance(text, str):
                parts.append(text)
            else:
                parts.append("[embedded binary resource omitted]")
        else:
            parts.append(f"[unsupported MCP content {type(block).__name__}]")
    return "\n".join(part for part in parts if part), tuple(images)


def _check_response_size(value: Any, limit: int) -> None:
    """检查 SDK 已解析对象的大小。

    接收阶段边界：
    - Streamable HTTP 的 SSE 事件由 SDK 的 ``max_sse_event_size`` 限制；
    - 声明 ``Content-Length`` 的 HTTP 响应在读取前检查；
    - 未声明长度的 chunked JSON、压缩正文与 stdio 消息没有 SDK 级
      统一接收上限，只能在完整读取和解析后检查。该检查不是严格的
      接收阶段上限，调用方必须把它视为最后一道边界。
    """

    try:
        data = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
        encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
    except Exception as exc:
        raise MCPClientError("MCP 响应无法计量", permanent=True) from exc
    if len(encoded) > limit:
        raise MCPClientError("MCP 响应超过大小上限", permanent=True)


_SAFE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")


def _stdio_env(extra: tuple[tuple[str, str], ...]) -> dict[str, str]:
    result = {
        key: os.environ[key]
        for key in _SAFE_ENV_KEYS
        if key in os.environ
    }
    result.update(dict(extra))
    return result


def _is_permanent(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return any(
        marker in name
        for marker in ("auth", "unauthorized", "forbidden", "permission")
    ) or any(marker in text for marker in ("401", "403", "unauthorized"))


def _is_retryable(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return any(
        marker in name
        for marker in ("timeout", "connect", "connection", "network", "closed")
    )
