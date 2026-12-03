from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.scheduler.checkpoint import (
    Checkpoint,
    CheckpointCache,
    CheckpointCapacityError,
    CheckpointKey,
)
from src.scheduler.models import HistoryRequest


def make_key(
    channel_id: int = 1,
    anchor: int | None = 100,
    count: int = 2,
    context: str = "chat",
) -> CheckpointKey:
    return CheckpointKey(
        guild_id=10,
        channel_id=channel_id,
        anchor_before_id=anchor,
        requested_count=count,
        context=context,
    )


def make_checkpoint(key: CheckpointKey, count: int = 2, now: float = 0.0, ttl: float = 10.0) -> Checkpoint:
    messages = tuple(SimpleNamespace(id=index) for index in range(count))
    return Checkpoint(
        key=key,
        messages=messages,
        next_before_message_id=count,
        created_at=now,
        expires_at=now + ttl,
    )


def test_key_from_request_matches_fields() -> None:
    request = HistoryRequest(
        guild_id=10,
        channel_id=20,
        requester_id=30,
        requested_count=100,
        before_message_id=40,
        context="summary",
    )
    key = CheckpointKey.from_request(request)
    assert key.guild_id == 10
    assert key.channel_id == 20
    assert key.anchor_before_id == 40
    assert key.requested_count == 100
    assert key.context == "summary"


def test_take_is_atomic_and_unique() -> None:
    clock = [0.0]
    cache = CheckpointCache(max_items=4, max_messages=100, ttl=10, clock=lambda: clock[0])
    key = make_key()
    cache.put(make_checkpoint(key))
    assert cache.held_messages == 2
    assert cache.take(key) is not None
    assert cache.held_messages == 0
    assert cache.take(key) is None


def test_expired_checkpoint_is_not_returned() -> None:
    clock = [0.0]
    cache = CheckpointCache(max_items=4, max_messages=100, ttl=10, clock=lambda: clock[0])
    key = make_key()
    cache.put(make_checkpoint(key))
    clock[0] = 11.0
    assert cache.take(key) is None
    assert cache.expired == 1


def test_lru_eviction() -> None:
    clock = [0.0]
    cache = CheckpointCache(max_items=1, max_messages=100, ttl=10, clock=lambda: clock[0])
    first = make_key(channel_id=1)
    second = make_key(channel_id=2)
    cache.put(make_checkpoint(first))
    cache.put(make_checkpoint(second))
    assert cache.peek(first) is None
    assert cache.peek(second) is not None
    assert cache.evicted == 1


def test_message_capacity_is_enforced() -> None:
    cache = CheckpointCache(max_items=4, max_messages=3, ttl=10)
    with pytest.raises(CheckpointCapacityError):
        cache.put(make_checkpoint(make_key(), count=4))


def test_message_capacity_evicts_then_fails() -> None:
    cache = CheckpointCache(max_items=4, max_messages=4, ttl=10, clock=lambda: 0.0)
    cache.put(make_checkpoint(make_key(channel_id=1), count=3))
    cache.put(make_checkpoint(make_key(channel_id=2), count=3))
    assert cache.peek(make_key(channel_id=1)) is None
    assert cache.peek(make_key(channel_id=2)) is not None
    assert cache.evicted == 1


def test_invalidate_channel_removes_all_entries() -> None:
    cache = CheckpointCache(max_items=4, max_messages=100, ttl=10, clock=lambda: 0.0)
    cache.put(make_checkpoint(make_key(channel_id=7, anchor=1)))
    cache.put(make_checkpoint(make_key(channel_id=7, anchor=2)))
    cache.put(make_checkpoint(make_key(channel_id=8, anchor=3)))
    assert cache.invalidate_channel(7) == 2
    assert cache.snapshot()["items"] == 1
    assert cache.snapshot()["messages"] == 2


def test_context_is_part_of_key() -> None:
    first = make_key(context="chat")
    second = make_key(context="summary")
    assert first != second


def test_evict_until_releases_lru_for_active_tasks() -> None:
    cache = CheckpointCache(
        max_items=4, max_messages=100, ttl=10, clock=lambda: 0.0
    )
    cache.put(make_checkpoint(make_key(channel_id=1), count=3))
    cache.put(make_checkpoint(make_key(channel_id=2), count=3))
    assert cache.held_messages == 6
    removed = cache.evict_until(3)
    assert removed == 1
    assert cache.held_messages == 3
    assert cache.peek(make_key(channel_id=1)) is None
    assert cache.peek(make_key(channel_id=2)) is not None
