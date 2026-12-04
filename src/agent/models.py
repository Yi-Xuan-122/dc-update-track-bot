"""Agent 状态与请求/结果模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from src.llm.types import FinishReason, Message, Usage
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
