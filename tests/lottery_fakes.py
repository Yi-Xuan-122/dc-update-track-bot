"""Lottery Repository 测试用的最小游标与事务替身。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Mapping, Sequence


class ScriptedCursor:
    """按调用顺序返回预设结果，并强制区分 tuple 与 dict 游标契约。"""

    def __init__(
        self,
        dict_mode: bool,
        *,
        one_results: Sequence[Any] = (),
        all_results: Sequence[Any] = (),
        write_rowcount: int | None = None,
        insert_rowcount: int | None = None,
    ) -> None:
        self.dict_mode = dict_mode
        self._one_results = list(one_results)
        self._all_results = list(all_results)
        self._write_rowcount = write_rowcount
        self._insert_rowcount = insert_rowcount
        self.rowcount = 0
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, params: Sequence[Any] | None = None) -> None:
        normalized = " ".join(str(sql).split())
        self.executed.append((normalized, tuple(params or ())))
        keyword = normalized.lstrip().upper()
        if keyword.startswith(("UPDATE", "INSERT", "DELETE", "REPLACE")):
            if keyword.startswith("INSERT") and self._insert_rowcount is not None:
                self.rowcount = self._insert_rowcount
            else:
                self.rowcount = (
                    1 if self._write_rowcount is None else self._write_rowcount
                )
        else:
            self.rowcount = 0

    async def fetchone(self) -> Any:
        if not self._one_results:
            raise AssertionError("测试未提供额外 fetchone 结果")
        value = self._one_results.pop(0)
        if value is None:
            return None
        if self.dict_mode:
            if not isinstance(value, Mapping):
                raise AssertionError("DictCursor 必须返回 Mapping")
            return dict(value)
        if isinstance(value, Mapping):
            raise AssertionError("普通 Cursor 不能返回 Mapping")
        return tuple(value)

    async def fetchall(self) -> list[Any]:
        if not self._all_results:
            raise AssertionError("测试未提供额外 fetchall 结果")
        value = self._all_results.pop(0)
        rows = list(value)
        if self.dict_mode:
            if any(not isinstance(row, Mapping) for row in rows):
                raise AssertionError("DictCursor 必须返回 Mapping 列表")
            return [dict(row) for row in rows]
        if any(isinstance(row, Mapping) for row in rows):
            raise AssertionError("普通 Cursor 不能返回 Mapping 列表")
        return [tuple(row) for row in rows]


class FakeDatabase:
    def __init__(
        self,
        cursor: ScriptedCursor,
        *,
        transaction_failure: BaseException | None = None,
    ) -> None:
        self.cursor = cursor
        self.transaction_failure = transaction_failure
        self.dict_modes: list[bool] = []
        self.events: list[str] = []
        self.commits = 0
        self.rollbacks = 0

    @asynccontextmanager
    async def transaction(
        self, dict_cursor: bool = False
    ) -> AsyncIterator[ScriptedCursor]:
        self.dict_modes.append(dict_cursor)
        self.events.append("begin")
        try:
            yield self.cursor
        except BaseException:
            self.rollbacks += 1
            self.events.append("rollback")
            raise
        else:
            if self.transaction_failure is not None:
                self.rollbacks += 1
                self.events.append("rollback")
                raise self.transaction_failure
            self.commits += 1
            self.events.append("commit")

    def statement_index(self, needle: str) -> int:
        normalized_needle = " ".join(needle.split())
        for index, (sql, _params) in enumerate(self.cursor.executed):
            if normalized_needle in sql:
                return index
        raise AssertionError(f"未找到 SQL 片段: {needle}")


def make_event_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "lottery_id": 1,
        "guild_id": 10,
        "channel_id": 20,
        "creator_id": 30,
        "title": "测试抽奖",
        "status": "preview",
        "participation_mode": "open",
        "required_role_ids": "[]",
        "min_join_days": 0,
        "winners_count": 1,
        "allow_repeat": False,
        "random_mode": "pseudo",
        "prize_hosting_enabled": False,
        "draw_type": "fixed",
        "draw_duration_minutes": None,
        "draw_time": None,
        "preview_expires_at": None,
        "question_payload": None,
        "draw_outcome": "pending",
        "delivery_status": "not_applicable",
        "actual_random_mode": None,
        "state_version": 1,
        "config_version": 1,
        "retry_count": 0,
        "next_retry_at": None,
        "error_code": None,
        "error_stage": None,
        "error_message": None,
        "published_at": None,
        "draw_started_at": None,
        "draw_committed_at": None,
        "finished_at": None,
        "claim_token": None,
        "claim_version": 0,
        "data_origin": "native",
    }
    row.update(overrides)
    return row
