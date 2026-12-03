"""Gemini GenerateContent 原生 Adapter。"""

from __future__ import annotations

import base64
import hashlib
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


class GeminiProvider(BaseProvider):
    format_name = "gemini"
    default_base_url = "https://generativelanguage.googleapis.com"

    def __init__(self, settings: LLMSettings, transport: Transport) -> None:
        super().__init__(settings, transport)
        self.protected_body_keys = frozenset(
            {"contents", "systemInstruction", "tools", "generationConfig", "model"}
        )

    def _auth_headers(self) -> dict[str, str]:
        if not self.settings.api_key:
            return {}
        return {"x-goog-api-key": self.settings.api_key}

    @staticmethod
    def _tool_schema(parameters: Mapping[str, Any]) -> dict[str, Any]:
        return _gemini_schema(dict(parameters))

    async def complete(self, request: LLMRequest) -> LLMResponse:
        body = self._build_body(request)
        data = await self.transport.post_json(
            self._url(stream=False),
            self._headers(request, stream=False),
            body,
        )
        return self._parse_response(data)

    async def stream(self, request: LLMRequest) -> AsyncIterator[LLMDelta]:
        body = self._build_body(request)
        async for event in self.transport.post_sse(
            self._url(stream=True),
            self._headers(request, stream=True),
            body,
        ):
            data = _decode_event(event)
            for delta in self._parse_stream_event(data):
                yield delta

    def _url(self, *, stream: bool) -> str:
        if stream:
            url = self._endpoint(
                "/v1beta/models/{model}:streamGenerateContent?alt=sse"
            )
            if "alt=sse" not in url:
                url += ("&" if "?" in url else "?") + "alt=sse"
            return url
        return self._endpoint("/v1beta/models/{model}:generateContent")

    def _build_body(self, request: LLMRequest) -> dict[str, Any]:
        contents: list[dict[str, Any]] = []
        for message in request.messages:
            if message.role is Role.SYSTEM:
                continue
            self._append_content(contents, *self._convert_message(message))
        body: dict[str, Any] = {"contents": contents}
        system = self._system_text(request)
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        tools: list[dict[str, Any]] = []
        if request.tools:
            tools.append(
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": self._tool_schema(tool.parameters),
                        }
                        for tool in request.tools
                    ]
                }
            )
        if self.settings.gemini_search:
            tools.append({"google_search": {}})
        if tools:
            body["tools"] = tools
        config: dict[str, Any] = {}
        if request.max_tokens is not None:
            config["maxOutputTokens"] = request.max_tokens
        if request.temperature is not None:
            config["temperature"] = request.temperature
        if request.stop_sequences:
            config["stopSequences"] = list(request.stop_sequences)
        if config:
            body["generationConfig"] = config
        return self._body(request, body)

    def _system_text(self, request: LLMRequest) -> str:
        parts: list[str] = []
        if request.system:
            parts.append(request.system)
        for message in request.messages:
            if message.role is Role.SYSTEM and message.text():
                parts.append(message.text())
        return "\n\n".join(parts)

    @staticmethod
    def _append_content(
        contents: list[dict[str, Any]], role: str, parts: list[dict[str, Any]]
    ) -> None:
        if not parts:
            return
        if contents and contents[-1].get("role") == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    def _convert_message(
        self, message: Message
    ) -> tuple[str, list[dict[str, Any]]]:
        if message.role is Role.TOOL:
            parts: list[dict[str, Any]] = []
            for result in message.tool_results():
                parts.append(
                    {
                        "functionResponse": {
                            "name": result.name,
                            "response": {
                                "content": result.content,
                                "is_error": result.is_error,
                            },
                        }
                    }
                )
                for image in result.images:
                    if image.data is None:
                        continue
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": image.mime_type,
                                "data": base64.b64encode(image.data).decode(
                                    "ascii"
                                ),
                            }
                        }
                    )
            return "user", parts
        if message.role is Role.ASSISTANT:
            parts: list[dict[str, Any]] = []
            for part in message.parts:
                if isinstance(part, TextPart):
                    parts.append({"text": part.text})
                elif isinstance(part, ToolCallPart):
                    if part.call.native and "functionCall" in part.call.native:
                        parts.append(dict(part.call.native))
                    else:
                        parts.append(
                            {
                                "functionCall": {
                                    "name": part.call.name,
                                    "args": part.call.arguments,
                                }
                            }
                        )
                elif isinstance(part, ThinkingPart):
                    thought: dict[str, Any] = {
                        "text": part.text,
                        "thought": True,
                    }
                    if part.signature:
                        thought["thoughtSignature"] = part.signature
                    parts.append(thought)
            return "model", parts

        parts = []
        for part in message.parts:
            if isinstance(part, TextPart):
                parts.append({"text": part.text})
            elif isinstance(part, ImagePart):
                if part.data is None:
                    raise LLMProtocolError("Gemini 图片必须先由 Media Service 解析")
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": part.mime_type,
                            "data": base64.b64encode(part.data).decode("ascii"),
                        }
                    }
                )
        return "user", parts

    def _parse_response(self, data: Mapping[str, Any]) -> LLMResponse:
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            blocked = bool(data.get("promptFeedback", {}).get("blockReason"))
            return LLMResponse(
                text="",
                tool_calls=(),
                finish_reason=FinishReason.BLOCKED if blocked else FinishReason.UNKNOWN,
                usage=_gemini_usage(data.get("usageMetadata")),
                assistant=Message(role=Role.ASSISTANT, parts=()),
                native=data,
            )
        candidate = candidates[0]
        content = candidate.get("content") or {}
        parts = content.get("parts") or []
        text, thinking, calls = _parse_parts(parts)
        finish = _gemini_finish(candidate.get("finishReason"), bool(calls))
        assistant_parts: list[Any] = []
        if text:
            assistant_parts.append(TextPart(text))
        assistant_parts.extend(thinking)
        assistant_parts.extend(ToolCallPart(call) for call in calls)
        return LLMResponse(
            text=text,
            tool_calls=calls,
            finish_reason=finish,
            usage=_gemini_usage(data.get("usageMetadata")),
            assistant=Message(
                role=Role.ASSISTANT,
                parts=tuple(assistant_parts),
                native=content,
            ),
            native=data,
        )

    def _parse_stream_event(self, data: Mapping[str, Any]) -> list[LLMDelta]:
        if "error" in data:
            raise LLMError("Gemini 流式返回错误", retryable=False)
        deltas: list[LLMDelta] = []
        candidates = data.get("candidates")
        if isinstance(candidates, list) and candidates:
            candidate = candidates[0]
            content = candidate.get("content") or {}
            for index, part in enumerate(content.get("parts") or []):
                if "text" in part and not part.get("thought"):
                    deltas.append(LLMDelta(text=str(part.get("text") or "")))
                elif "functionCall" in part:
                    call = part["functionCall"]
                    name = call.get("name") or "unknown"
                    arguments = call.get("args") or {}
                    encoded = json.dumps(
                        arguments, ensure_ascii=False, sort_keys=True
                    )
                    index = int(
                        hashlib.sha1(
                            f"{name}:{encoded}".encode("utf-8")
                        ).hexdigest()[:8],
                        16,
                    )
                    deltas.append(
                        LLMDelta(
                            tool_call=ToolCallDelta(
                                index=index,
                                id=f"gemini-{index}",
                                name=name,
                                arguments_delta=encoded,
                                replace_arguments=True,
                            )
                        )
                    )
            finish = _gemini_finish(
                candidate.get("finishReason"), False
            )
            if finish is not FinishReason.UNKNOWN:
                deltas.append(LLMDelta(finish_reason=finish))
        feedback = data.get("promptFeedback") or {}
        if feedback.get("blockReason"):
            deltas.append(LLMDelta(finish_reason=FinishReason.BLOCKED))
        usage = _gemini_usage(data.get("usageMetadata"))
        if usage.native:
            deltas.append(LLMDelta(usage=usage))
        return deltas


def _decode_event(event: SSEEvent) -> dict[str, Any]:
    try:
        data = json.loads(event.data)
    except json.JSONDecodeError as exc:
        raise LLMProtocolError("Gemini SSE 数据不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise LLMProtocolError("Gemini SSE 数据必须是对象")
    return data


def _parse_parts(
    parts: list[dict[str, Any]],
) -> tuple[str, tuple[ThinkingPart, ...], tuple[ToolCall, ...]]:
    text_parts: list[str] = []
    thinking: list[ThinkingPart] = []
    calls: list[ToolCall] = []
    for index, part in enumerate(parts):
        if "text" in part:
            text = str(part.get("text") or "")
            if part.get("thought"):
                thinking.append(
                    ThinkingPart(
                        text=text,
                        signature=part.get("thoughtSignature"),
                    )
                )
            else:
                text_parts.append(text)
        if "functionCall" in part:
            call = part["functionCall"]
            name = call.get("name")
            if not name:
                raise LLMProtocolError("Gemini 工具调用缺少名称")
            args = call.get("args") or {}
            if not isinstance(args, dict):
                raise LLMProtocolError("Gemini 工具参数必须是对象")
            calls.append(
                ToolCall(
                    id=f"gemini-{index}",
                    name=str(name),
                    arguments=args,
                    native=part,
                )
            )
    return "".join(text_parts), tuple(thinking), tuple(calls)


def _gemini_finish(value: Any, has_tools: bool) -> FinishReason:
    if value == "STOP":
        return FinishReason.TOOL_CALLS if has_tools else FinishReason.COMPLETED
    if value == "MAX_TOKENS":
        return FinishReason.MAX_TOKENS
    if value in {
        "SAFETY",
        "RECITATION",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "IMAGE_SAFETY",
    }:
        return FinishReason.BLOCKED
    if value == "MALFORMED_FUNCTION_CALL":
        raise LLMProtocolError("Gemini 返回格式错误的函数调用")
    return FinishReason.UNKNOWN


def _gemini_schema(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key == "type" and isinstance(item, str):
                result[key] = item.upper()
            else:
                result[key] = _gemini_schema(item)
        return result
    if isinstance(value, list):
        return [_gemini_schema(item) for item in value]
    return value


def _gemini_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    return Usage(
        input_tokens=raw.get("promptTokenCount"),
        output_tokens=raw.get("candidatesTokenCount"),
        reasoning_tokens=raw.get("thoughtsTokenCount"),
        cache_read_tokens=raw.get("cachedContentTokenCount"),
        total_tokens=raw.get("totalTokenCount"),
        native=raw,
    )
