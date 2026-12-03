"""Track 持久化服务：统一事务边界并返回通知名单。

约束：
1. 事务内不执行任何 Discord 网络操作。
2. 权限校验与写入合并为条件更新。
3. 跨 Guild 查询使用真实 guild_id。
"""

from __future__ import annotations

import logging
from typing import Any

import aiomysql

from src.track.rules import (
    FeedCreation,
    TrackError,
    UpdateCommit,
    normalize_update_type,
)

log = logging.getLogger(__name__)

_INSERT_USER = (
    "INSERT INTO users (user_id) VALUES (%s) "
    "ON DUPLICATE KEY UPDATE user_id = user_id"
)

_CREATE_FEED = """
INSERT INTO managed_threads (thread_id, guild_id, author_id)
VALUES (%s, %s, %s) AS new_values
ON DUPLICATE KEY UPDATE
    guild_id = COALESCE(managed_threads.guild_id, new_values.guild_id)
"""

_INSERT_FOLLOWER_NOTIFICATIONS = """
INSERT IGNORE INTO follower_thread_notifications (follower_id, thread_id, guild_id)
SELECT follower_id, %s, %s FROM author_follows WHERE author_id = %s
"""

_UPDATE_COMMIT = """
UPDATE managed_threads
SET last_update_url = %s,
    last_update_message = %s,
    last_update_type = %s,
    last_update_at = CURRENT_TIMESTAMP
WHERE thread_id = %s AND guild_id = %s AND %s IN (
    author_id, thread_permission_group_1, thread_permission_group_2,
    thread_permission_group_3, thread_permission_group_4
)
"""

_MARK_RELEASE = """
UPDATE thread_subscriptions
SET has_new_update = TRUE
WHERE thread_id = %s AND subscribe_release = TRUE
"""

_MARK_TEST = """
UPDATE thread_subscriptions
SET has_new_update = TRUE
WHERE thread_id = %s AND subscribe_test = TRUE
"""

_SELECT_RELEASE = (
    "SELECT user_id FROM thread_subscriptions "
    "WHERE thread_id = %s AND subscribe_release = TRUE"
)

_SELECT_TEST = (
    "SELECT user_id FROM thread_subscriptions "
    "WHERE thread_id = %s AND subscribe_test = TRUE"
)

_MARK_SQL = {
    "release": _MARK_RELEASE,
    "test": _MARK_TEST,
}
_SELECT_SQL = {
    "release": _SELECT_RELEASE,
    "test": _SELECT_TEST,
}

_PERMISSION_CHECK = """
SELECT 1 FROM managed_threads
WHERE thread_id = %s AND guild_id = %s AND %s IN (
    author_id, thread_permission_group_1, thread_permission_group_2,
    thread_permission_group_3, thread_permission_group_4
)
"""

_SELECT_FEED_STATE = """
SELECT guild_id, author_id, last_update_url, last_update_message,
       last_update_at, last_update_type,
       thread_permission_group_1, thread_permission_group_2,
       thread_permission_group_3, thread_permission_group_4
FROM managed_threads
WHERE thread_id = %s
"""

_COUNT_SUBSCRIPTIONS = """
SELECT COUNT(subscription_id) FROM thread_subscriptions
WHERE user_id = %s AND (subscribe_release = TRUE OR subscribe_test = TRUE)
"""

_COUNT_FOLLOWS = "SELECT COUNT(follow_id) FROM author_follows WHERE follower_id = %s"

_COUNT_THREAD_UPDATES = """
SELECT COUNT(DISTINCT t.thread_id)
FROM thread_subscriptions ts JOIN managed_threads t ON ts.thread_id = t.thread_id
WHERE ts.user_id = %s AND ts.has_new_update = TRUE AND (
    (ts.subscribe_release = TRUE AND t.last_update_type = 'release') OR
    (ts.subscribe_test = TRUE AND t.last_update_type = 'test')
)
"""

_COUNT_AUTHOR_UPDATES = """
SELECT COUNT(*) FROM follower_thread_notifications
WHERE follower_id = %s AND thread_id NOT IN (
    SELECT ts.thread_id FROM thread_subscriptions ts
    JOIN managed_threads t ON ts.thread_id = t.thread_id
    WHERE ts.user_id = %s AND ts.has_new_update = TRUE AND (
        (ts.subscribe_release = TRUE AND t.last_update_type = 'release') OR
        (ts.subscribe_test = TRUE AND t.last_update_type = 'test')
    )
)
"""


async def _insert_user(cursor: Any, user_id: int) -> None:
    if not user_id:
        raise TrackError("invalid_user_id")
    await cursor.execute(_INSERT_USER, (user_id,))


async def ensure_feed(
    pool: aiomysql.pool.Pool,
    thread_id: int,
    guild_id: int,
    author_id: int,
) -> FeedCreation:
    """统一创建更新推流。重复调用不会覆盖已有作者与权限组。"""

    if not thread_id or not guild_id or not author_id:
        raise TrackError("invalid_feed_target")
    async with pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await _insert_user(cursor, author_id)
            await cursor.execute(_CREATE_FEED, (thread_id, guild_id, author_id))
            created = cursor.rowcount == 1
            follower_count = 0
            if created:
                await cursor.execute(
                    _INSERT_FOLLOWER_NOTIFICATIONS,
                    (thread_id, guild_id, author_id),
                )
                follower_count = max(cursor.rowcount, 0)
        await conn.commit()
    return FeedCreation(
        created=created,
        follower_count=follower_count,
        guild_id=guild_id,
        author_id=author_id,
    )


async def grant_update(
    pool: aiomysql.pool.Pool,
    thread_id: int,
    guild_id: int,
    user_id: int,
    update_type: str,
    url: str,
    message: str,
) -> UpdateCommit:
    """条件写入一次更新，并在同一事务内提交未读通知。

    权限校验与写入合并为一条 UPDATE。受影响行数为 0 时用同一权限条件
    复查：命中表示内容没有变化，按成功处理；未命中再区分“帖子未开启”
    与“无权限”，两种情况都不写入任何数据。
    """

    kind = normalize_update_type(update_type)
    async with pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                _UPDATE_COMMIT,
                (url, message, kind, thread_id, guild_id, user_id),
            )
            if cursor.rowcount == 0:
                # 相同内容重复发布时 MySQL 可能返回 0 个变更行，
                # 因此用同一条件的权限查询区分“无变更”与真正的拒绝。
                await cursor.execute(
                    _PERMISSION_CHECK, (thread_id, guild_id, user_id)
                )
                allowed = await cursor.fetchone()
                if not allowed:
                    await cursor.execute(
                        "SELECT 1 FROM managed_threads "
                        "WHERE thread_id = %s AND guild_id = %s",
                        (thread_id, guild_id),
                    )
                    exists = await cursor.fetchone()
                    raise TrackError("no_permission" if exists else "feed_missing")

            await cursor.execute(_MARK_SQL[kind], (thread_id,))
            await cursor.execute(_SELECT_SQL[kind], (thread_id,))
            subscribers = tuple(row[0] for row in await cursor.fetchall())

            await cursor.execute(
                "SELECT author_id FROM managed_threads "
                "WHERE thread_id = %s AND guild_id = %s",
                (thread_id, guild_id),
            )
            row = await cursor.fetchone()
            author_id = int(row[0]) if row and row[0] else 0

            if author_id:
                await cursor.execute(
                    _INSERT_FOLLOWER_NOTIFICATIONS,
                    (thread_id, guild_id, author_id),
                )
                await cursor.execute(
                    "SELECT follower_id FROM author_follows WHERE author_id = %s",
                    (author_id,),
                )
                followers = tuple(item[0] for item in await cursor.fetchall())
            else:
                followers = ()
        await conn.commit()
    return UpdateCommit(
        thread_id=thread_id,
        guild_id=guild_id,
        author_id=author_id,
        update_type=kind,
        subscribers=subscribers,
        followers=followers,
    )


async def set_track_new_thread(
    pool: aiomysql.pool.Pool, user_id: int, enabled: bool
) -> None:
    """设置新帖自动提醒开关。"""

    async with pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await _insert_user(cursor, user_id)
            await cursor.execute(
                "UPDATE users SET track_new_thread = %s WHERE user_id = %s",
                (bool(enabled), user_id),
            )
        await conn.commit()


async def count_managed_items(
    pool: aiomysql.pool.Pool, user_id: int, item_type: str
) -> int:
    sql = _COUNT_SUBSCRIPTIONS if item_type == "thread" else _COUNT_FOLLOWS
    async with pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(sql, (user_id,))
            row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def count_update_notifications(
    pool: aiomysql.pool.Pool, user_id: int
) -> tuple[int, int]:
    """返回未读的帖子更新数与作者动态数，排除重复展示。"""

    async with pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(_COUNT_THREAD_UPDATES, (user_id,))
            thread_row = await cursor.fetchone()
            await cursor.execute(_COUNT_AUTHOR_UPDATES, (user_id, user_id))
            author_row = await cursor.fetchone()
    thread_count = int(thread_row[0]) if thread_row else 0
    author_count = int(author_row[0]) if author_row else 0
    return thread_count, author_count


async def fetch_feed_state(
    pool: aiomysql.pool.Pool, thread_id: int
) -> dict[str, Any] | None:
    """读取推流状态，用于查询展示与权限组管理。"""

    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(_SELECT_FEED_STATE, (thread_id,))
            row = await cursor.fetchone()
    return dict(row) if row else None
