"""独立 Checkpoint Cache。

Checkpoint 只保存成功抓取的消息快照与游标，不保存 Task、Future、
协程或重试预算。Key 包含频道、固定锚点、数量与上下文，避免不同
请求错误复用同一份快照。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable

from src.scheduler.models import HistoryRequest


class CheckpointCapacityError(RuntimeError):
    pass


@dataclass(frozen=True)
class CheckpointKey:
    guild_id: int
    channel_id: int
    anchor_before_id: int | None
    requested_count: int
    context: str

    @classmethod
    def from_request(cls, request: HistoryRequest) -> "CheckpointKey":
        return cls(
            guild_id=request.guild_id,
            channel_id=request.channel_id,
            anchor_before_id=request.before_message_id,
            requested_count=request.requested_count,
            context=request.context,
        )


@dataclass
class Checkpoint:
    key: CheckpointKey
    messages: tuple[Any, ...]
    next_before_message_id: int | None
    created_at: float
    expires_at: float

    @property
    def message_count(self) -> int:
        return len(self.messages)

    def is_expired(self, now: float) -> bool:
        return now >= self.expires_at


class CheckpointCache:
    """有界 TTL + LRU 缓存。

    take() 是同步原子操作：命中后立即移除，后续请求不能同时取得
    同一份断点。容量不足时先淘汰最旧条目，仍不足则明确失败。
    """

    def __init__(
        self,
        max_items: int = 64,
        max_messages: int = 100_000,
        ttl: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_items <= 0 or max_messages <= 0 or ttl <= 0:
            raise ValueError("Checkpoint 容量与 TTL 必须为正数")
        self.max_items = max_items
        self.max_messages = max_messages
        self.ttl = ttl
        self.clock = clock
        self._items: OrderedDict[CheckpointKey, Checkpoint] = OrderedDict()
        self._held_messages = 0
        self.evicted = 0
        self.expired = 0

    @property
    def held_messages(self) -> int:
        """当前缓存占用的消息数量，供统一资源预算读取。"""

        return self._held_messages

    def put(self, checkpoint: Checkpoint) -> None:
        now = self.clock()
        self._drop_expired(now)
        if checkpoint.message_count > self.max_messages:
            raise CheckpointCapacityError("单个 Checkpoint 超过消息上限")
        existing = self._items.pop(checkpoint.key, None)
        if existing is not None:
            self._held_messages -= existing.message_count
        while self._items and (
            len(self._items) >= self.max_items
            or self._held_messages + checkpoint.message_count > self.max_messages
        ):
            _, removed = self._items.popitem(last=False)
            self._held_messages -= removed.message_count
            self.evicted += 1
        if len(self._items) >= self.max_items:
            raise CheckpointCapacityError("Checkpoint 条目已达上限")
        if self._held_messages + checkpoint.message_count > self.max_messages:
            raise CheckpointCapacityError("Checkpoint 消息总量已达上限")
        self._items[checkpoint.key] = checkpoint
        self._held_messages += checkpoint.message_count

    def take(self, key: CheckpointKey) -> Checkpoint | None:
        now = self.clock()
        checkpoint = self._items.get(key)
        if checkpoint is None:
            return None
        self._items.pop(key, None)
        self._held_messages -= checkpoint.message_count
        if checkpoint.is_expired(now):
            self.expired += 1
            return None
        return checkpoint

    def peek(self, key: CheckpointKey) -> Checkpoint | None:
        checkpoint = self._items.get(key)
        if checkpoint is None:
            return None
        if checkpoint.is_expired(self.clock()):
            return None
        return checkpoint

    def evict_until(self, target_messages: int) -> int:
        """按 LRU 淘汰缓存，直到持有消息数不超过目标值。

        统一预算不足时优先调用本方法保障活动任务。
        """

        target = max(0, target_messages)
        self._drop_expired(self.clock())
        removed = 0
        while self._items and self._held_messages > target:
            _, checkpoint = self._items.popitem(last=False)
            self._held_messages -= checkpoint.message_count
            self.evicted += 1
            removed += 1
        return removed

    def invalidate_channel(self, channel_id: int) -> int:
        removed: list[CheckpointKey] = []
        for key, checkpoint in self._items.items():
            if key.channel_id == channel_id:
                removed.append(key)
        for key in removed:
            checkpoint = self._items.pop(key, None)
            if checkpoint is not None:
                self._held_messages -= checkpoint.message_count
        return len(removed)

    def _drop_expired(self, now: float) -> None:
        expired_keys = [
            key for key, checkpoint in self._items.items() if checkpoint.is_expired(now)
        ]
        for key in expired_keys:
            checkpoint = self._items.pop(key, None)
            if checkpoint is not None:
                self._held_messages -= checkpoint.message_count
                self.expired += 1

    def snapshot(self) -> dict[str, int]:
        return {
            "items": len(self._items),
            "messages": self._held_messages,
            "max_items": self.max_items,
            "max_messages": self.max_messages,
            "evicted": self.evicted,
            "expired": self.expired,
        }
