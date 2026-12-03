"""更新推流辅助进度展示的 Mock 回归测试。

进度 Embed 编辑失败不得中断剩余通知批次，也不得改变已提交的更新事实。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from src.track import track_command
from src.track.rules import UpdateCommit


class _GhostMessage:
    def __init__(self, deleted: list[str]) -> None:
        self.deleted = deleted

    async def delete(self) -> None:
        self.deleted.append("deleted")


class _Thread:
    def __init__(self, fail_at: int | None = None) -> None:
        self.parent_id = 10
        self.guild = SimpleNamespace(id=1)
        self.id = 100
        self.fail_at = fail_at
        self.sent: list[str] = []
        self.deleted: list[str] = []

    async def send(self, content: str) -> _GhostMessage:
        self.sent.append(content)
        if self.fail_at is not None and len(self.sent) == self.fail_at:
            raise RuntimeError("send failed")
        return _GhostMessage(self.deleted)


class _StatusMessage:
    def __init__(self, fail_at: set[int] | None = None) -> None:
        self.fail_at = fail_at or set()
        self.edits: list[dict[str, Any]] = []

    async def edit(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)
        if len(self.edits) in self.fail_at:
            raise RuntimeError("edit failed")


class _Response:
    def __init__(self) -> None:
        self.deferred = False

    async def defer(self) -> None:
        self.deferred = True

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        return None


class _Followup:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append(kwargs)


class _Interaction:
    def __init__(self, thread: _Thread, status: _StatusMessage) -> None:
        self.channel = thread
        self.guild = thread.guild
        self.guild_id = thread.guild.id
        self.user = SimpleNamespace(id=99, mention="<@99>")
        self.client = SimpleNamespace(
            ALLOWED_CHANNELS={10},
            UPDATE_TITLE="更新推流",
            UPDATE_TEXT="{{author}} 发布了 {{text}} {{url}}",
            UPDATE_ERROR="更新失败",
            UPDATE_MENTION_MAX_NUMBER=1,
            UPDATE_MENTION_DELAY=0,
            db_pool=object(),
        )
        self.response = _Response()
        self.followup = _Followup()
        self.status = status

    async def original_response(self) -> _StatusMessage:
        return self.status


def _patch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_grant_update(*args: Any, **kwargs: Any) -> UpdateCommit:
        return UpdateCommit(
            thread_id=100,
            guild_id=1,
            author_id=99,
            update_type="release",
            subscribers=(11, 12, 13),
            followers=(),
        )

    monkeypatch.setattr(track_command, "grant_update", fake_grant_update)
    monkeypatch.setattr(track_command.discord, "Thread", _Thread)


async def _run(interaction: _Interaction) -> None:
    callback = cast(Any, track_command.update_feed).callback
    await callback(
        interaction,
        SimpleNamespace(value="release"),
        "https://discord.com/channels/1/10/200",
        "内容",
    )


@pytest.mark.asyncio
async def test_progress_edit_failure_does_not_stop_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = _Thread()
    status = _StatusMessage(fail_at={2})
    interaction = _Interaction(thread, status)
    _patch(monkeypatch)

    await _run(interaction)

    assert len(thread.sent) == 3
    assert len(status.edits) == 4
    final_embed = status.edits[-1]["embed"]
    assert "3/3" in final_embed.footer.text


@pytest.mark.asyncio
async def test_final_edit_failure_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = _Thread()
    status = _StatusMessage(fail_at={4})
    interaction = _Interaction(thread, status)
    _patch(monkeypatch)

    await _run(interaction)

    assert len(thread.sent) == 3
    assert len(status.edits) == 4


@pytest.mark.asyncio
async def test_send_failure_still_stops_and_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = _Thread(fail_at=2)
    status = _StatusMessage()
    interaction = _Interaction(thread, status)
    _patch(monkeypatch)

    await _run(interaction)

    assert len(thread.sent) == 2
    assert len(status.edits) == 2
    failure_embed = status.edits[1]["embed"]
    assert "通知失败" in failure_embed.description


@pytest.mark.asyncio
async def test_failure_display_error_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = _Thread(fail_at=2)
    status = _StatusMessage(fail_at={2})
    interaction = _Interaction(thread, status)
    _patch(monkeypatch)

    await _run(interaction)

    assert len(thread.sent) == 2
    assert len(status.edits) == 2
