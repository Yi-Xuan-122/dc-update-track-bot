"""统一 History Service。

负责请求准入、切片调度、限流、重试、取消、ETA 与跨任务断点缓存。
调用方只使用 fetch()/estimate()/snapshot()，不接触内部队列与 Future。
"""

from __future__ import annotations

import asyncio
import heapq
import logging
import math
import time
import uuid
from collections import deque
from typing import Any, Callable

from src.config import SchedulerSettings
from src.scheduler.checkpoint import Checkpoint, CheckpointCache, CheckpointKey
from src.scheduler.models import (
    Authorizer,
    FetchError,
    HistoryRequest,
    HistoryTask,
    PageFetcher,
    TaskState,
)

log = logging.getLogger(__name__)


class HistoryError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_safe_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


class HistoryService:
    def __init__(
        self,
        settings: SchedulerSettings,
        fetcher: PageFetcher,
        *,
        authorizer: Authorizer | None = None,
        checkpoint_cache: CheckpointCache | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.fetcher = fetcher
        self.authorizer = authorizer
        self.clock = clock
        self.checkpoints = checkpoint_cache or CheckpointCache(
            max_items=settings.checkpoint_max_items,
            max_messages=settings.checkpoint_max_messages,
            ttl=settings.checkpoint_ttl,
        )
        self._ready: deque[HistoryTask] = deque()
        self._delayed: list[tuple[float, int, str]] = []
        self._tasks: dict[str, HistoryTask] = {}
        self._sequence = 0
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._workers: list[asyncio.Task[None]] = []
        self._inflight = 0
        self._per_user: dict[int, int] = {}
        self._per_channel: dict[int, int] = {}
        self._channel_events: dict[int, deque[float]] = {}
        self._held_messages = 0
        self._fetch_times: deque[float] = deque(maxlen=settings.eta_samples)
        self._last_channel_prune = 0.0
        self._started = False
        self._stopped = False
        self.started_at: float | None = None

    async def start(self) -> None:
        if self._started or self._stopped:
            return
        self._started = True
        self.started_at = self.clock()
        for index in range(self.settings.history_workers):
            self._workers.append(
                asyncio.create_task(self._worker(index), name=f"history-{index}")
            )
        log.info(
            "HistoryService 已启动 workers=%s",
            self.settings.history_workers,
            extra={"event": "history_started"},
        )

    async def stop(self, timeout: float = 10.0) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._stop.set()
        self._wake.set()
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.wait_for(
                asyncio.gather(*self._workers, return_exceptions=True), timeout
            )
        self._workers.clear()
        for task in list(self._tasks.values()):
            await self._finalize(
                task,
                TaskState.CANCELLED,
                HistoryError("service_stopped", "服务关闭，任务取消"),
            )
        self._tasks.clear()
        self._ready.clear()
        self._delayed.clear()
        self._per_user.clear()
        self._per_channel.clear()
        self._channel_events.clear()
        self._inflight = 0
        self._held_messages = 0
        log.info("HistoryService 已停止", extra={"event": "history_stopped"})

    async def fetch(self, request: HistoryRequest) -> list[Any]:
        if not self._started or self._stopped:
            raise HistoryError("service_unavailable", "历史服务未运行")
        await self._authorize(request)
        # 先完成准入，再原子取走 Checkpoint；配额拒绝不能消耗断点。
        self._acquire_quota(request)
        task = self._create_task(request)
        key = CheckpointKey.from_request(request)
        cached = self.checkpoints.take(key)
        if cached is not None:
            task.collected = list(cached.messages)
            task.cursor_before = cached.next_before_message_id
            self._held_messages += len(task.collected)
            if len(task.collected) >= request.requested_count:
                await self._finalize(task, TaskState.COMPLETED, None)
                return list(task.collected[: request.requested_count])
        self._ready.append(task)
        self._wake.set()
        try:
            if task.future is None:
                raise HistoryError("internal_error", "任务缺少 Future")
            return await asyncio.wait_for(task.future, timeout=request.timeout)
        except asyncio.TimeoutError as exc:
            await self._cancel_task(task, TaskState.TIMEOUT)
            raise HistoryError("history_timeout", "历史抓取超时") from exc
        except asyncio.CancelledError:
            await self._cancel_task(task, TaskState.CANCELLED)
            raise
        finally:
            if not task.is_terminal:
                await self._finalize(
                    task,
                    TaskState.CANCELLED,
                    HistoryError("caller_closed", "调用方提前结束"),
                )

    async def _authorize(self, request: HistoryRequest) -> None:
        if self.authorizer is None:
            return
        try:
            await self.authorizer(request)
        except HistoryError:
            raise
        except Exception as exc:
            raise HistoryError("access_denied", "无权读取目标频道") from exc

    def _acquire_quota(self, request: HistoryRequest) -> None:
        if self._inflight >= self.settings.history_max_inflight:
            raise HistoryError("queue_full", "历史任务已达全局上限，请稍后重试")
        user_count = self._per_user.get(request.requester_id, 0)
        if user_count >= self.settings.history_max_per_user:
            raise HistoryError("user_quota", "同一用户的历史任务过多")
        channel_count = self._per_channel.get(request.channel_id, 0)
        if channel_count >= self.settings.history_max_per_channel:
            raise HistoryError("channel_quota", "该频道的历史任务过多")
        self._inflight += 1
        self._per_user[request.requester_id] = user_count + 1
        self._per_channel[request.channel_id] = channel_count + 1

    def _release_quota(self, task: HistoryTask) -> None:
        if not task.quota_acquired:
            return
        task.quota_acquired = False
        request = task.request
        self._inflight = max(0, self._inflight - 1)
        user_count = self._per_user.get(request.requester_id, 0) - 1
        if user_count > 0:
            self._per_user[request.requester_id] = user_count
        else:
            self._per_user.pop(request.requester_id, None)
        channel_count = self._per_channel.get(request.channel_id, 0) - 1
        if channel_count > 0:
            self._per_channel[request.channel_id] = channel_count
        else:
            self._per_channel.pop(request.channel_id, None)

    def _create_task(self, request: HistoryRequest) -> HistoryTask:
        now = self.clock()
        task = HistoryTask(
            task_id=uuid.uuid4().hex,
            request=request,
            created_at=now,
            deadline=now + request.timeout,
            future=asyncio.get_running_loop().create_future(),
            quota_acquired=True,
        )
        task.cursor_before = request.before_message_id
        self._tasks[task.task_id] = task
        return task

    def estimate(self, request: HistoryRequest) -> dict[str, Any]:
        page_size = max(1, self.settings.history_page_size)
        remaining_slices = math.ceil(request.requested_count / page_size)
        if self._fetch_times:
            average = sum(self._fetch_times) / len(self._fetch_times)
        else:
            average = 0.5
        workers = max(1, len(self._workers) or self.settings.history_workers)
        ahead = len(self._ready) + len(self._delayed)
        estimated = (remaining_slices + ahead) * average / workers
        return {
            "remaining_slices": remaining_slices,
            "queued": len(self._ready),
            "delayed": len(self._delayed),
            "inflight": self._inflight,
            "workers": workers,
            "average_slice_seconds": round(average, 3),
            "estimated_seconds": round(max(0.0, estimated), 3),
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "started": self._started,
            "stopped": self._stopped,
            "inflight": self._inflight,
            "ready": len(self._ready),
            "delayed": len(self._delayed),
            "tasks": len(self._tasks),
            "held_messages": self._held_messages,
            "workers": len(self._workers),
            "checkpoints": self.checkpoints.snapshot(),
        }

    async def _worker(self, _worker_id: int) -> None:
        while not self._stop.is_set():
            task = await self._next_task()
            if task is not None:
                await self._run_task(task)

    async def _next_task(self) -> HistoryTask | None:
        while not self._stop.is_set():
            now = self.clock()
            self._promote_due(now)
            while self._ready and self._ready[0].is_terminal:
                self._ready.popleft()
            if self._ready:
                return self._ready.popleft()
            timeout = self._next_delay(now)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout)
            except asyncio.TimeoutError:
                continue
        return None

    def _promote_due(self, now: float) -> None:
        while self._delayed and self._delayed[0][0] <= now:
            _, _, task_id = heapq.heappop(self._delayed)
            task = self._tasks.get(task_id)
            if task is None or task.is_terminal:
                continue
            if task.state not in (TaskState.RATE_LIMITED, TaskState.RETRY_WAIT):
                continue
            task.transition(TaskState.QUEUED)
            self._ready.append(task)

    def _next_delay(self, now: float) -> float | None:
        while self._delayed:
            when, _, task_id = self._delayed[0]
            task = self._tasks.get(task_id)
            if (
                task is None
                or task.is_terminal
                or task.state
                not in (TaskState.RATE_LIMITED, TaskState.RETRY_WAIT)
            ):
                heapq.heappop(self._delayed)
                continue
            return max(0.0, when - now)
        return None

    def _schedule_delayed(self, task: HistoryTask, when: float) -> None:
        self._sequence += 1
        heapq.heappush(self._delayed, (when, self._sequence, task.task_id))
        self._wake.set()

    def _owns_task(self, task: HistoryTask, generation: int) -> bool:
        """外部 await 返回后重新确认任务仍由当前租约持有。"""

        return (
            self._tasks.get(task.task_id) is task
            and not task.is_terminal
            and task.state is TaskState.RUNNING
            and task.generation == generation
        )

    async def _run_task(self, task: HistoryTask) -> None:
        if self._tasks.get(task.task_id) is not task or task.is_terminal:
            return
        if self.clock() >= task.deadline:
            await self._finalize(
                task,
                TaskState.TIMEOUT,
                HistoryError("history_timeout", "任务超过总时限"),
            )
            return
        try:
            task.transition(TaskState.RUNNING)
        except Exception:
            return
        task.generation += 1
        generation = task.generation
        try:
            # 每个执行边界重新授权；权限撤销后不再读取下一页。
            await self._authorize(task.request)
            if not self._owns_task(task, generation):
                return
            if self.clock() >= task.deadline:
                await self._finalize(
                    task,
                    TaskState.TIMEOUT,
                    HistoryError("history_timeout", "授权复核超过任务时限"),
                )
                return
            await self._fetch_slice(task, generation)
        except asyncio.CancelledError:
            if self._owns_task(task, generation):
                await self._finalize(
                    task,
                    TaskState.CANCELLED,
                    HistoryError("cancelled", "任务被取消"),
                )
            raise
        except HistoryError as exc:
            if not self._owns_task(task, generation):
                return
            await self._finalize(task, TaskState.FAILED, exc)
        except FetchError as exc:
            if not self._owns_task(task, generation):
                return
            await self._handle_fetch_error(task, exc)
        except Exception:
            if not self._owns_task(task, generation):
                return
            log.exception(
                "History 任务未预期失败 task=%s",
                task.task_id,
                extra={"event": "history_task_failed"},
            )
            await self._finalize(
                task,
                TaskState.FAILED,
                HistoryError("internal_error", "历史任务内部错误"),
            )

    async def _fetch_slice(self, task: HistoryTask, generation: int) -> None:
        if not self._owns_task(task, generation):
            return
        remaining = task.remaining()
        if remaining <= 0:
            await self._finalize(task, TaskState.COMPLETED, None)
            return
        wait = self._rate_limit_wait(task.request.channel_id)
        if wait > 0:
            if self.clock() + wait >= task.deadline:
                await self._finalize(
                    task,
                    TaskState.TIMEOUT,
                    HistoryError("history_timeout", "限流等待超过任务时限"),
                )
                return
            task.transition(TaskState.RATE_LIMITED)
            self._schedule_delayed(task, self.clock() + wait)
            return
        limit = min(self.settings.history_page_size, remaining)
        timeout = min(
            self.settings.page_timeout,
            max(0.0, task.deadline - self.clock()),
        )
        if timeout <= 0:
            await self._finalize(
                task,
                TaskState.TIMEOUT,
                HistoryError("history_timeout", "任务超过总时限"),
            )
            return
        started = self.clock()
        try:
            page = await asyncio.wait_for(
                self.fetcher(task.request.channel_id, task.cursor_before, limit),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            if not self._owns_task(task, generation):
                return
            raise FetchError("page_timeout", retryable=True) from exc
        except FetchError:
            if not self._owns_task(task, generation):
                return
            raise
        except Exception as exc:
            if not self._owns_task(task, generation):
                return
            raise FetchError(str(exc), retryable=True) from exc
        # Fetcher 的 await 可能跨越超时/取消；返回后不得再碰已终止任务。
        if not self._owns_task(task, generation):
            return
        self._fetch_times.append(self.clock() - started)
        messages = list(page)
        if not messages:
            await self._finalize(task, TaskState.COMPLETED, None)
            return
        seen = {
            getattr(item, "id", id(item)) for item in task.collected
        }
        fresh = [
            item
            for item in reversed(messages)
            if getattr(item, "id", id(item)) not in seen
        ]
        if not fresh:
            await self._finalize(
                task,
                TaskState.FAILED,
                HistoryError("no_progress", "分页没有产生新消息"),
            )
            return
        if (
            self._held_messages
            + self.checkpoints.held_messages
            + len(fresh)
            > self.settings.global_held_messages
        ):
            # 统一预算不足时先淘汰可释放的 Checkpoint，再终止活动任务。
            target = max(
                0,
                self.settings.global_held_messages
                - self._held_messages
                - len(fresh),
            )
            self.checkpoints.evict_until(target)
        if (
            self._held_messages
            + self.checkpoints.held_messages
            + len(fresh)
            > self.settings.global_held_messages
        ):
            await self._finalize(
                task,
                TaskState.FAILED,
                HistoryError("memory_limit", "历史消息占用达到全局上限"),
            )
            return
        task.collected[0:0] = fresh
        self._held_messages += len(fresh)
        last_id = getattr(messages[-1], "id", None)
        if last_id is None:
            await self._finalize(
                task,
                TaskState.FAILED,
                HistoryError("invalid_page", "分页消息缺少 ID"),
            )
            return
        task.cursor_before = int(last_id)
        task.page_attempts = 0
        if len(task.collected) >= task.request.requested_count:
            await self._finalize(task, TaskState.COMPLETED, None)
            return
        task.transition(TaskState.QUEUED)
        self._ready.append(task)
        self._wake.set()

    def _prune_channel_events(self, now: float) -> None:
        """定期清理过期频道记录，避免长期运行后字典无界增长。"""

        interval = max(1.0, self.settings.channel_window)
        if now - self._last_channel_prune < interval:
            return
        self._last_channel_prune = now
        for channel_id, events in list(self._channel_events.items()):
            while events and events[0] <= now - self.settings.channel_window:
                events.popleft()
            if not events:
                self._channel_events.pop(channel_id, None)

    def _rate_limit_wait(self, channel_id: int) -> float:
        now = self.clock()
        self._prune_channel_events(now)
        events = self._channel_events.setdefault(channel_id, deque())
        while events and events[0] <= now - self.settings.channel_window:
            events.popleft()
        if len(events) >= self.settings.channel_rate:
            return max(0.0, events[0] + self.settings.channel_window - now)
        events.append(now)
        return 0.0

    async def _handle_fetch_error(self, task: HistoryTask, error: FetchError) -> None:
        if not error.retryable:
            await self._finalize(
                task,
                TaskState.FAILED,
                HistoryError("fetch_failed", error.message),
            )
            return
        task.page_attempts += 1
        task.total_retries += 1
        if (
            task.page_attempts >= self.settings.page_attempts
            or task.total_retries > self.settings.total_extra_retries
        ):
            await self._finalize(
                task,
                TaskState.FAILED,
                HistoryError("retry_exhausted", error.message),
            )
            return
        delay = min(
            self.settings.backoff_initial * (2 ** (task.page_attempts - 1)),
            self.settings.backoff_max,
        )
        if error.retry_after is not None:
            delay = max(delay, error.retry_after)
        if self.clock() + delay >= task.deadline:
            await self._finalize(
                task,
                TaskState.TIMEOUT,
                HistoryError("history_timeout", "退避后超过任务总时限"),
            )
            return
        task.transition(TaskState.RETRY_WAIT)
        self._schedule_delayed(task, self.clock() + delay)

    async def _finalize(
        self,
        task: HistoryTask,
        state: TaskState,
        error: HistoryError | None,
    ) -> None:
        if task.is_terminal:
            return
        try:
            task.finish(state)
        except Exception:
            log.exception("History 任务终止状态转换失败", extra={"event": "history_finalize_failed"})
            return
        self._tasks.pop(task.task_id, None)
        self._remove_ready(task.task_id)
        self._remove_delayed(task.task_id)
        self._held_messages = max(0, self._held_messages - len(task.collected))
        self._release_quota(task)
        future = task.future
        if state is TaskState.COMPLETED:
            result = list(task.collected[: task.request.requested_count])
            if future is not None and not future.done():
                future.set_result(result)
            return
        if (
            state in {TaskState.FAILED, TaskState.TIMEOUT}
            and error is not None
            and error.code in {"retry_exhausted", "history_timeout"}
            and task.collected
        ):
            self._store_checkpoint(task)
        if future is not None and not future.done():
            if state is TaskState.CANCELLED:
                # 调用方已取消或服务正在关闭，不再投递无人取回的异常。
                future.cancel()
            else:
                future.set_exception(
                    error or HistoryError("failed", "历史任务失败")
                )

    async def _cancel_task(self, task: HistoryTask, state: TaskState) -> None:
        message = "历史抓取超时" if state is TaskState.TIMEOUT else "历史任务被取消"
        code = "history_timeout" if state is TaskState.TIMEOUT else "cancelled"
        await self._finalize(task, state, HistoryError(code, message))

    def _remove_ready(self, task_id: str) -> None:
        if not self._ready:
            return
        self._ready = deque(
            task for task in self._ready if task.task_id != task_id
        )

    def _remove_delayed(self, task_id: str) -> None:
        """终止任务时同步移除延迟堆条目，避免 tombstone 长期积累。"""

        if not any(entry[2] == task_id for entry in self._delayed):
            return
        self._delayed = [
            entry for entry in self._delayed if entry[2] != task_id
        ]
        heapq.heapify(self._delayed)

    def _store_checkpoint(self, task: HistoryTask) -> None:
        now = self.clock()
        checkpoint = Checkpoint(
            key=CheckpointKey.from_request(task.request),
            messages=tuple(task.collected),
            next_before_message_id=task.cursor_before,
            created_at=now,
            expires_at=now + self.settings.checkpoint_ttl,
        )
        if (
            self.checkpoints.held_messages + len(task.collected)
            > self.settings.global_held_messages
        ):
            target = max(
                0,
                self.settings.global_held_messages - len(task.collected),
            )
            self.checkpoints.evict_until(target)
        if (
            self.checkpoints.held_messages + len(task.collected)
            > self.settings.global_held_messages
        ):
            log.warning(
                "Checkpoint 保存超出统一消息预算 task=%s",
                task.task_id,
                extra={"event": "checkpoint_budget_exceeded"},
            )
            return
        try:
            self.checkpoints.put(checkpoint)
        except Exception:
            log.warning(
                "Checkpoint 保存失败 task=%s",
                task.task_id,
                extra={"event": "checkpoint_store_failed"},
            )
