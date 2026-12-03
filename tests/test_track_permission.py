"""权限组短事务的 Mock 回归测试。

覆盖旧界面快照、并发添加与删除、帖主与服务器归属复核。
"""

from __future__ import annotations

import re
from typing import Any, cast

import pytest

from src.track.rules import TrackError
from src.track.service import add_thread_permission, remove_thread_permission
from src.track.track_ui import PermissionManageView

_PERMISSION_COLUMN = re.compile(
    r"UPDATE managed_threads SET thread_permission_group_(\d) = %s"
)


class _Store:
    """共享的权限组状态，用于模拟多个界面操作同一帖子。"""

    def __init__(self, guild_id: int, author_id: int) -> None:
        self.guild_id = guild_id
        self.author_id = author_id
        self.permissions: list[int | None] = [None, None, None, None]
        self.commits = 0
        self.rollbacks = 0


class _Cursor:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.rowcount = 0
        self.rows: list[Any] = []
        self.executed: list[tuple[str, Any]] = []

    async def __aenter__(self) -> "_Cursor":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        normalized = " ".join(sql.split())
        self.executed.append((normalized, params))
        if normalized.startswith("SELECT guild_id, author_id"):
            self.rows = [
                (
                    self.store.guild_id,
                    self.store.author_id,
                    *self.store.permissions,
                )
            ]
            self.rowcount = 1
            return
        if normalized.startswith("UPDATE managed_threads SET thread_permission_group_"):
            if len(params) == 2:
                match = _PERMISSION_COLUMN.search(normalized)
                assert match is not None
                index = int(match.group(1)) - 1
                self.store.permissions[index] = params[0]
            else:
                self.store.permissions = list(params[:4])
            self.rowcount = 1
            return
        raise AssertionError(f"unexpected SQL: {normalized}")

    async def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None


class _Connection:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.committed = False
        self.rolled_back = False
        self.cursors: list[_Cursor] = []

    async def __aenter__(self) -> "_Connection":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def cursor(self, *args: Any, **kwargs: Any) -> _Cursor:
        cursor = _Cursor(self.store)
        self.cursors.append(cursor)
        return cursor

    async def begin(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True
        self.store.commits += 1

    async def rollback(self) -> None:
        self.rolled_back = True
        self.store.rollbacks += 1


class _Pool:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.connection = _Connection(store)

    def acquire(self) -> _Connection:
        return self.connection


@pytest.mark.asyncio
async def test_add_uses_latest_state_instead_of_stale_view() -> None:
    store = _Store(guild_id=1, author_id=99)
    # 另一个界面已经写入了 7，本界面仍持有 (5, None, None, None) 的旧快照。
    store.permissions = [5, 7, None, None]
    pool = _Pool(store)

    slot = await add_thread_permission(
        cast(Any, pool), 100, 1, 99, 8
    )

    assert slot == 3
    assert store.permissions == [5, 7, 8, None]
    assert pool.connection.committed is True
    executed = pool.connection.cursors[0].executed
    assert "FOR UPDATE" in executed[0][0]


@pytest.mark.asyncio
async def test_add_rejects_duplicate_after_concurrent_insert() -> None:
    store = _Store(guild_id=1, author_id=99)
    store.permissions = [5, 7, None, None]
    pool = _Pool(store)

    with pytest.raises(TrackError) as error:
        await add_thread_permission(cast(Any, pool), 100, 1, 99, 7)

    assert error.value.code == "permission_duplicate"
    assert store.permissions == [5, 7, None, None]
    assert pool.connection.committed is False
    assert pool.connection.rolled_back is True


@pytest.mark.asyncio
async def test_add_rejects_full_group_and_author() -> None:
    store = _Store(guild_id=1, author_id=99)
    store.permissions = [5, 6, 7, 8]
    pool = _Pool(store)

    with pytest.raises(TrackError) as full:
        await add_thread_permission(cast(Any, pool), 100, 1, 99, 9)
    assert full.value.code == "permission_full"

    with pytest.raises(TrackError) as author:
        await add_thread_permission(cast(Any, pool), 100, 1, 99, 99)
    assert author.value.code == "permission_duplicate"
    assert store.permissions == [5, 6, 7, 8]


@pytest.mark.asyncio
async def test_add_rejects_operator_and_guild_mismatch() -> None:
    store = _Store(guild_id=1, author_id=99)
    pool = _Pool(store)

    with pytest.raises(TrackError) as operator:
        await add_thread_permission(cast(Any, pool), 100, 1, 1, 8)
    assert operator.value.code == "no_permission"

    with pytest.raises(TrackError) as guild:
        await add_thread_permission(cast(Any, pool), 100, 2, 99, 8)
    assert guild.value.code == "feed_missing"
    assert store.permissions == [None, None, None, None]
    assert pool.connection.rolled_back is True


@pytest.mark.asyncio
async def test_remove_uses_latest_state_and_compacts_slots() -> None:
    store = _Store(guild_id=1, author_id=99)
    # 旧界面认为权限组是 (5, 7, 8, 9)，另一个界面已经移除了 9。
    store.permissions = [5, 7, 8, None]
    pool = _Pool(store)

    await remove_thread_permission(cast(Any, pool), 100, 1, 99, 7)

    assert store.permissions == [5, 8, None, None]
    assert pool.connection.committed is True


@pytest.mark.asyncio
async def test_remove_rejects_stale_target() -> None:
    store = _Store(guild_id=1, author_id=99)
    store.permissions = [5, None, None, None]
    pool = _Pool(store)

    with pytest.raises(TrackError) as error:
        await remove_thread_permission(cast(Any, pool), 100, 1, 99, 9)

    assert error.value.code == "permission_missing"
    assert store.permissions == [5, None, None, None]
    assert pool.connection.committed is False
    assert pool.connection.rolled_back is True


@pytest.mark.asyncio
async def test_concurrent_removals_keep_both_results() -> None:
    store = _Store(guild_id=1, author_id=99)
    store.permissions = [5, 7, 8, None]
    first_pool = _Pool(store)
    second_pool = _Pool(store)

    await remove_thread_permission(cast(Any, first_pool), 100, 1, 99, 7)
    await remove_thread_permission(cast(Any, second_pool), 100, 1, 99, 5)

    assert store.permissions == [8, None, None, None]
    assert store.commits == 2


@pytest.mark.asyncio
async def test_permission_view_selects_target_by_user_id() -> None:
    view = PermissionManageView(
        bot=None,
        thread_id=100,
        guild_id=1,
        author_id=99,
        initial_permissions=[5, 7, None, None],
    )

    values = [option.value for option in view._create_select_options()]

    assert values == ["5", "7"]
