"""History Service 的请求、任务与状态模型。

任务状态只允许显式合法转换；终止状态不可复活。Future 只由服务
内部持有，调用方通过 fetch() 取得结果，不接触队列或 Future。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, Sequence


class TaskState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    RATE_LIMITED = "rate_limited"
    RETRY_WAIT = "retry_wait"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"


TERMINAL_STATES = frozenset(
    {
        TaskState.COMPLETED,
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.TIMEOUT,
    }
)

TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.QUEUED: frozenset(
        {TaskState.RUNNING, TaskState.CANCELLED, TaskState.TIMEOUT}
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.QUEUED,
            TaskState.RATE_LIMITED,
            TaskState.RETRY_WAIT,
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.TIMEOUT,
        }
    ),
    TaskState.RATE_LIMITED: frozenset(
        {TaskState.QUEUED, TaskState.CANCELLED, TaskState.TIMEOUT}
    ),
    TaskState.RETRY_WAIT: frozenset(
        {TaskState.QUEUED, TaskState.CANCELLED, TaskState.TIMEOUT}
    ),
    TaskState.COMPLETED: frozenset(),
    TaskState.FAILED: frozenset(),
    TaskState.CANCELLED: frozenset(),
    TaskState.TIMEOUT: frozenset(),
}


class TaskTransitionError(RuntimeError):
    pass


class FetchError(Exception):
    """分页抓取错误。

    调用方必须给出是否可重试；403/404 与非法参数为永久失败。
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.status = status
        self.retry_after = retry_after


class PageFetcher(Protocol):
    async def __call__(
        self, channel_id: int, before: int | None, limit: int
    ) -> Sequence[Any]: ...


class Authorizer(Protocol):
    async def __call__(self, request: "HistoryRequest") -> None: ...


@dataclass(frozen=True)
class HistoryRequest:
    guild_id: int
    channel_id: int
    requester_id: int
    requested_count: int
    before_message_id: int | None = None
    context: str = ""
    timeout: float = 60.0

    def __post_init__(self) -> None:
        if self.requested_count <= 0:
            raise ValueError("requested_count 必须为正整数")
        if self.requested_count > 500_000:
            raise ValueError("requested_count 超出上限")
        if self.timeout <= 0:
            raise ValueError("timeout 必须为正数")
        if not self.channel_id or not self.requester_id:
            raise ValueError("channel_id、requester_id 不能为空")
        if self.guild_id < 0:
            raise ValueError("guild_id 不能为负数；0 表示私信频道")


@dataclass
class HistoryPage:
    messages: list[Any]
    next_before_message_id: int | None
    reached_end: bool = False


@dataclass
class HistoryTask:
    task_id: str
    request: HistoryRequest
    state: TaskState = TaskState.QUEUED
    cursor_before: int | None = None
    collected: list[Any] = field(default_factory=list)
    page_attempts: int = 0
    total_retries: int = 0
    created_at: float = 0.0
    deadline: float = 0.0
    generation: int = 0
    quota_acquired: bool = False
    future: asyncio.Future[list[Any]] | None = None

    def __post_init__(self) -> None:
        if self.cursor_before is None:
            self.cursor_before = self.request.before_message_id

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def transition(self, target: TaskState) -> None:
        if target is self.state:
            return
        if target not in TRANSITIONS[self.state]:
            raise TaskTransitionError(
                f"非法任务状态转换: {self.state.value} -> {target.value}"
            )
        self.state = target

    def finish(self, target: TaskState) -> None:
        if self.is_terminal:
            return
        self.transition(target)

    def remaining(self) -> int:
        return max(0, self.request.requested_count - len(self.collected))
