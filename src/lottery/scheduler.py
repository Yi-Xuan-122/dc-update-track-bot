"""Lottery 专用调度器。

独立于 History/Track 调度。所有待处理对象来自数据库，进程重启后按
持久化阶段恢复；工作量按批次有界，不把外部网络等待放进数据库事务。
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any, Callable

from src.config import UTC_PLUS_8
from src.lottery.service import LotteryService

log = logging.getLogger(__name__)

STALE_PUBLISH_SECONDS = 60.0
STALE_SENDING_SECONDS = 120.0


class LotteryScheduler:
    def __init__(
        self,
        bot: Any,
        service: LotteryService,
        *,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self.bot = bot
        self.service = service
        self.task: asyncio.Task[None] | None = None
        self._wake_event = asyncio.Event()
        self._stopping = False
        self._clock = clock or (lambda: datetime.datetime.now(UTC_PLUS_8))
        self._batch_failed = False
        self._failure_delay = 5.0

    def start(self) -> None:
        if self.task is None or self.task.done():
            self._stopping = False
            self.task = asyncio.create_task(self._run())

    def wake_up(self) -> None:
        self._wake_event.set()

    async def stop(self) -> None:
        self._stopping = True
        task = self.task
        self.task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return

    def now(self) -> datetime.datetime:
        value = self._clock()
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC_PLUS_8)
        return value.astimezone(UTC_PLUS_8)

    async def _run(self) -> None:
        await self.bot.wait_until_ready()
        try:
            # 单 Scheduler 部署下，启动时仍处于 SENDING 的记录必然来自
            # 上一进程，无需等待过期阈值即可隔离。
            await self._recover_interrupted_sending(0.0)
        except Exception:
            log.exception(
                "Lottery 交付恢复检查失败",
                extra={"event": "lottery_recovery_failed"},
            )
        while not self.bot.is_closed() and not self._stopping:
            # 先清除唤醒事件再扫描；扫描期间产生的唤醒不会被随后清除。
            self._wake_event.clear()
            wait_seconds = float(self.service.settings.idle_interval)
            try:
                worked = await self.run_once()
                wait_seconds = await self._next_wait(worked)
                if not self._batch_failed:
                    self._record_success()
                self._failure_delay = 5.0
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "LotteryScheduler 主循环异常",
                    extra={"event": "lottery_scheduler_failed"},
                )
                self._record_failure("scheduler_failed")
                wait_seconds = self._failure_delay
                self._failure_delay = min(self._failure_delay * 2, 60.0)
            try:
                await asyncio.wait_for(
                    self._wake_event.wait(), timeout=max(0.5, wait_seconds)
                )
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                raise

    async def _recover_interrupted_sending(self, stale_seconds: float) -> int:
        recovered = await self.service.repository.recover_stale_sending(
            self.now(), stale_seconds
        )
        if recovered:
            log.warning(
                "Lottery 中断的交付发送已隔离为 UNKNOWN count=%s",
                recovered,
                extra={"event": "lottery_delivery_recovered_unknown"},
            )
        return recovered

    async def _next_wait(self, worked: bool) -> float:
        idle = float(self.service.settings.idle_interval)
        if worked:
            return 1.0
        try:
            next_at = await self.service.repository.next_wake_at(
                STALE_SENDING_SECONDS
            )
        except Exception:
            log.exception(
                "计算下次 Lottery 唤醒时间失败",
                extra={"event": "lottery_next_wake_failed"},
            )
            return min(idle, 30.0)
        if next_at is None:
            return idle
        if next_at.tzinfo is None:
            next_at = next_at.replace(tzinfo=datetime.timezone.utc)
        delta = (
            next_at - datetime.datetime.now(datetime.timezone.utc)
        ).total_seconds()
        return max(1.0, min(delta, idle))

    async def run_once(self) -> bool:
        self._batch_failed = False
        repository = self.service.repository
        settings = self.service.settings
        batch = int(settings.query_batch)
        now = self.now()
        recovered = await repository.recover_stale_sending(
            now, STALE_SENDING_SECONDS
        )
        if recovered:
            log.warning(
                "运行中发现中断的交付发送 count=%s",
                recovered,
                extra={"event": "lottery_delivery_recovered_unknown"},
            )
        worked = recovered > 0

        expired = await repository.list_expired_preview_ids(now, batch)
        for lottery_id, _creator_id in expired:
            try:
                worked |= await repository.expire_preview(lottery_id, now)
            except Exception:
                log.exception(
                    "关闭过期抽奖预览失败 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_preview_expire_failed"},
                )
                self._record_failure("preview_expire_failed")

        stale = await repository.list_stale_publishing_ids(
            now, STALE_PUBLISH_SECONDS, batch
        )
        for lottery_id in stale:
            try:
                worked |= await repository.isolate_stale_publish(lottery_id, now)
                log.error(
                    "抽奖发布状态长时间未确认，已隔离 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_publish_isolated"},
                )
            except Exception:
                log.exception(
                    "隔离未确认发布失败 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_publish_isolate_failed"},
                )
                self._record_failure("publish_isolate_failed")

        stale_entries = await repository.list_stale_entry_publication_ids(
            now, STALE_PUBLISH_SECONDS, batch
        )
        for lottery_id in stale_entries:
            try:
                worked |= await repository.isolate_stale_entry_publication(
                    lottery_id, now, STALE_PUBLISH_SECONDS
                )
                log.warning(
                    "抽奖入口发布长时间未确认，已隔离遗留记录 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_entry_publication_isolated"},
                )
            except Exception:
                log.exception(
                    "隔离遗留入口发布失败 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_entry_publication_isolate_failed"},
                )
                self._record_failure("entry_publication_isolate_failed")

        due_ids = await repository.list_due_draw_ids(now, batch)
        retry_ids = await repository.list_retry_draw_ids(now, batch)
        draw_ids = list(dict.fromkeys([*due_ids, *retry_ids]))
        if draw_ids:
            semaphore = asyncio.Semaphore(int(settings.draw_concurrency))

            async def _draw(lottery_id: int) -> bool:
                async with semaphore:
                    try:
                        report = await self.service.draw_once(lottery_id)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        log.exception(
                            "抽奖开奖失败 lottery=%s",
                            lottery_id,
                            extra={"event": "lottery_draw_failed"},
                        )
                        self._record_failure("draw_failed")
                        return False
                    return report is not None and report.committed

            results = await asyncio.gather(*(_draw(item) for item in draw_ids))
            worked |= any(results)

        unfinished = await repository.list_unfinished_delivery_ids(batch)
        for lottery_id in unfinished:
            try:
                worked |= await self.service.start_delivery(lottery_id)
            except Exception:
                log.exception(
                    "启动持久化交付失败 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_delivery_start_failed"},
                )
                self._record_failure("delivery_start_failed")

        try:
            delivered = await self.service.deliver_batch(self.bot, batch)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "批次交付失败",
                extra={"event": "lottery_delivery_batch_failed"},
            )
            self._record_failure("delivery_batch_failed")
            delivered = 0
        worked |= delivered > 0

        for lottery_id in unfinished:
            try:
                await repository.refresh_delivery_status(lottery_id, self.now())
            except Exception:
                log.exception(
                    "刷新交付状态失败 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_delivery_refresh_failed"},
                )
        return worked

    def _record_success(self) -> None:
        health = getattr(self.bot, "health", None)
        if health is None:
            return
        try:
            health.record_success("lottery_scheduler")
        except Exception:
            log.debug(
                "记录 Lottery 健康成功失败",
                extra={"event": "lottery_health_record_failed"},
            )

    def _record_failure(self, code: str) -> None:
        self._batch_failed = True
        health = getattr(self.bot, "health", None)
        if health is None:
            return
        try:
            health.record_failure("lottery_scheduler", code)
        except Exception:
            log.debug(
                "记录 Lottery 健康失败失败",
                extra={"event": "lottery_health_record_failed"},
            )
