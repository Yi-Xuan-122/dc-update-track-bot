"""工具领域模型：定义、策略、上下文与结构化结果。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from src.llm.types import ImagePart, ToolResult as LLMToolResult


def image_label(image: ImagePart, index: int) -> str:
    """返回图片的稳定标识；没有用途标签时使用原始索引。"""

    label = str(image.label or "").strip()
    return label or f"image[{index}]"


class Effect(str, Enum):
    READ_ONLY = "READ_ONLY"
    WRITE = "WRITE"
    DESTRUCTIVE = "DESTRUCTIVE"
    UNKNOWN = "UNKNOWN"


class Authority(str, Enum):
    AGENT_AUTHORITY = "AGENT_AUTHORITY"
    CALLER_AUTHORITY = "CALLER_AUTHORITY"


class ToolStatus(str, Enum):
    SUCCESS = "SUCCESS"
    INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
    ACCESS_DENIED = "ACCESS_DENIED"
    UNAVAILABLE = "UNAVAILABLE"
    EXECUTION_ERROR = "EXECUTION_ERROR"
    TIMEOUT = "TIMEOUT"
    CANCELLED = "CANCELLED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"


class ToolSource(str, Enum):
    LOCAL = "local"
    MCP = "mcp"


@dataclass(frozen=True)
class ToolContext:
    agent_id: str
    user_id: int
    guild_id: int | None
    channel_id: int
    trigger_message_id: int
    is_admin: bool = False
    guild_permissions: frozenset[str] = frozenset()
    generation: int = 0
    snapshot_id: str = ""


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    source: ToolSource
    internal_name: str
    output_schema: dict[str, Any] | None = None
    version: str = "1"


@dataclass(frozen=True)
class ToolPolicy:
    authority: Authority = Authority.AGENT_AUTHORITY
    effect: Effect = Effect.READ_ONLY
    allowed_in_dm: bool = True
    requires_admin: bool = False
    required_permissions: tuple[str, ...] = ()
    concurrent_safe: bool = False
    enabled: bool = True


@dataclass(frozen=True)
class ToolRunOutput:
    content: str
    structured: Any | None = None
    status: ToolStatus = ToolStatus.SUCCESS
    error_code: str | None = None
    images: tuple[ImagePart, ...] = ()


@dataclass(frozen=True)
class ToolResultRecord:
    call_id: str
    name: str
    status: ToolStatus
    content: str
    structured_content: Any | None = None
    error_code: str | None = None
    duration_ms: int = 0
    truncated: bool = False
    execution_id: str = ""
    images: tuple[ImagePart, ...] = ()
    provider_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is ToolStatus.SUCCESS

    def to_llm_result(self, name: str | None = None) -> LLMToolResult:
        content = self.content
        if self.images:
            refs = ", ".join(
                f"{image_label(image, index)} "
                f"({image.mime_type or 'image'}, "
                f"{len(image.data or b'')} bytes)"
                for index, image in enumerate(self.images)
            )
            content += f"\n[attached images: {refs}]"
        return LLMToolResult(
            call_id=self.call_id,
            name=name or self.name,
            content=content,
            is_error=not self.ok,
            images=self.images,
            provider_id=self.provider_id,
        )


@dataclass(frozen=True)
class ToolSnapshot:
    versions: tuple[tuple[str, str], ...] = ()
    names: frozenset[str] = field(default_factory=frozenset)

    def allows(self, name: str, version: str) -> bool:
        return (name, version) in self.versions
