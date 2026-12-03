"""Anthropic Messages 原生 Adapter。"""

from __future__ import annotations

import base64
import json
from typing import Any, AsyncIterator, Mapping

from src.config import LLMSettings
from src.llm.providers.base import BaseProvider
from src.llm.transport import SSEEvent, Transport
from src.llm.types import (
    FinishReason,
    ImagePart,
    LLMDelta,
    LLMError,
    LLMProtocolError,
    LLMRequest,
    LLMResponse,
    Message,
    Role,
    TextPart,
    ThinkingPart,
    ToolCall,
    ToolCallDelta,
    ToolCallPart,
    Usage,
)

_DEFAULT_MAX_TOKENS = 4096


class AnthropicProvider(BaseProvider):
    format_name = "anthropic"
    default_base_url = "https://api.anthropic.com"

    def __init__(self, settings: LLMSettings, transport: Transport) -> None:
        super().__init__(settings, transport)
        self.protected_body_keys = frozenset(
            {
                "model",
                "messages",
                "system",
                "tools",
                "stream",
                "max_tokens",
                "temperature",
                "stop_sequences",
            }
        )

    def _auth_headers(self) -> dict[str, str]:
        headers = {"anthropic-version": "2023-06-01"}
        if self.settings.api_key:
            headers["x-api-key"] = self.settings.api_key
        return headers

    async def complete(self, request: LLMRequest) -> LLMResponse:
        body = self._build_body(request, stream=False)
        data = await self.transport.post_json(
            self._endpoint("/v1/messages"),
            self._headers(request, stream=False),
            body,
        )
        return self._parse_response(data)

    async def stream(self, request: LLMRequest) -> AsyncIterator[LLMDelta]:
        body = self._build_body(request, stream=True)
        async for event in self.transport.post_sse(
            self._endpoint("/v1/messages"),
            self._headers(request, stream=True),
            body,
        ):
            data = _decode_event(event)
            for delta in self._parse_stream_event(event.event, data):
                yield delta

    def _build_body(self, request: LLMRequest, *, stream: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": self._convert_messages(request),
            "max_tokens": request.max_tokens or _DEFAULT_MAX_TOKENS,
            "stream": stream,
        }
        system = self._system_text(request)
        if system:
            body["system"] = system
        if request.tools:
            body["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": self._tool_schema(tool.parameters),
                }
                for tool in request.tools
            ]
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.stop_sequences:
            body["stop_sequences"] = list(request.stop_sequences)
        return self._body(request, body)

    def _system_text(self, request: LLMRequest) -> str:
        parts: list[str] = []
        if request.system:
            parts.append(request.system)
        for message in request.messages:
            if message.role is Role.SYSTEM and message.text():
                parts.append(message.text())
        return "\n\n".join(parts)

    def _convert_messages(self, request: LLMRequest) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for message in request.messages:
            if message.role is Role.SYSTEM:
                continue
            if message.role is Role.TOOL:
                role = "user"
                blocks = []
                for result_item in message.tool_results():
                    content_blocks: list[dict[str, Any]] = [
                        {"type": "text", "text": result_item.content}
                    ]
                    for image in result_item.images:
                        if image.data is None:
                            continue
                        content_blocks.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": image.mime_type,
                                    "data": base64.b64encode(image.data).decode(
                                        "ascii"
                                    ),
                                },
                            }
                        )
                    blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": result_item.call_id,
                            "content": content_blocks,
                            "is_error": result_item.is_error,
                        }
                    )
            elif message.role is Role.ASSISTANT:
                role = "assistant"
                blocks = self._assistant_blocks(message)
            else:
                role = "user"
                blocks = self._user_blocks(message)
            if not blocks:
                continue
            if result and result[-1]["role"] == role:
                result[-1]["content"].extend(blocks)
            else:
                result.append({"role": role, "content": blocks})
        return result

    def _user_blocks(self, message: Message) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for part in message.parts:
            if isinstance(part, TextPart):
                blocks.append({"type": "text", "text": part.text})
            elif isinstance(part, ImagePart):
                if part.data is None:
                    raise LLMProtocolError("Anthropic 图片必须先由 Media Service 解析")
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": part.mime_type,
                            "data": base64.b64encode(part.data).decode("ascii"),
                        },
                    }
                )
        return blocks

    def _assistant_blocks(self, message: Message) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for part in message.parts:
            if isinstance(part, TextPart):
                blocks.append({"type": "text", "text": part.text})
            elif isinstance(part, ToolCallPart):
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": part.call.id,
                        "name": part.call.name,
                        "input": part.call.arguments,
                    }
                )
            elif isinstance(part, ThinkingPart) and part.signature:
                blocks.append(
                    {
                        "type": "thinking",
                        "thinking": part.text,
                        "signature": part.signature,
                    }
                )
        return blocks

    def _parse_response(self, data: Mapping[str, Any]) -> LLMResponse:
        content = data.get("content")
        if not isinstance(content, list):
            raise LLMProtocolError("Anthropic 响应缺少 content")
        text_parts: list[str] = []
        thinking: list[ThinkingPart] = []
        calls: list[ToolCall] = []
        for block in content:
            block_type = block.get("type")
            if block_type == "text":
                text_parts.append(str(block.get("text", "")))
            elif block_type == "tool_use":
                name = block.get("name")
                if not name:
                    raise LLMProtocolError("Anthropic 工具调用缺少名称")
                arguments = block.get("input") or {}
                if not isinstance(arguments, dict):
                    raise LLMProtocolError("Anthropic 工具参数必须是对象")
                calls.append(
                    ToolCall(
                        id=str(block.get("id") or f"tool-{len(calls)}"),
                        name=str(name),
                        arguments=arguments,
                        native=block,
                    )
                )
            elif block_type == "thinking":
                thinking.append(
                    ThinkingPart(
                        text=str(block.get("thinking", "")),
                        signature=block.get("signature"),
                    )
                )
        text = "".join(text_parts)
        finish = _anthropic_finish(data.get("stop_reason"), bool(calls))
        assistant_parts: list[Any] = []
        if text:
            assistant_parts.append(TextPart(text))
        assistant_parts.extend(thinking)
        assistant_parts.extend(ToolCallPart(call) for call in calls)
        return LLMResponse(
            text=text,
            tool_calls=tuple(calls),
            finish_reason=finish,
            usage=_anthropic_usage(data.get("usage")),
            assistant=Message(
                role=Role.ASSISTANT,
                parts=tuple(assistant_parts),
                native={"content": content},
            ),
            native=data,
        )

    def _parse_stream_event(
        self, event_name: str, data: Mapping[str, Any]
    ) -> list[LLMDelta]:
        if event_name == "error":
            message = (data.get("error") or {}).get("message", "Anthropic 流式错误")
            raise LLMError(str(message), retryable=False)
        if event_name == "message_start":
            usage = _anthropic_usage((data.get("message") or {}).get("usage"))
            return [LLMDelta(usage=usage)] if usage.native else []
        if event_name == "content_block_start":
            index = int(data.get("index", 0))
            block = data.get("content_block") or {}
            if block.get("type") == "tool_use":
                return [
                    LLMDelta(
                        tool_call=ToolCallDelta(
                            index=index,
                            id=block.get("id"),
                            name=block.get("name"),
                        )
                    )
                ]
            if block.get("type") == "text" and block.get("text"):
                return [LLMDelta(text=str(block["text"]))]
            return []
        if event_name == "content_block_delta":
            index = int(data.get("index", 0))
            delta = data.get("delta") or {}
            if delta.get("type") == "text_delta":
                return [LLMDelta(text=str(delta.get("text") or ""))]
            if delta.get("type") == "input_json_delta":
                return [
                    LLMDelta(
                        tool_call=ToolCallDelta(
                            index=index,
                            arguments_delta=str(delta.get("partial_json") or ""),
                        )
                    )
                ]
            return []
        if event_name == "message_delta":
            delta = data.get("delta") or {}
            usage = _anthropic_usage(data.get("usage"))
            finish = _anthropic_finish(delta.get("stop_reason"), False)
            return [LLMDelta(finish_reason=finish, usage=usage)]
        return []


def _decode_event(event: SSEEvent) -> dict[str, Any]:
    try:
        data = json.loads(event.data)
    except json.JSONDecodeError as exc:
        raise LLMProtocolError("Anthropic SSE 数据不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise LLMProtocolError("Anthropic SSE 数据必须是对象")
    return data


def _anthropic_finish(value: Any, has_tools: bool) -> FinishReason:
    if value == "tool_use":
        return FinishReason.TOOL_CALLS
    if value == "max_tokens":
        return FinishReason.MAX_TOKENS
    if value == "stop_sequence":
        return FinishReason.STOP_SEQUENCE
    if value == "refusal":
        return FinishReason.BLOCKED
    if value == "pause_turn":
        return FinishReason.CONTINUATION_REQUIRED
    if value == "end_turn":
        return FinishReason.TOOL_CALLS if has_tools else FinishReason.COMPLETED
    return FinishReason.UNKNOWN


def _anthropic_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    input_tokens = raw.get("input_tokens")
    output_tokens = raw.get("output_tokens")
    total = None
    if isinstance(input_tokens, int) and isinstance(output_tokens, int):
        total = input_tokens + output_tokens
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=raw.get("cache_read_input_tokens"),
        cache_write_tokens=raw.get("cache_creation_input_tokens"),
        total_tokens=total,
        native=raw,
    )
