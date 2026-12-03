from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from typing import Any

from src.config import UTC_PLUS_8
from src.lottery.scheduler import STALE_SENDING_SECONDS, LotteryScheduler


def now() -> datetime.datetime:
    return datetime.datetime(2026, 4, 1, 12, 0, tzinfo=UTC_PLUS_8)


class RecoveryRepository:
    def __init__(self) -> None:
        self.recover_calls: list[float] = []

    async def recover_stale_sending(
        self, _now: datetime.datetime, stale_seconds: float
    ) -> int:
        self.recover_calls.append(stale_seconds)
        return 1


class ScanRepository(RecoveryRepository):
    def __init__(self) -> None:
        super().__init__()
        self.refreshed: list[int] = []

    async def list_expired_preview_ids(self, _now: Any, _limit: int) -> list[Any]:
        return []

    async def list_stale_publishing_ids(
        self, _now: Any, _seconds: float, _limit: int
    ) -> list[int]:
        return []

    async def list_stale_entry_publication_ids(
        self, _now: Any, _seconds: float, _limit: int
    ) -> list[int]:
        return []

    async def list_due_draw_ids(self, _now: Any, _limit: int) -> list[int]:
        return []

    async def list_retry_draw_ids(self, _now: Any, _limit: int) -> list[int]:
        return []

    async def list_unfinished_delivery_ids(self, _limit: int) -> list[int]:
        return []

    async def refresh_delivery_status(
        self, lottery_id: int, _now: Any
    ) -> Any:
        self.refreshed.append(lottery_id)
        return None


class ScanService:
    def __init__(self, repository: ScanRepository) -> None:
        self.repository = repository
        self.settings = SimpleNamespace(
            query_batch=10,
            draw_concurrency=2,
            idle_interval=300.0,
        )

    async def draw_once(self, _lottery_id: int) -> Any:
        raise AssertionError("没有到期抽奖时不应调用 draw_once")

    async def start_delivery(self, _lottery_id: int) -> bool:
        raise AssertionError("没有未完成交付时不应调用 start_delivery")

    async def deliver_batch(self, _bot: Any, _limit: int) -> int:
        return 0


class FakeBot:
    def __init__(self) -> None:
        self.closed = False

    async def wait_until_ready(self) -> None:
        return None

    def is_closed(self) -> bool:
        return self.closed


async def test_startup_recovers_all_sending_claims() -> None:
    repository = RecoveryRepository()
    service = SimpleNamespace(repository=repository)
    scheduler = LotteryScheduler(
        FakeBot(), service, clock=now  # type: ignore[arg-type]
    )

    recovered = await scheduler._recover_interrupted_sending(0.0)

    assert recovered == 1
    assert repository.recover_calls == [0.0]


async def test_run_once_scans_stale_sending_periodically() -> None:
    repository = ScanRepository()
    service = ScanService(repository)
    scheduler = LotteryScheduler(
        FakeBot(), service, clock=now  # type: ignore[arg-type]
    )

    worked = await scheduler.run_once()

    assert worked is True
    assert repository.recover_calls == [STALE_SENDING_SECONDS]


class WakeScheduler(LotteryScheduler):
    async def run_once(self) -> bool:
        self.wake_up()
        self.bot.closed = True  # type: ignore[attr-defined]
        return False

    async def _next_wait(self, _worked: bool) -> float:
        return 5.0


async def test_wake_during_scan_is_not_lost() -> None:
    class Repository:
        async def recover_stale_sending(
            self, _now: Any, _seconds: float
        ) -> int:
            return 0

    service = SimpleNamespace(
        repository=Repository(),
        settings=SimpleNamespace(idle_interval=5.0),
    )
    bot = FakeBot()
    scheduler = WakeScheduler(bot, service, clock=now)  # type: ignore[arg-type]

    await asyncio.wait_for(scheduler._run(), timeout=1.0)


async def test_run_once_isolates_stale_entry_publications() -> None:
    class EntryRepository(ScanRepository):
        def __init__(self) -> None:
            super().__init__()
            self.isolated: list[int] = []

        async def list_stale_entry_publication_ids(
            self, _now: Any, _seconds: float, _limit: int
        ) -> list[int]:
            return [7]

        async def isolate_stale_entry_publication(
            self, lottery_id: int, _now: Any, _stale_seconds: float
        ) -> bool:
            self.isolated.append(lottery_id)
            return True

    repository = EntryRepository()
    scheduler = LotteryScheduler(
        FakeBot(), ScanService(repository), clock=now  # type: ignore[arg-type]
    )

    worked = await scheduler.run_once()

    assert worked is True
    assert repository.isolated == [7]
