"""OpenAI Chat Completions 原生 Adapter。"""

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
    ToolCall,
    ToolCallDelta,
    Usage,
    assistant_message,
)


class OpenAIProvider(BaseProvider):
    format_name = "openai"
    default_base_url = "https://api.openai.com"

    def __init__(self, settings: LLMSettings, transport: Transport) -> None:
        super().__init__(settings, transport)
        self.protected_body_keys = frozenset(
            {
                "model",
                "messages",
                "tools",
                "tool_choice",
                "stream",
                "system",
                "max_tokens",
                "temperature",
                "stop",
            }
        )

    def _auth_headers(self) -> dict[str, str]:
        if not self.settings.api_key:
            return {}
        return {"Authorization": f"Bearer {self.settings.api_key}"}

    async def complete(self, request: LLMRequest) -> LLMResponse:
        body = self._build_body(request, stream=False)
        data = await self.transport.post_json(
            self._endpoint("/v1/chat/completions"),
            self._headers(request, stream=False),
            body,
        )
        return self._parse_response(data)

    async def stream(self, request: LLMRequest) -> AsyncIterator[LLMDelta]:
        body = self._build_body(request, stream=True)
        async for event in self.transport.post_sse(
            self._endpoint("/v1/chat/completions"),
            self._headers(request, stream=True),
            body,
        ):
            if event.data.strip() == "[DONE]":
                break
            data = _decode_event(event)
            for delta in self._parse_stream_event(data):
                yield delta

    def _build_body(self, request: LLMRequest, *, stream: bool) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        for message in request.messages:
            if message.role is Role.SYSTEM:
                continue
            messages.extend(self._convert_message(message))
        system = self._system_text(request)
        if system:
            messages.insert(0, {"role": "system", "content": system})
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": stream,
        }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": self._tool_schema(tool.parameters),
                    },
                }
                for tool in request.tools
            ]
            body["tool_choice"] = "auto"
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.stop_sequences:
            body["stop"] = list(request.stop_sequences)
        return self._body(request, body)

    def _system_text(self, request: LLMRequest) -> str:
        parts: list[str] = []
        if request.system:
            parts.append(request.system)
        for message in request.messages:
            if message.role is Role.SYSTEM and message.text():
                parts.append(message.text())
        return "\n\n".join(parts)

    def _convert_message(self, message: Message) -> list[dict[str, Any]]:
        if message.role is Role.SYSTEM:
            return [{"role": "system", "content": message.text()}]
        if message.role is Role.TOOL:
            items: list[dict[str, Any]] = []
            image_content: list[dict[str, Any]] = []
            for result in message.tool_results():
                items.append(
                    {
                        "role": "tool",
                        "tool_call_id": result.call_id,
                        "content": result.content,
                    }
                )
                for image in result.images:
                    if image.data is not None:
                        encoded = base64.b64encode(image.data).decode("ascii")
                        url = f"data:{image.mime_type};base64,{encoded}"
                    elif image.url:
                        url = image.url
                    else:
                        continue
                    image_content.append(
                        {"type": "image_url", "image_url": {"url": url}}
                    )
            # 所有 tool 消息必须连续跟随 assistant 的 tool_calls；图片
            # 作为后续独立 user 消息，不得插在 tool 消息之间。
            if image_content:
                image_content.insert(
                    0,
                    {
                        "type": "text",
                        "text": "Tool returned image content.",
                    },
                )
                items.append({"role": "user", "content": image_content})
            return items
        if message.role is Role.ASSISTANT:
            payload: dict[str, Any] = {"role": "assistant"}
            text = message.text()
            payload["content"] = text or None
            calls = message.tool_calls()
            if calls:
                payload["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.arguments, ensure_ascii=False),
                        },
                    }
                    for call in calls
                ]
            return [payload]

        content: list[dict[str, Any]] = []
        for part in message.parts:
            if isinstance(part, TextPart):
                content.append({"type": "text", "text": part.text})
            elif isinstance(part, ImagePart):
                if part.data is not None:
                    encoded = base64.b64encode(part.data).decode("ascii")
                    url = f"data:{part.mime_type};base64,{encoded}"
                else:
                    url = part.url or ""
                content.append({"type": "image_url", "image_url": {"url": url}})
        if len(content) == 1 and content[0]["type"] == "text":
            return [{"role": "user", "content": content[0]["text"]}]
        return [{"role": "user", "content": content}]

    def _parse_response(self, data: Mapping[str, Any]) -> LLMResponse:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMProtocolError("OpenAI 响应缺少 choices")
        choice = choices[0]
        message = choice.get("message") or {}
        text = _content_text(message.get("content"))
        tool_calls = _parse_tool_calls(message.get("tool_calls"))
        finish = _openai_finish(choice.get("finish_reason"), bool(tool_calls))
        usage = _openai_usage(data.get("usage"))
        assistant = assistant_message(text, tool_calls)
        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            finish_reason=finish,
            usage=usage,
            assistant=assistant,
            native=dict(message),
        )

    def _parse_stream_event(self, data: Mapping[str, Any]) -> list[LLMDelta]:
        deltas: list[LLMDelta] = []
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            choice = choices[0]
            delta = choice.get("delta") or {}
            text = _content_text(delta.get("content"))
            for index, raw_call in enumerate(delta.get("tool_calls") or []):
                function = raw_call.get("function") or {}
                call_index = raw_call.get("index", index)
                deltas.append(
                    LLMDelta(
                        tool_call=ToolCallDelta(
                            index=int(call_index),
                            id=raw_call.get("id"),
                            name=function.get("name"),
                            arguments_delta=function.get("arguments") or "",
                        )
                    )
                )
            finish = _openai_finish(choice.get("finish_reason"), False)
            if text or finish is not FinishReason.UNKNOWN:
                deltas.append(LLMDelta(text=text, finish_reason=finish))
        usage = _openai_usage(data.get("usage"))
        if usage.native:
            deltas.append(LLMDelta(usage=usage))
        return deltas


def _decode_event(event: SSEEvent) -> dict[str, Any]:
    try:
        data = json.loads(event.data)
    except json.JSONDecodeError as exc:
        raise LLMProtocolError("OpenAI SSE 数据不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise LLMProtocolError("OpenAI SSE 数据必须是对象")
    if "error" in data:
        raise LLMError("OpenAI 流式返回错误", retryable=False)
    return data


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return ""


def _parse_tool_calls(raw_calls: Any) -> tuple[ToolCall, ...]:
    if not raw_calls:
        return ()
    if not isinstance(raw_calls, list):
        raise LLMProtocolError("OpenAI tool_calls 必须是数组")
    calls: list[ToolCall] = []
    for index, raw in enumerate(raw_calls):
        function = raw.get("function") or {}
        name = function.get("name")
        if not name:
            raise LLMProtocolError("OpenAI 工具调用缺少名称")
        arguments_text = function.get("arguments") or "{}"
        try:
            arguments = json.loads(arguments_text)
        except json.JSONDecodeError as exc:
            raise LLMProtocolError("OpenAI 工具参数不是合法 JSON") from exc
        if not isinstance(arguments, dict):
            raise LLMProtocolError("OpenAI 工具参数必须是对象")
        calls.append(
            ToolCall(
                id=str(raw.get("id") or f"call-{index}"),
                name=str(name),
                arguments=arguments,
                native=raw,
            )
        )
    return tuple(calls)


def _openai_finish(value: Any, has_tools: bool) -> FinishReason:
    if value == "tool_calls" or value == "function_call":
        return FinishReason.TOOL_CALLS
    if value == "length":
        return FinishReason.MAX_TOKENS
    if value == "content_filter":
        return FinishReason.BLOCKED
    if value == "stop":
        return FinishReason.TOOL_CALLS if has_tools else FinishReason.COMPLETED
    return FinishReason.UNKNOWN


def _openai_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    prompt_details = raw.get("prompt_tokens_details") or {}
    completion_details = raw.get("completion_tokens_details") or {}
    return Usage(
        input_tokens=raw.get("prompt_tokens"),
        output_tokens=raw.get("completion_tokens"),
        reasoning_tokens=completion_details.get("reasoning_tokens"),
        cache_read_tokens=prompt_details.get("cached_tokens"),
        total_tokens=raw.get("total_tokens"),
        native=raw,
    )
