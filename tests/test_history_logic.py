from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.config import SchedulerSettings
from src.scheduler.models import (
    FetchError,
    HistoryRequest,
    HistoryTask,
    TaskState,
    TaskTransitionError,
)
from src.scheduler.service import HistoryError, HistoryService


def message(message_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=message_id)


def make_settings(**overrides: object) -> SchedulerSettings:
    values: dict[str, object] = {
        "history_page_size": 2,
        "history_workers": 1,
        "history_max_inflight": 8,
        "history_max_per_user": 4,
        "history_max_per_channel": 4,
        "page_timeout": 1.0,
        "backoff_initial": 0.01,
    }
    values.update(overrides)
    return SchedulerSettings(**values)  # type: ignore[arg-type]


def make_request(**overrides: object) -> HistoryRequest:
    values: dict[str, object] = {
        "guild_id": 1,
        "channel_id": 2,
        "requester_id": 3,
        "requested_count": 5,
        "before_message_id": None,
        "context": "test",
        "timeout": 5.0,
    }
    values.update(overrides)
    return HistoryRequest(**values)  # type: ignore[arg-type]


def test_task_state_transitions_are_explicit() -> None:
    task = HistoryTask(task_id="t", request=make_request(), future=None)
    task.transition(TaskState.RUNNING)
    task.transition(TaskState.QUEUED)
    task.transition(TaskState.RUNNING)
    task.finish(TaskState.COMPLETED)
    assert task.is_terminal
    with pytest.raises(TaskTransitionError):
        task.transition(TaskState.RUNNING)


async def test_fetches_pages_and_returns_old_to_new_order() -> None:
    pages = {
        None: [message(5), message(4)],
        4: [message(3), message(2)],
        2: [message(1)],
    }
    calls: list[tuple[int, int | None, int]] = []

    async def fetcher(channel_id: int, before: int | None, limit: int):
        calls.append((channel_id, before, limit))
        return pages[before][:limit]

    service = HistoryService(make_settings(), fetcher, clock=lambda: 0.0)
    await service.start()
    try:
        result = await service.fetch(make_request())
    finally:
        await service.stop()
    assert [item.id for item in result] == [1, 2, 3, 4, 5]
    assert calls == [(2, None, 2), (2, 4, 2), (2, 2, 1)]


async def test_empty_page_completes_with_collected_messages() -> None:
    async def fetcher(channel_id: int, before: int | None, limit: int):
        if before is None:
            return [message(3), message(2)]
        return []

    service = HistoryService(make_settings(), fetcher, clock=lambda: 0.0)
    await service.start()
    try:
        result = await service.fetch(make_request(requested_count=4))
    finally:
        await service.stop()
    assert [item.id for item in result] == [2, 3]


async def test_no_progress_is_reported() -> None:
    async def fetcher(channel_id: int, before: int | None, limit: int):
        return [message(5), message(4)]

    service = HistoryService(make_settings(), fetcher, clock=lambda: 0.0)
    await service.start()
    try:
        with pytest.raises(HistoryError) as exc_info:
            await service.fetch(make_request(requested_count=4))
    finally:
        await service.stop()
    assert exc_info.value.code == "no_progress"


async def test_timeout_is_reported_and_state_is_terminal() -> None:
    async def fetcher(channel_id: int, before: int | None, limit: int):
        await asyncio.sleep(10)
        return []

    service = HistoryService(make_settings(page_timeout=10.0), fetcher, clock=lambda: 0.0)
    await service.start()
    try:
        with pytest.raises(HistoryError) as exc_info:
            await service.fetch(make_request(timeout=0.01))
    finally:
        await service.stop()
    assert exc_info.value.code == "history_timeout"
    assert service.snapshot()["inflight"] == 0


async def test_reauthorizes_before_each_slice() -> None:
    calls = 0

    async def authorizer(request: HistoryRequest) -> None:
        nonlocal calls
        calls += 1
        if calls >= 3:
            raise HistoryError("access_denied", "权限已撤销")

    async def fetcher(channel_id: int, before: int | None, limit: int):
        if before is None:
            return [message(5), message(4)]
        return [message(3), message(2)]

    service = HistoryService(
        make_settings(), fetcher, authorizer=authorizer, clock=lambda: 0.0
    )
    await service.start()
    try:
        with pytest.raises(HistoryError) as exc_info:
            await service.fetch(make_request(requested_count=4))
    finally:
        await service.stop()
    assert exc_info.value.code == "access_denied"
    assert calls >= 3


async def test_timed_out_fetcher_cannot_mutate_task_state() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def fetcher(channel_id: int, before: int | None, limit: int):
        started.set()
        await release.wait()
        return [message(1)]

    service = HistoryService(
        make_settings(page_timeout=30.0), fetcher, clock=lambda: 0.0
    )
    await service.start()
    try:
        with pytest.raises(HistoryError):
            await service.fetch(make_request(timeout=0.01))
        await started.wait()
        release.set()
        await asyncio.sleep(0.05)
        snapshot = service.snapshot()
        assert snapshot["inflight"] == 0
        assert snapshot["tasks"] == 0
        assert snapshot["held_messages"] == 0
    finally:
        release.set()
        await service.stop()


async def test_timeout_with_progress_stores_checkpoint() -> None:
    release = asyncio.Event()

    async def fetcher(channel_id: int, before: int | None, limit: int):
        if before == 9:
            return [message(5), message(4)]
        await release.wait()
        return []

    service = HistoryService(
        make_settings(page_timeout=30.0), fetcher, clock=lambda: 0.0
    )
    await service.start()
    try:
        with pytest.raises(HistoryError):
            await service.fetch(
                make_request(requested_count=4, before_message_id=9, timeout=0.05)
            )
        assert service.snapshot()["checkpoints"]["items"] == 1
    finally:
        release.set()
        await service.stop()


def test_channel_rate_events_are_pruned() -> None:
    clock = [0.0]

    async def fetcher(channel_id: int, before: int | None, limit: int):
        return []

    service = HistoryService(make_settings(), fetcher, clock=lambda: clock[0])
    service._rate_limit_wait(1)
    clock[0] = 61.0
    service._rate_limit_wait(2)
    assert 1 not in service._channel_events
    assert 2 in service._channel_events


async def test_global_quota_rejects_when_full() -> None:
    release = asyncio.Event()

    async def fetcher(channel_id: int, before: int | None, limit: int):
        await release.wait()
        return []

    service = HistoryService(
        make_settings(history_max_inflight=1), fetcher, clock=lambda: 0.0
    )
    await service.start()
    first = asyncio.create_task(service.fetch(make_request(requester_id=1)))
    await asyncio.sleep(0)
    try:
        with pytest.raises(HistoryError) as exc_info:
            await service.fetch(make_request(requester_id=2, channel_id=3))
        assert exc_info.value.code == "queue_full"
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        await service.stop()


async def test_retry_exhaustion_stores_checkpoint() -> None:
    async def fetcher(channel_id: int, before: int | None, limit: int):
        if before == 9:
            return [message(5), message(4)]
        raise FetchError("temporary", retryable=True)

    service = HistoryService(
        make_settings(page_attempts=2, total_extra_retries=2),
        fetcher,
    )
    await service.start()
    try:
        with pytest.raises(HistoryError):
            await service.fetch(make_request(requested_count=4, before_message_id=9))
    finally:
        await service.stop()
    assert service.snapshot()["checkpoints"]["items"] == 1


async def test_timeout_without_anchor_stores_checkpoint() -> None:
    """latest 请求也应有断点能力；不能因缺少初始锚点丢弃已有进度。"""

    release = asyncio.Event()

    async def fetcher(channel_id: int, before: int | None, limit: int):
        if before is None:
            return [message(5), message(4)]
        await release.wait()
        return []

    service = HistoryService(
        make_settings(page_timeout=30.0), fetcher
    )
    await service.start()
    try:
        with pytest.raises(HistoryError):
            await service.fetch(make_request(requested_count=4, timeout=0.05))
        assert service.snapshot()["checkpoints"]["items"] == 1
    finally:
        release.set()
        await service.stop()


async def test_cancelled_task_removes_delayed_entry() -> None:
    """终止任务不得在延迟堆中留下无法清理的条目。"""

    service = HistoryService(make_settings(), lambda *_: None)  # type: ignore[arg-type]
    task = service._create_task(make_request())
    task.transition(TaskState.RUNNING)
    task.transition(TaskState.RETRY_WAIT)
    service._schedule_delayed(task, 999.0)
    assert any(entry[2] == task.task_id for entry in service._delayed)
    await service._finalize(
        task, TaskState.CANCELLED, HistoryError("cancelled", "取消")
    )
    assert not any(entry[2] == task.task_id for entry in service._delayed)
