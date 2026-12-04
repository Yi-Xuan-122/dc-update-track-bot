"""Track「全部标记已读」的业务成功与展示失败隔离测试。"""

from __future__ import annotations

from typing import Any

import pytest

from src.track.track_ui import UpdatesPaginatorView


class FakeCursor:
    def __init__(self, owner: "FakePool") -> None:
        self.owner = owner

    async def execute(self, sql: str, params: Any = None) -> None:
        self.owner.executed.append((sql, params))
        if self.owner.fail_execute:
            raise RuntimeError("execute failed")

    async def __aenter__(self) -> "FakeCursor":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class FakeConnection:
    def __init__(self, owner: "FakePool") -> None:
        self.owner = owner

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.owner)

    async def commit(self) -> None:
        self.owner.commits += 1
        if self.owner.fail_commit:
            raise RuntimeError("commit failed")

    async def __aenter__(self) -> "FakeConnection":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class FakePool:
    def __init__(
        self, *, fail_execute: bool = False, fail_commit: bool = False
    ) -> None:
        self.fail_execute = fail_execute
        self.fail_commit = fail_commit
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0

    def acquire(self) -> FakeConnection:
        return FakeConnection(self)


class FakeResponse:
    def __init__(self) -> None:
        self.deferred = False

    async def defer(self) -> None:
        self.deferred = True


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append(kwargs)


class FakeInteraction:
    def __init__(self, *, edit_error: Exception | None = None) -> None:
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.edit_error = edit_error
        self.edits: list[dict[str, Any]] = []

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)
        if self.edit_error is not None:
            raise self.edit_error


class FakeBot:
    UPDATES_PER_PAGE = 5
    VIEW_UPDATES_TITLE = "查看更新"
    VIEW_UPDATES_TEXT = ""


def make_view(pool: FakePool) -> UpdatesPaginatorView:
    bot = FakeBot()
    bot.db_pool = pool  # type: ignore[attr-defined]
    view = UpdatesPaginatorView(bot, 7, 3, 2)
    view.current_view_state = "threads"
    return view


@pytest.mark.asyncio
async def test_mark_all_database_failure_keeps_counts_and_reports_error() -> None:
    pool = FakePool(fail_commit=True)
    view = make_view(pool)
    interaction = FakeInteraction()

    await view.mark_all_as_read_callback(interaction)  # type: ignore[arg-type]

    assert view.thread_updates_count == 3
    assert view.current_view_state == "threads"
    assert interaction.edits
    assert "❌" in interaction.edits[0]["content"]
    assert interaction.followup.sent == []


@pytest.mark.asyncio
async def test_mark_all_embed_failure_reports_success_without_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = FakePool()
    view = make_view(pool)
    interaction = FakeInteraction()

    async def fail_embed() -> Any:
        raise RuntimeError("embed failed")

    monkeypatch.setattr(view, "create_embed", fail_embed)

    await view.mark_all_as_read_callback(interaction)  # type: ignore[arg-type]

    assert len(pool.executed) == 1
    assert pool.commits == 1
    assert view.thread_updates_count == 0
    assert interaction.edits == []
    assert interaction.followup.sent
    assert interaction.followup.sent[0]["ephemeral"] is True
    assert "已全部标记为已读" in interaction.followup.sent[0]["content"]
    assert "界面刷新失败" in interaction.followup.sent[0]["content"]


@pytest.mark.asyncio
async def test_mark_all_view_build_failure_keeps_business_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = FakePool()
    view = make_view(pool)
    interaction = FakeInteraction()

    def fail_view() -> None:
        raise RuntimeError("view failed")

    monkeypatch.setattr(view, "update_view", fail_view)

    await view.mark_all_as_read_callback(interaction)  # type: ignore[arg-type]

    assert len(pool.executed) == 1
    assert view.thread_updates_count == 0
    assert interaction.followup.sent
    assert "界面刷新失败" in interaction.followup.sent[0]["content"]


@pytest.mark.asyncio
async def test_mark_all_response_failure_does_not_raise() -> None:
    pool = FakePool()
    view = make_view(pool)
    interaction = FakeInteraction(edit_error=RuntimeError("discord down"))

    await view.mark_all_as_read_callback(interaction)  # type: ignore[arg-type]

    assert len(pool.executed) == 1
    assert view.thread_updates_count == 0
    assert interaction.edits


@pytest.mark.asyncio
async def test_mark_all_success_updates_panel() -> None:
    pool = FakePool()
    view = make_view(pool)
    interaction = FakeInteraction()

    await view.mark_all_as_read_callback(interaction)  # type: ignore[arg-type]

    assert pool.commits == 1
    assert view.thread_updates_count == 0
    assert view.current_view_state == "initial"
    assert view.current_page == 0
    assert interaction.edits
    assert "embed" in interaction.edits[0]


@pytest.mark.asyncio
async def test_mark_all_author_view_resets_author_count() -> None:
    pool = FakePool()
    view = make_view(pool)
    view.current_view_state = "authors"
    interaction = FakeInteraction()

    await view.mark_all_as_read_callback(interaction)  # type: ignore[arg-type]

    assert view.author_updates_count == 0
    assert view.thread_updates_count == 3
    assert "DELETE FROM follower_thread_notifications" in pool.executed[0][0]
