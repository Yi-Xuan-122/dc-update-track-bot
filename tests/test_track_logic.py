from __future__ import annotations

from typing import Any, cast

import pytest

from src.track.rules import (
    TrackError,
    chunk_recipients,
    error_text,
    normalize_mention_batch,
    normalize_mention_delay_seconds,
    normalize_update_type,
    safe_sql_error,
)
from src.track.service import count_update_notifications, ensure_feed, grant_update


class _Response:
    def __init__(self, rowcount: int = 0, rows: tuple[Any, ...] = ()) -> None:
        self.rowcount = rowcount
        self.rows = list(rows)


class _Cursor:
    def __init__(self, responses: list[_Response]) -> None:
        self.responses = list(responses)
        self.rowcount = 0
        self.rows: list[Any] = []
        self.executed: list[tuple[str, Any]] = []

    async def __aenter__(self) -> "_Cursor":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((" ".join(sql.split()), params))
        response = self.responses.pop(0)
        self.rowcount = response.rowcount
        self.rows = list(response.rows)

    async def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None

    async def fetchall(self) -> list[Any]:
        return list(self.rows)


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor
        self.committed = False

    async def __aenter__(self) -> "_Connection":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def cursor(self, *args: Any, **kwargs: Any) -> _Cursor:
        return self._cursor

    async def commit(self) -> None:
        self.committed = True


class _Pool:
    def __init__(self, cursor: _Cursor) -> None:
        self.connection = _Connection(cursor)

    def acquire(self) -> _Connection:
        return self.connection


def test_chunk_recipients_deduplicates_and_orders() -> None:
    batches = chunk_recipients([3, 1, 3, 2, 0, 5], 2)
    assert batches == ((1, 2), (3, 5))


def test_chunk_recipients_uses_default_batch_for_invalid_size() -> None:
    assert normalize_mention_batch(0) == 50
    assert len(chunk_recipients(range(60), 0)) == 2


def test_mention_settings_are_bounded() -> None:
    assert normalize_mention_batch(1000) == 500
    assert normalize_mention_delay_seconds(-1) == 0.0
    assert normalize_mention_delay_seconds(120000) == 60.0


def test_update_type_is_validated() -> None:
    assert normalize_update_type("release") == "release"
    with pytest.raises(TrackError):
        normalize_update_type("beta")


def test_safe_sql_error_does_not_leak_statement() -> None:
    error = Exception("SELECT secret FROM managed_threads")
    assert safe_sql_error(error) == "Exception"
    assert "secret" not in safe_sql_error(error)

    class FakeMySQLError(Exception):
        pass

    mysql_error = FakeMySQLError(1062, "duplicate entry detail")
    assert safe_sql_error(mysql_error) == "FakeMySQLError (MySQL 1062)"


def test_error_text_falls_back_for_unknown_code() -> None:
    assert "更新推流" in error_text("feed_missing")
    assert error_text("not-a-code") == "操作失败，请联系开发者。"


@pytest.mark.asyncio
async def test_ensure_feed_creates_once_and_notifies_followers() -> None:
    cursor = _Cursor(
        [
            _Response(1),
            _Response(1),
            _Response(3, ((7,), (8,), (9,))),
        ]
    )
    pool = _Pool(cursor)

    feed = await ensure_feed(cast(Any, pool), 100, 1, 42)

    assert feed.created is True
    assert feed.follower_count == 3
    assert pool.connection.committed is True
    assert len(cursor.executed) == 3


@pytest.mark.asyncio
async def test_ensure_feed_keeps_existing_author_and_permissions() -> None:
    cursor = _Cursor([_Response(1), _Response(0)])
    pool = _Pool(cursor)

    feed = await ensure_feed(cast(Any, pool), 100, 1, 42)

    assert feed.created is False
    assert feed.follower_count == 0
    assert len(cursor.executed) == 2


@pytest.mark.asyncio
async def test_ensure_feed_rejects_missing_target() -> None:
    cursor = _Cursor([])
    with pytest.raises(TrackError):
        await ensure_feed(cast(Any, _Pool(cursor)), 0, 1, 42)


@pytest.mark.asyncio
async def test_grant_update_commits_facts_and_returns_recipients() -> None:
    cursor = _Cursor(
        [
            _Response(1),
            _Response(5),
            _Response(0, ((11,), (12,))),
            _Response(0, ((99,),)),
            _Response(2),
            _Response(0, ((12,), (13,))),
        ]
    )
    pool = _Pool(cursor)

    commit = await grant_update(
        cast(Any, pool), 100, 1, 99, "release", "url", "text"
    )

    assert commit.recipients == (11, 12, 13)
    assert commit.author_id == 99
    assert pool.connection.committed is True


@pytest.mark.asyncio
async def test_grant_update_distinguishes_missing_feed_and_permission() -> None:
    missing = _Pool(_Cursor([_Response(0), _Response(0), _Response(0)]))
    with pytest.raises(TrackError) as missing_error:
        await grant_update(cast(Any, missing), 100, 1, 5, "test", "url", "text")
    assert missing_error.value.code == "feed_missing"
    assert missing.connection.committed is False

    denied = _Pool(_Cursor([_Response(0), _Response(0), _Response(0, ((1,),))]))
    with pytest.raises(TrackError) as denied_error:
        await grant_update(cast(Any, denied), 100, 1, 5, "test", "url", "text")
    assert denied_error.value.code == "no_permission"
    assert denied.connection.committed is False


@pytest.mark.asyncio
async def test_grant_update_treats_no_change_as_success_when_permitted() -> None:
    cursor = _Cursor(
        [
            _Response(0),
            _Response(0, ((1,),)),
            _Response(5),
            _Response(0, ((11,),)),
            _Response(0, ((99,),)),
            _Response(2),
            _Response(0, ()),
        ]
    )

    commit = await grant_update(
        cast(Any, _Pool(cursor)), 100, 1, 99, "release", "url", "text"
    )

    assert commit.recipients == (11,)
    assert commit.author_id == 99


@pytest.mark.asyncio
async def test_count_update_notifications_returns_both_dimensions() -> None:
    cursor = _Cursor([_Response(0, ((4,),)), _Response(0, ((6,),))])
    thread_count, author_count = await count_update_notifications(
        cast(Any, _Pool(cursor)), 5
    )
    assert (thread_count, author_count) == (4, 6)
