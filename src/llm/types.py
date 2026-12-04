"""LLM 统一类型与协议错误。

这些类型只描述模型交互，不依赖 discord.py 或具体供应商 SDK。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class Role(str, Enum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class FinishReason(str, Enum):
    COMPLETED = "COMPLETED"
    TOOL_CALLS = "TOOL_CALLS"
    MAX_TOKENS = "MAX_TOKENS"
    STOP_SEQUENCE = "STOP_SEQUENCE"
    BLOCKED = "BLOCKED"
    CONTINUATION_REQUIRED = "CONTINUATION_REQUIRED"
    UNKNOWN = "UNKNOWN"


class LLMError(Exception):
    def __init__(
        self,
        message: str,
        *,
        category: str = "protocol",
        status: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
        stage: str | None = None,
        reason: str | None = None,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.category = category
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        self.stage = stage
        self.reason = reason
        self.field = field


class LLMConfigError(LLMError):
    def __init__(
        self,
        message: str,
        *,
        stage: str = "request_build",
        reason: str | None = None,
        field: str | None = None,
    ) -> None:
        super().__init__(
            message,
            category="config",
            retryable=False,
            stage=stage,
            reason=reason,
            field=field,
        )


class LLMProtocolError(LLMError):
    def __init__(
        self,
        message: str,
        *,
        stage: str | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(
            message,
            category="protocol",
            retryable=False,
            stage=stage,
            reason=reason,
        )


class LLMAuthError(LLMError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message, category="auth", status=status, retryable=False)


class LLMRateLimitError(LLMError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(
            message,
            category="rate_limit",
            status=429,
            retryable=True,
            retry_after=retry_after,
        )


class LLMTimeoutError(LLMError):
    def __init__(self, message: str) -> None:
        super().__init__(message, category="timeout", retryable=True)


@dataclass(frozen=True)
class TextPart:
    text: str


@dataclass(frozen=True)
class ImagePart:
    url: str | None = None
    data: bytes | None = None
    mime_type: str = ""
    # 简单稳定的用途标签，用于维持图片与工具正文描述的对应关系。
    label: str = ""

    def __post_init__(self) -> None:
        if self.url is None and self.data is None:
            raise ValueError("ImagePart 必须包含 url 或 data")
        if self.data is not None and not self.mime_type:
            raise ValueError("ImagePart 使用 data 时必须提供 mime_type")
        if self.label and not isinstance(self.label, str):
            raise ValueError("ImagePart 用途标签必须是字符串")
        if self.label and len(self.label) > 64:
            raise ValueError("ImagePart 用途标签过长")


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    native: Mapping[str, Any] | None = None
    # 供应商原生调用 ID 仅在协议确实提供时保存；没有时保持 None，
    # 不能用内部关联 ID 伪造协议字段。
    provider_id: str | None = None


@dataclass(frozen=True)
class ToolCallPart:
    call: ToolCall


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False
    images: tuple[ImagePart, ...] = ()
    provider_id: str | None = None


@dataclass(frozen=True)
class ToolResultPart:
    result: ToolResult


@dataclass(frozen=True)
class ThinkingPart:
    text: str
    signature: str | None = None


ContentPart = TextPart | ImagePart | ToolCallPart | ToolResultPart | ThinkingPart


@dataclass(frozen=True)
class Message:
    role: Role
    parts: tuple[ContentPart, ...]
    native: Mapping[str, Any] | None = None

    def text(self) -> str:
        return "".join(part.text for part in self.parts if isinstance(part, TextPart))

    def images(self) -> tuple[ImagePart, ...]:
        return tuple(part for part in self.parts if isinstance(part, ImagePart))

    def tool_calls(self) -> tuple[ToolCall, ...]:
        return tuple(
            part.call for part in self.parts if isinstance(part, ToolCallPart)
        )

    def tool_results(self) -> tuple[ToolResult, ...]:
        return tuple(
            part.result for part in self.parts if isinstance(part, ToolResultPart)
        )


@dataclass(frozen=True)
class ToolDeclaration:
    name: str
    description: str
    parameters: dict[str, Any]

    def __post_init__(self) -> None:
        if not self.name or len(self.name) > 128:
            raise ValueError("工具名称无效")
        if not isinstance(self.parameters, dict):
            raise ValueError("工具参数必须是 JSON Schema 对象")


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    total_tokens: int | None = None
    native: Mapping[str, Any] = field(default_factory=dict)

    def merged(self, other: "Usage | None") -> "Usage":
        if other is None:
            return self

        def pick(first: int | None, second: int | None) -> int | None:
            return second if second is not None else first

        native = dict(self.native)
        native.update(dict(other.native))
        return Usage(
            input_tokens=pick(self.input_tokens, other.input_tokens),
            output_tokens=pick(self.output_tokens, other.output_tokens),
            reasoning_tokens=pick(self.reasoning_tokens, other.reasoning_tokens),
            cache_read_tokens=pick(self.cache_read_tokens, other.cache_read_tokens),
            cache_write_tokens=pick(self.cache_write_tokens, other.cache_write_tokens),
            total_tokens=pick(self.total_tokens, other.total_tokens),
            native=native,
        )

    def added(self, other: "Usage | None") -> "Usage":
        """跨独立请求累计 Usage。

        任一字段在任一轮缺失时保持 None，不能把未知当作 0。
        """

        if other is None:
            return self

        def add(first: int | None, second: int | None) -> int | None:
            if first is None or second is None:
                return None
            return first + second

        native = dict(self.native)
        native.update(dict(other.native))
        return Usage(
            input_tokens=add(self.input_tokens, other.input_tokens),
            output_tokens=add(self.output_tokens, other.output_tokens),
            reasoning_tokens=add(
                self.reasoning_tokens, other.reasoning_tokens
            ),
            cache_read_tokens=add(
                self.cache_read_tokens, other.cache_read_tokens
            ),
            cache_write_tokens=add(
                self.cache_write_tokens, other.cache_write_tokens
            ),
            total_tokens=add(self.total_tokens, other.total_tokens),
            native=native,
        )


@dataclass(frozen=True)
class LLMRequest:
    messages: tuple[Message, ...]
    system: str | None = None
    tools: tuple[ToolDeclaration, ...] = ()
    stream: bool = False
    max_tokens: int | None = None
    temperature: float | None = None
    stop_sequences: tuple[str, ...] = ()
    extra_body: Mapping[str, Any] = field(default_factory=dict)
    extra_headers: Mapping[str, str] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.messages:
            raise ValueError("消息列表不能为空")
        names = [tool.name for tool in self.tools]
        if len(names) != len(set(names)):
            raise ValueError("工具名称重复")
        for message in self.messages:
            if message.role is Role.SYSTEM:
                if any(not isinstance(part, TextPart) for part in message.parts):
                    raise ValueError("system 消息只能包含文本")
            elif message.role is Role.TOOL:
                if not message.parts or any(
                    not isinstance(part, ToolResultPart) for part in message.parts
                ):
                    raise ValueError("tool 消息只能包含工具结果")
            elif message.role is Role.ASSISTANT:
                if any(
                    not isinstance(part, (TextPart, ToolCallPart, ThinkingPart))
                    for part in message.parts
                ):
                    raise ValueError("assistant 消息包含非法内容")
            elif message.role is Role.USER:
                if any(
                    not isinstance(part, (TextPart, ImagePart))
                    for part in message.parts
                ):
                    raise ValueError("user 消息包含非法内容")


@dataclass(frozen=True)
class LLMDelta:
    text: str = ""
    tool_call: "ToolCallDelta | None" = None
    finish_reason: FinishReason | None = None
    usage: Usage | None = None
    thinking: ThinkingPart | None = None
    native_block: Mapping[str, Any] | None = None
    native_index: int | None = None


@dataclass(frozen=True)
class ToolCallDelta:
    index: int
    id: str | None = None
    name: str | None = None
    arguments_delta: str = ""
    replace_arguments: bool = False
    native: Mapping[str, Any] | None = None
    provider_id: str | None = None


@dataclass(frozen=True)
class LLMResponse:
    text: str
    tool_calls: tuple[ToolCall, ...]
    finish_reason: FinishReason
    usage: Usage
    assistant: Message
    native: Mapping[str, Any] = field(default_factory=dict)


def user_message(text: str, image_urls: tuple[str, ...] = ()) -> Message:
    parts: list[ContentPart] = []
    if text:
        parts.append(TextPart(text))
    for url in image_urls:
        parts.append(ImagePart(url=url))
    return Message(role=Role.USER, parts=tuple(parts))


def assistant_message(text: str, tool_calls: tuple[ToolCall, ...] = ()) -> Message:
    parts: list[ContentPart] = []
    if text:
        parts.append(TextPart(text))
    for call in tool_calls:
        parts.append(ToolCallPart(call))
    return Message(role=Role.ASSISTANT, parts=tuple(parts))


def tool_result_message(results: tuple[ToolResult, ...]) -> Message:
    return Message(
        role=Role.TOOL,
        parts=tuple(ToolResultPart(result) for result in results),
    )


def parse_scalar_mapping(text: str, *, max_lines: int = 256) -> dict[str, Any]:
    """解析原 ADDITIONAL_HEADER/BODY_ARGUMENT 的 YAML 标量映射。

    只接受 ``- key: scalar``，不接受嵌套对象、列表对象或重复键。
    """
    if not text or not text.strip():
        return {}
    result: dict[str, Any] = {}
    lines = text.strip().splitlines()
    if len(lines) > max_lines:
        raise LLMConfigError("附加配置行数超过上限")
    for line in lines:
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        if not cleaned.startswith("-"):
            raise LLMConfigError(
                "附加配置行必须以 '-' 开头",
                stage="config_preflight",
                reason="invalid_line",
            )
        content = cleaned.lstrip("-").strip()
        key, separator, value = content.partition(":")
        if not separator:
            raise LLMConfigError(
                "附加配置行缺少冒号",
                stage="config_preflight",
                reason="invalid_line",
            )
        key = key.strip()
        if not key or len(key) > 128:
            raise LLMConfigError(
                "附加配置键无效",
                stage="config_preflight",
                reason="invalid_key",
            )
        if key in result:
            raise LLMConfigError(
                f"附加配置键重复: {key}",
                stage="config_preflight",
                reason="duplicate_key",
                field=key,
            )
        value = value.strip()
        if len(value) > 4096:
            raise LLMConfigError(
                "附加配置值过长",
                stage="config_preflight",
                reason="value_too_long",
                field=key,
            )
        if re.fullmatch(r"-?\d+", value):
            result[key] = int(value)
        elif re.fullmatch(r"-?\d+\.\d+", value):
            result[key] = float(value)
        elif value.lower() == "true":
            result[key] = True
        elif value.lower() == "false":
            result[key] = False
        else:
            result[key] = value
    return result


class ToolCallAccumulator:
    """把流式工具调用增量组装为完整调用。"""

    def __init__(self) -> None:
        self._entries: dict[int, dict[str, Any]] = {}

    def apply(self, delta: ToolCallDelta) -> None:
        entry = self._entries.setdefault(
            delta.index,
            {
                "id": None,
                "name": None,
                "arguments": "",
                "native": None,
                "provider_id": None,
            },
        )
        if delta.id:
            entry["id"] = delta.id
        if delta.name:
            entry["name"] = delta.name
        if delta.provider_id:
            entry["provider_id"] = delta.provider_id
        if delta.native is not None:
            entry["native"] = delta.native
        if delta.replace_arguments:
            entry["arguments"] = delta.arguments_delta
        else:
            entry["arguments"] += delta.arguments_delta

    def build(self) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index in sorted(self._entries):
            entry = self._entries[index]
            name = entry["name"]
            if not name:
                raise LLMProtocolError("流式工具调用缺少名称")
            raw_arguments = entry["arguments"] or "{}"
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError as exc:
                raise LLMProtocolError("流式工具调用参数不是合法 JSON") from exc
            if not isinstance(arguments, dict):
                raise LLMProtocolError("流式工具调用参数必须是对象")
            calls.append(
                ToolCall(
                    id=entry["id"] or f"call-{index}",
                    name=str(name),
                    arguments=arguments,
                    native=entry["native"],
                    provider_id=entry["provider_id"],
                )
            )
        return tuple(calls)
