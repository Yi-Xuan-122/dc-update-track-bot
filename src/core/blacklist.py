"""Bot 全局静默黑名单（进程 RAM 状态）。

行为约束：
1. 按 user_id 全局生效，不区分 Guild 与频道。
2. 单次最长 1440 分钟；管理员的用户 ID 受保护。
3. 过期条目在写入前统一清理；容量满时拒绝新条目，不驱逐仍有效的条目。
4. 本对象不持久化：热更新保留，进程重启清空。
5. 审计只记录用户 ID 与时长，不记录对话内容。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

MAX_BLOCK_MINUTES = 1440
DEFAULT_CAPACITY = 10_000

REASON_OK = "ok"
REASON_INVALID_DURATION = "invalid_duration"
REASON_PROTECTED = "protected"
REASON_FULL = "full"


@dataclass(frozen=True)
class BlockResult:
    accepted: bool
    reason: str
    minutes: int
    size: int


class SilentBlacklist:
    """容量有界、按到期时间清理的静默黑名单。"""

    def __init__(
        self,
        capacity: int = DEFAULT_CAPACITY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._capacity = max(1, int(capacity))
        self._clock = clock
        self._entries: dict[int, float] = {}
        self._lock = threading.Lock()

    @property
    def capacity(self) -> int:
        return self._capacity

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def block(
        self,
        user_id: int,
        duration_minutes: int,
        is_protected: bool = False,
    ) -> BlockResult:
        """写入或刷新一条静默记录。

        返回稳定原因码，调用方据此生成用户可见文本。
        """

        now = self._clock()
        if not user_id:
            return BlockResult(False, REASON_INVALID_DURATION, 0, len(self))
        if duration_minutes <= 0:
            return BlockResult(False, REASON_INVALID_DURATION, 0, len(self))
        if is_protected:
            return BlockResult(False, REASON_PROTECTED, 0, len(self))

        minutes = min(int(duration_minutes), MAX_BLOCK_MINUTES)
        with self._lock:
            self._purge_locked(now)
            if user_id not in self._entries and len(self._entries) >= self._capacity:
                return BlockResult(False, REASON_FULL, minutes, len(self._entries))
            self._entries[user_id] = now + minutes * 60
            size = len(self._entries)
        return BlockResult(True, REASON_OK, minutes, size)

    def is_blocked(self, user_id: int) -> bool:
        now = self._clock()
        with self._lock:
            expires_at = self._entries.get(user_id)
            if expires_at is None:
                return False
            if expires_at <= now:
                self._entries.pop(user_id, None)
                return False
            return True

    def purge_expired(self) -> int:
        now = self._clock()
        with self._lock:
            return self._purge_locked(now)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def _purge_locked(self, now: float) -> int:
        expired = [uid for uid, expires_at in self._entries.items() if expires_at <= now]
        for uid in expired:
            self._entries.pop(uid, None)
        return len(expired)


_DEFAULT_BLACKLIST = SilentBlacklist()


def get_silent_blacklist() -> SilentBlacklist:
    """返回进程级单例，保证热更新不会清空已有记录。"""

    return _DEFAULT_BLACKLIST
