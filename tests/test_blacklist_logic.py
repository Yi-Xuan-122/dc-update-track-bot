from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.chat.tool_src.custom_tool.DiscordTool import DiscordTool
from src.core.blacklist import (
    DEFAULT_CAPACITY,
    MAX_BLOCK_MINUTES,
    REASON_FULL,
    REASON_INVALID_DURATION,
    REASON_OK,
    REASON_PROTECTED,
    SilentBlacklist,
    get_silent_blacklist,
)


class _Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def test_block_clamps_duration_to_one_day() -> None:
    blacklist = SilentBlacklist(clock=_Clock())
    result = blacklist.block(1, 5000)
    assert result.accepted is True
    assert result.reason == REASON_OK
    assert result.minutes == MAX_BLOCK_MINUTES


def test_block_rejects_non_positive_duration() -> None:
    blacklist = SilentBlacklist(clock=_Clock())
    assert blacklist.block(1, 0).reason == REASON_INVALID_DURATION
    assert blacklist.block(1, -5).reason == REASON_INVALID_DURATION
    assert len(blacklist) == 0


def test_protected_user_is_rejected() -> None:
    blacklist = SilentBlacklist(clock=_Clock())
    result = blacklist.block(1, 10, is_protected=True)
    assert result.accepted is False
    assert result.reason == REASON_PROTECTED
    assert blacklist.is_blocked(1) is False


def test_expired_entry_is_released() -> None:
    clock = _Clock()
    blacklist = SilentBlacklist(clock=clock)
    blacklist.block(7, 1)
    assert blacklist.is_blocked(7) is True

    clock.advance(61)
    assert blacklist.is_blocked(7) is False
    assert len(blacklist) == 0


def test_capacity_rejection_keeps_valid_entries() -> None:
    clock = _Clock()
    blacklist = SilentBlacklist(capacity=2, clock=clock)
    blacklist.block(1, 10)
    blacklist.block(2, 10)

    rejected = blacklist.block(3, 10)
    assert rejected.accepted is False
    assert rejected.reason == REASON_FULL
    assert blacklist.is_blocked(1) is True
    assert blacklist.is_blocked(2) is True
    assert blacklist.is_blocked(3) is False


def test_expired_entries_free_capacity_for_new_block() -> None:
    clock = _Clock()
    blacklist = SilentBlacklist(capacity=1, clock=clock)
    blacklist.block(1, 1)

    clock.advance(61)
    result = blacklist.block(2, 5)
    assert result.accepted is True
    assert blacklist.is_blocked(2) is True


def test_existing_entry_can_be_refreshed_at_capacity() -> None:
    clock = _Clock()
    blacklist = SilentBlacklist(capacity=1, clock=clock)
    blacklist.block(1, 5)

    refreshed = blacklist.block(1, 30)
    assert refreshed.accepted is True
    assert refreshed.minutes == 30
    assert len(blacklist) == 1


def test_purge_expired_returns_removed_count() -> None:
    clock = _Clock()
    blacklist = SilentBlacklist(clock=clock)
    blacklist.block(1, 1)
    blacklist.block(2, 1)
    blacklist.block(3, 30)

    clock.advance(61)
    assert blacklist.purge_expired() == 2
    assert len(blacklist) == 1


def test_default_capacity_and_process_singleton() -> None:
    assert DEFAULT_CAPACITY == 10_000
    assert get_silent_blacklist() is get_silent_blacklist()
    assert get_silent_blacklist().capacity == DEFAULT_CAPACITY


def _patch_admin_ids(monkeypatch: pytest.MonkeyPatch, admin_ids: set[int]) -> None:
    config = SimpleNamespace(bot=SimpleNamespace(admin_ids=admin_ids))
    monkeypatch.setattr(
        "src.chat.tool_src.custom_tool.DiscordTool.get_config",
        lambda: config,
    )


@pytest.mark.asyncio
async def test_discord_tool_rejects_invalid_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_admin_ids(monkeypatch, set())
    tool = DiscordTool(blacklist=SilentBlacklist(clock=_Clock()))

    assert "大于 0" in await tool._handle_block_user(7, 0)
    assert tool.is_user_blocked(7) is False


@pytest.mark.asyncio
async def test_discord_tool_protects_admin_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_admin_ids(monkeypatch, {42})
    tool = DiscordTool(blacklist=SilentBlacklist(clock=_Clock()))

    assert "不可对Admin" in await tool._handle_block_user(42, 10)
    assert tool.is_user_blocked(42) is False


@pytest.mark.asyncio
async def test_discord_tool_reports_full_blacklist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_admin_ids(monkeypatch, set())
    tool = DiscordTool(blacklist=SilentBlacklist(capacity=1, clock=_Clock()))
    tool.blacklist.block(1, 10)

    assert "已满" in await tool._handle_block_user(2, 10)
    assert tool.is_user_blocked(1) is True
    assert tool.is_user_blocked(2) is False


@pytest.mark.asyncio
async def test_discord_tool_blocks_and_reports_clamped_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_admin_ids(monkeypatch, set())
    tool = DiscordTool(blacklist=SilentBlacklist(clock=_Clock()))

    message = await tool._handle_block_user(7, 5000)

    assert "1440" in message
    assert tool.is_user_blocked(7) is True
