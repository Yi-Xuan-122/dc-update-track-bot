"""Agent 状态与请求/结果模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from src.llm.types import (
    ContentPart,
    FinishReason,
    ImagePart,
    Message,
    TextPart,
    Usage,
)
from src.tools.models import ToolDefinition


class AgentState(str, Enum):
    PREPARING = "PREPARING"
    REQUESTING = "REQUESTING"
    PROCESSING = "PROCESSING"
    TOOL_VALIDATION = "TOOL_VALIDATION"
    TOOL_EXECUTION = "TOOL_EXECUTION"
    TOOL_RESULT = "TOOL_RESULT"
    RESPONDING = "RESPONDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMEOUT = "TIMEOUT"
    LIMIT_REACHED = "LIMIT_REACHED"


TERMINAL_STATES = frozenset(
    {
        AgentState.COMPLETED,
        AgentState.FAILED,
        AgentState.CANCELLED,
        AgentState.TIMEOUT,
        AgentState.LIMIT_REACHED,
    }
)

TRANSITIONS: dict[AgentState, frozenset[AgentState]] = {
    AgentState.PREPARING: frozenset(
        {
            AgentState.REQUESTING,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.TIMEOUT,
        }
    ),
    AgentState.REQUESTING: frozenset(
        {
            AgentState.PROCESSING,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.TIMEOUT,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.PROCESSING: frozenset(
        {
            AgentState.REQUESTING,
            AgentState.TOOL_VALIDATION,
            AgentState.RESPONDING,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.TIMEOUT,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.TOOL_VALIDATION: frozenset(
        {
            AgentState.TOOL_EXECUTION,
            AgentState.TOOL_RESULT,
            AgentState.REQUESTING,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.TIMEOUT,
        }
    ),
    AgentState.TOOL_EXECUTION: frozenset(
        {
            AgentState.TOOL_RESULT,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.TIMEOUT,
        }
    ),
    AgentState.TOOL_RESULT: frozenset(
        {
            AgentState.REQUESTING,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.TIMEOUT,
            AgentState.LIMIT_REACHED,
        }
    ),
    AgentState.RESPONDING: frozenset(
        {AgentState.COMPLETED, AgentState.FAILED}
    ),
}


class AgentError(Exception):
    def __init__(self, message: str, *, code: str = "agent_error") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass(frozen=True)
class InputSource:
    """当前请求中触发消息自身的真实业务输入位置。

    Chat 请求会把历史上下文、时间、楼层、身份标签、媒体占位与成员列表
    并入同一条 USER 消息，因此不能只凭该消息存在文本就判定当前输入有效。
    这里记录触发消息贡献的部分下标与真实文本标记，供 Agent 在图片解析后
    按来源判断；不参与历史上下文与其他调用方的判断。
    """

    # 触发消息所在的 USER 消息下标；-1 表示触发消息未进入本次请求。
    message_index: int
    # 触发消息自身是否包含真实业务文本（正文、转发正文或 Embed 正文）。
    has_business_text: bool
    # 触发消息贡献的文本部分下标（文本包含系统生成的包装描述）。
    text_part_indexes: tuple[int, ...] = ()
    # 触发消息贡献的图片部分下标。
    image_part_indexes: tuple[int, ...] = ()

    def is_effective(self, parts: tuple[ContentPart, ...]) -> bool:
        """按来源判断当前输入是否仍然包含可发送给模型的内容。"""

        if self.has_business_text:
            for index in self.text_part_indexes:
                if index < len(parts):
                    part = parts[index]
                    if isinstance(part, TextPart) and part.text.strip():
                        return True
        for index in self.image_part_indexes:
            if index < len(parts) and isinstance(parts[index], ImagePart):
                return True
        return False


@dataclass(frozen=True)
class AgentRequest:
    messages: tuple[Message, ...]
    system: str | None = None
    tool_mode: str = "disabled"
    prefix_prompt: str = ""
    tool_retry_prefix_prompt: str = ""
    max_rounds: int = 16
    max_calls: int = 64
    stop_sequences: tuple[str, ...] = ()
    stream: bool = False
    # Chat 上下文中的图片属于可选媒体：单张加载失败时用文本占位并继续。
    # 其他业务保持 False，继续把图片视为请求成立的必要条件。
    optional_images: bool = False
    # Chat 在生成 Custom Tool 提示词时确定的可见集合；None 表示由 Agent
    # 自行从当前注册表解析。传入空元组表示明确不暴露任何工具。
    tool_definitions: tuple[ToolDefinition, ...] | None = None
    # Chat 请求的真实输入来源；None 表示调用方未提供结构化来源，保持
    # 既有的“最后一条 USER 消息”判断语义。
    input_source: InputSource | None = None


@dataclass(frozen=True)
class AgentResult:
    state: AgentState
    text: str = ""
    usage: Usage = field(default_factory=Usage)
    finish_reason: FinishReason = FinishReason.UNKNOWN
    rounds: int = 0
    tool_calls: int = 0
    tool_results: tuple[Any, ...] = ()
    error_code: str | None = None
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.state is AgentState.COMPLETED
