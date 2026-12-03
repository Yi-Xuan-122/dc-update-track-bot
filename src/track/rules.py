"""Track 纯规则：配置归一、通知分批、错误文本与结果模型。

本模块不导入 Discord，也不访问数据库，便于单元测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

UPDATE_TYPE_RELEASE = "release"
UPDATE_TYPE_TEST = "test"
UPDATE_TYPES = (UPDATE_TYPE_RELEASE, UPDATE_TYPE_TEST)

DEFAULT_MENTION_BATCH = 50
MAX_MENTION_BATCH = 500
MAX_MENTION_DELAY_MS = 60_000

_ERROR_TEXTS = {
    "invalid_feed_target": "无法获取帖子、服务器或作者信息。",
    "invalid_update_type": "更新类型无效，只支持发行版与测试版。",
    "feed_missing": "这个帖子没有开启更新推流功能，请先使用 /创建更新推流 指令。",
    "no_permission": "你不是帖子作者，也不在权限组内，无法发送更新推流。",
    "invalid_user_id": "无法获取用户信息。",
    "permission_duplicate": "该用户已经是帖主或已在权限组中。",
    "permission_full": "权限组已满（4/4），无法添加新成员。",
    "permission_missing": "该用户已不在权限组中，请刷新后重试。",
    "database": "数据库操作失败，请稍后再试。",
}


class TrackError(Exception):
    """业务错误。code 为稳定标识，用户可见文本由 error_text 提供。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class FeedCreation:
    created: bool
    follower_count: int
    guild_id: int
    author_id: int


@dataclass(frozen=True)
class UpdateCommit:
    thread_id: int
    guild_id: int
    author_id: int
    update_type: str
    subscribers: tuple[int, ...]
    followers: tuple[int, ...]

    @property
    def recipients(self) -> tuple[int, ...]:
        merged = {uid for uid in (*self.subscribers, *self.followers) if uid}
        return tuple(sorted(merged))


def error_text(code: str) -> str:
    """把稳定错误码转换为用户可见文本。"""

    return _ERROR_TEXTS.get(code, "操作失败，请联系开发者。")


def normalize_update_type(value: str) -> str:
    if value not in UPDATE_TYPES:
        raise TrackError("invalid_update_type")
    return value


def normalize_mention_batch(value: int) -> int:
    """提及分批大小。非法值回退默认值，过大值截断到上限。"""

    if value <= 0:
        return DEFAULT_MENTION_BATCH
    return min(value, MAX_MENTION_BATCH)


def normalize_mention_delay_seconds(value: int) -> float:
    """把毫秒配置转换为秒，并限制在合理区间。"""

    if value <= 0:
        return 0.0
    return min(value, MAX_MENTION_DELAY_MS) / 1000.0


def chunk_recipients(
    user_ids: Iterable[int], batch_size: int
) -> tuple[tuple[int, ...], ...]:
    """按用户 ID 去重排序后分批。空集合返回空元组。"""

    unique = sorted({int(uid) for uid in user_ids if uid})
    size = normalize_mention_batch(batch_size)
    return tuple(
        tuple(unique[index : index + size])
        for index in range(0, len(unique), size)
    )


def safe_sql_error(exc: BaseException) -> str:
    """生成安全的数据库错误摘要。

    只保留异常类别名与 MySQL 错误号，不包含 SQL 文本、表名或参数值。
    """

    name = type(exc).__name__
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int) and 1000 <= args[0] < 3000:
        return f"{name} (MySQL {args[0]})"
    return name
