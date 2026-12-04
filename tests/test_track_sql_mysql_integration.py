"""Track 订阅 UPSERT 的真实 MySQL 集成回归测试。

只有在显式提供 TRACK_MYSQL_TEST_* 环境变量时才会执行。测试使用会话级
临时表，因此不会写入任何持久表；同时要求数据库名称包含 test，避免误连
生产数据库。未提供连接信息时跳过，并明确说明本次运行没有验证真实 SQL。
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import aiomysql
import pytest

from src.track.track_ui import _TOGGLE_RELEASE_SQL, _TOGGLE_TEST_SQL

_PREFIX = "TRACK_MYSQL_TEST"
_MIN_VERSION = (8, 0, 19)

_USER_ID = 900000000000000001
_THREAD_ID = 900000000000000002
_GUILD_A = 900000000000000003
_GUILD_B = 900000000000000004

# 与 src/track/db.py 的 thread_subscriptions 保持同样列与唯一键；
# 临时表不支持外键，因此省略 FOREIGN KEY 定义。
_CREATE_TEMP_TABLE = """
CREATE TEMPORARY TABLE thread_subscriptions (
    subscription_id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id BIGINT UNSIGNED NOT NULL,
    thread_id BIGINT UNSIGNED NOT NULL,
    guild_id BIGINT UNSIGNED NOT NULL,
    subscribe_release BOOLEAN NOT NULL DEFAULT FALSE,
    subscribe_test BOOLEAN NOT NULL DEFAULT FALSE,
    has_new_update BOOLEAN NOT NULL DEFAULT FALSE,
    UNIQUE KEY unique_subscription (user_id, thread_id)
) ENGINE=InnoDB
"""


def _parse_version(raw: str) -> tuple[int, ...]:
    numbers: list[int] = []
    for piece in raw.split("-", 1)[0].split("."):
        digits = "".join(char for char in piece if char.isdigit())
        if not digits:
            break
        numbers.append(int(digits))
    return tuple(numbers)


def _settings() -> dict[str, Any]:
    keys = ("HOST", "USER", "DATABASE")
    values = {
        key: os.environ.get(f"{_PREFIX}_{key}", "").strip() for key in keys
    }
    missing = [
        f"{_PREFIX}_{key}" for key, value in values.items() if not value
    ]
    if missing:
        pytest.skip(
            "未设置 "
            + ", ".join(missing)
            + "；真实 MySQL 集成测试未执行，本次运行不代表 SQL 已在 MySQL 验证。"
        )

    database = values["DATABASE"]
    if "test" not in database.lower():
        pytest.fail(
            f"{_PREFIX}_DATABASE={database} 名称不包含 test，"
            "已拒绝连接，避免影响生产数据库。"
        )

    port_text = os.environ.get(f"{_PREFIX}_PORT", "3306").strip() or "3306"
    try:
        port = int(port_text)
    except ValueError:
        pytest.fail(f"{_PREFIX}_PORT 不是合法整数: {port_text}")

    return {
        "host": values["HOST"],
        "port": port,
        "user": values["USER"],
        "password": os.environ.get(f"{_PREFIX}_PASSWORD", ""),
        "db": database,
    }


@pytest.fixture
async def mysql_connection() -> AsyncIterator[Any]:
    settings = _settings()
    connection = await aiomysql.connect(
        charset="utf8mb4",
        autocommit=True,
        **settings,
    )
    try:
        async with connection.cursor() as cursor:
            await cursor.execute("SELECT VERSION()")
            row = await cursor.fetchone()
            version = str(row[0]) if row else "0"
            if _parse_version(version) < _MIN_VERSION:
                pytest.skip(
                    f"服务器版本 {version} 低于 8.0.19，"
                    "不支持 VALUES ... AS 行别名，集成测试未执行。"
                )
            await cursor.execute(_CREATE_TEMP_TABLE)
        yield connection
    finally:
        connection.close()


async def _run(connection: Any, sql: str, params: tuple[Any, ...]) -> None:
    async with connection.cursor() as cursor:
        await cursor.execute(sql, params)


async def _state(connection: Any) -> tuple[Any, ...]:
    async with connection.cursor() as cursor:
        await cursor.execute(
            "SELECT subscribe_release, subscribe_test, guild_id "
            "FROM thread_subscriptions WHERE user_id = %s AND thread_id = %s",
            (_USER_ID, _THREAD_ID),
        )
        row = await cursor.fetchone()
    assert row is not None, "订阅行应当存在"
    return tuple(row)


async def _row_count(connection: Any) -> int:
    async with connection.cursor() as cursor:
        await cursor.execute(
            "SELECT COUNT(*) FROM thread_subscriptions "
            "WHERE user_id = %s AND thread_id = %s",
            (_USER_ID, _THREAD_ID),
        )
        row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def test_release_subscription_toggles_four_times(mysql_connection: Any) -> None:
    """覆盖首次订阅、取消订阅、重新订阅、再次取消订阅。"""

    for round_index in range(1, 5):
        await _run(
            mysql_connection,
            _TOGGLE_RELEASE_SQL,
            (_USER_ID, _THREAD_ID, _GUILD_A),
        )
        assert await _state(mysql_connection) == (
            round_index % 2,
            0,
            _GUILD_A,
        )

    assert await _row_count(mysql_connection) == 1


async def test_test_subscription_first_insert(mysql_connection: Any) -> None:
    await _run(
        mysql_connection,
        _TOGGLE_TEST_SQL,
        (_USER_ID, _THREAD_ID, _GUILD_B),
    )

    assert await _state(mysql_connection) == (0, 1, _GUILD_B)


async def test_release_and_test_columns_are_independent(
    mysql_connection: Any,
) -> None:
    await _run(
        mysql_connection,
        _TOGGLE_RELEASE_SQL,
        (_USER_ID, _THREAD_ID, _GUILD_A),
    )
    assert await _state(mysql_connection) == (1, 0, _GUILD_A)

    await _run(
        mysql_connection,
        _TOGGLE_TEST_SQL,
        (_USER_ID, _THREAD_ID, _GUILD_A),
    )
    assert await _state(mysql_connection) == (1, 1, _GUILD_A)

    await _run(
        mysql_connection,
        _TOGGLE_RELEASE_SQL,
        (_USER_ID, _THREAD_ID, _GUILD_A),
    )
    assert await _state(mysql_connection) == (0, 1, _GUILD_A)

    await _run(
        mysql_connection,
        _TOGGLE_TEST_SQL,
        (_USER_ID, _THREAD_ID, _GUILD_A),
    )
    assert await _state(mysql_connection) == (0, 0, _GUILD_A)


async def test_conflict_updates_guild_id(mysql_connection: Any) -> None:
    await _run(
        mysql_connection,
        _TOGGLE_RELEASE_SQL,
        (_USER_ID, _THREAD_ID, _GUILD_A),
    )
    assert await _state(mysql_connection) == (1, 0, _GUILD_A)

    await _run(
        mysql_connection,
        _TOGGLE_RELEASE_SQL,
        (_USER_ID, _THREAD_ID, _GUILD_B),
    )
    assert await _state(mysql_connection) == (0, 0, _GUILD_B)

    await _run(
        mysql_connection,
        _TOGGLE_TEST_SQL,
        (_USER_ID, _THREAD_ID, _GUILD_A),
    )
    assert await _state(mysql_connection) == (0, 1, _GUILD_A)
