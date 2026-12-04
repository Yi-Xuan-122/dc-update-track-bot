"""结构化日志运行时。

输出、过滤、聚合与队列相互独立。日志提交不执行网络或磁盘等待，
普通记录与关键记录使用独立的有界队列。
"""

from __future__ import annotations

import atexit
import contextvars
import datetime
import json
import logging
import logging.handlers
import queue
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from src.core.redaction import redact


@dataclass(frozen=True)
class LoggingConfig:
    level: str = "INFO"
    format: str = "text"
    stdout_enabled: bool = True
    file_enabled: bool = False
    file_path: str | None = None
    file_max_bytes: int = 32 * 1024 * 1024
    file_backup_count: int = 5
    queue_capacity: int = 4096
    critical_queue_capacity: int = 256
    record_max_bytes: int = 16 * 1024
    flush_timeout: float = 5.0
    aggregation_interval: float = 60.0
    aggregation_max_keys: int = 4096


_CONTEXT: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "log_context", default={}
)
_CONTEXT_KEYS = (
    "request_id",
    "task_id",
    "agent_id",
    "execution_id",
    "lottery_id",
    "error_code",
)
# 诊断字段白名单：key -> (类型, 字符串上限)。
# 不直接输出 LogRecord.__dict__，也不记录任意对象 repr。
_DIAGNOSTIC_FIELDS: dict[str, tuple[str, int | None]] = {
    "stage": ("text", 128),
    "reason": ("text", 128),
    "exception_type": ("text", 128),
    "exception_chain": ("text", 256),
    "error_summary": ("text", 512),
    "http_status": ("int", None),
    "retryable": ("bool", None),
    "elapsed_ms": ("number", None),
    "attempt": ("int", None),
    "provider": ("text", 64),
    "model": ("text", 128),
    "hostname": ("text", 253),
    "source": ("text", 32),
    "bytes": ("int", None),
    "limit": ("int", None),
    "used_bytes": ("int", None),
    "skipped_count": ("int", None),
    "rejected_count": ("int", None),
    "budget_skipped": ("bool", None),
    "finish_reason": ("text", 64),
    "response_text_length": ("int", None),
    "json_line": ("int", None),
    "json_column": ("int", None),
    "json_position": ("int", None),
    "field": ("text", 64),
}
_SAFE_FIELD_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_HTTP_CLIENT_LOGGERS = ("httpx", "httpcore", "urllib3")


def _diagnostic_value(record: logging.LogRecord, key: str) -> Any:
    """返回通过类型与长度校验的诊断值；不合法时丢弃。"""

    value = getattr(record, key, None)
    if key == "http_status" and value is None:
        # 兼容既有 status 传参；只接受整数 HTTP 状态码。
        value = getattr(record, "status", None)
    if value is None:
        return None
    kind, limit = _DIAGNOSTIC_FIELDS[key]
    if kind == "bool":
        return value if isinstance(value, bool) else None
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if key == "field":
        return text if _SAFE_FIELD_NAME.fullmatch(text) else None
    return redact(text, limit or 256)


def silence_http_client_debug() -> None:
    """第三方 HTTP 调试日志可能包含完整 URL、头或正文。"""

    for name in _HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def bind_context(**values: str) -> contextvars.Token:
    merged = dict(_CONTEXT.get())
    merged.update({key: str(value) for key, value in values.items() if value is not None})
    return _CONTEXT.set(merged)


def reset_context(token: contextvars.Token) -> None:
    _CONTEXT.reset(token)


class ContextFilter(logging.Filter):
    def __init__(self, max_bytes: int) -> None:
        super().__init__()
        self.max_bytes = max_bytes

    def filter(self, record: logging.LogRecord) -> bool:
        context = _CONTEXT.get()
        for key in _CONTEXT_KEYS:
            if getattr(record, key, None) is None and key in context:
                setattr(record, key, context[key])
        record.msg = redact(record.getMessage(), self.max_bytes)
        record.args = ()
        if record.exc_info and record.exc_info[0] is not None:
            formatter = logging.Formatter()
            record.exc_text = redact(
                formatter.formatException(record.exc_info), self.max_bytes * 4
            )
            record.exc_info = None
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.datetime.fromtimestamp(
                record.created, datetime.timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "category": getattr(record, "category", "runtime"),
            "module": record.name,
            "event": getattr(record, "event", ""),
            "message": record.getMessage(),
        }
        for key in _CONTEXT_KEYS:
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        for key in _DIAGNOSTIC_FIELDS:
            value = _diagnostic_value(record, key)
            if value is not None:
                payload[key] = value
        if record.exc_text:
            payload["exception"] = record.exc_text
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        parts = [
            datetime.datetime.fromtimestamp(
                record.created, datetime.timezone.utc
            ).isoformat(timespec="milliseconds"),
            record.levelname,
            getattr(record, "category", "runtime"),
            record.name,
            getattr(record, "event", ""),
            record.getMessage(),
        ]
        for key in _CONTEXT_KEYS:
            value = getattr(record, key, None)
            if value is not None:
                parts.append(f"{key}={value}")
        for key in _DIAGNOSTIC_FIELDS:
            value = _diagnostic_value(record, key)
            if value is not None:
                parts.append(f"{key}={value}")
        line = " | ".join(str(part) for part in parts)
        if record.exc_text:
            line = f"{line}\n{record.exc_text}"
        return line


def build_fingerprint(record: logging.LogRecord) -> str:
    scope = (
        getattr(record, "scope_id", None)
        or getattr(record, "task_id", None)
        or getattr(record, "agent_id", None)
        or getattr(record, "lottery_id", None)
        or record.name
    )
    # 业务模块普遍使用 extra["event"]；event_code 仅作为兼容。
    event = getattr(record, "event", None) or getattr(
        record, "event_code", None
    )
    return "|".join(
        (
            record.name,
            str(event or "-"),
            str(getattr(record, "error_code", "-")),
            str(scope),
        )
    )


@dataclass
class _AggregateEntry:
    first_seen: float
    last_seen: float
    emitted_at: float
    count: int = 1
    suppressed: int = 0
    pending: bool = False


class AggregationBuffer:
    """有界错误指纹聚合。

    首次出现立即放行；同一指纹在周期内被抑制并累计。周期结束后由
    定时线程输出汇总，不依赖下一次错误到达。
    """

    def __init__(
        self,
        max_keys: int = 4096,
        interval: float = 60.0,
        ttl: float = 3600.0,
        clock: Any = time.monotonic,
    ) -> None:
        if max_keys <= 0 or interval <= 0:
            raise ValueError("聚合参数必须为正数")
        self.max_keys = max_keys
        self.interval = interval
        self.ttl = ttl
        self.clock = clock
        self._entries: dict[str, _AggregateEntry] = {}
        self._lock = threading.Lock()
        self.overflow = 0

    def should_emit(self, fingerprint: str) -> bool:
        now = self.clock()
        with self._lock:
            entry = self._entries.get(fingerprint)
            if entry is None:
                if len(self._entries) >= self.max_keys:
                    self.overflow += 1
                    return True
                self._entries[fingerprint] = _AggregateEntry(now, now, now)
                return True
            entry.count += 1
            entry.last_seen = now
            if now - entry.emitted_at < self.interval:
                entry.suppressed += 1
                return False
            # 周期到期时保留上一周期的抑制计数，等待 drain_due 汇总；
            # 不能在这里清空，否则后台线程稍晚到达会丢失统计。
            entry.pending = True
            entry.emitted_at = now
            return True

    def drain_due(self, now: float | None = None) -> list[dict[str, Any]]:
        current = self.clock() if now is None else now
        result: list[dict[str, Any]] = []
        with self._lock:
            for fingerprint, entry in list(self._entries.items()):
                if current - entry.last_seen > self.ttl:
                    del self._entries[fingerprint]
                    continue
                # 达到配置的聚合周期后才输出；后台线程的执行频率
                # 不应决定实际汇总频率。
                if not entry.pending and current - entry.emitted_at < self.interval:
                    continue
                if entry.suppressed == 0 and not entry.pending:
                    continue
                result.append(
                    {
                        "fingerprint": fingerprint,
                        "count": entry.count,
                        "suppressed": entry.suppressed,
                        "first_seen_ago": round(
                            current - entry.first_seen, 3
                        ),
                        "last_seen_ago": round(current - entry.last_seen, 3),
                    }
                )
                entry.emitted_at = current
                entry.pending = False
                entry.count = 0
                entry.suppressed = 0
        return result


class AggregationFilter(logging.Filter):
    def __init__(self, buffer: AggregationBuffer) -> None:
        super().__init__()
        self.buffer = buffer

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "_aggregated", False):
            return True
        if record.levelno < logging.ERROR:
            return True
        return self.buffer.should_emit(build_fingerprint(record))


class RoutingHandler(logging.Handler):
    """按级别把记录送入普通或关键队列。"""

    def __init__(self, normal: queue.Queue, critical: queue.Queue) -> None:
        super().__init__()
        self.normal = normal
        self.critical = critical
        self.dropped = 0
        self.critical_dropped = 0
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        target = self.critical if record.levelno >= logging.ERROR else self.normal
        try:
            target.put_nowait(record)
        except queue.Full:
            with self._lock:
                self.dropped += 1
                if target is self.critical:
                    self.critical_dropped += 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "dropped": self.dropped,
                "critical_dropped": self.critical_dropped,
                "normal_pending": self.normal.qsize(),
                "critical_pending": self.critical.qsize(),
            }


class _QueueWorker(threading.Thread):
    def __init__(self, source: queue.Queue, handlers: list[logging.Handler]) -> None:
        super().__init__(name="log-worker", daemon=True)
        self.source = source
        self.handlers = handlers
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                record = self.source.get(timeout=0.2)
            except queue.Empty:
                continue
            self._handle(record)
        while True:
            try:
                record = self.source.get_nowait()
            except queue.Empty:
                break
            self._handle(record)

    def _handle(self, record: logging.LogRecord) -> None:
        for handler in self.handlers:
            if record.levelno >= handler.level:
                handler.handle(record)

    def stop(self, timeout: float) -> bool:
        self._stop_event.set()
        self.join(timeout)
        return not self.is_alive()


class LoggingRuntime:
    def __init__(self, config: LoggingConfig) -> None:
        self.config = config
        self.buffer = AggregationBuffer(
            max_keys=config.aggregation_max_keys,
            interval=config.aggregation_interval,
        )
        self.normal_queue: queue.Queue = queue.Queue(maxsize=config.queue_capacity)
        self.critical_queue: queue.Queue = queue.Queue(
            maxsize=config.critical_queue_capacity
        )
        self.routing = RoutingHandler(self.normal_queue, self.critical_queue)
        self._handlers: list[logging.Handler] = []
        self._workers: list[_QueueWorker] = []
        self._flusher: threading.Thread | None = None
        self._stop = threading.Event()
        self.started = False
        self.lost_on_shutdown = 0

    def start(self) -> None:
        if self.started:
            return
        context_filter = ContextFilter(self.config.record_max_bytes)
        self.routing.addFilter(context_filter)
        self.routing.addFilter(AggregationFilter(self.buffer))
        self.routing.setLevel(1)

        formatter: logging.Formatter
        if self.config.format == "json":
            formatter = JsonFormatter()
        else:
            formatter = TextFormatter()

        if self.config.stdout_enabled:
            stdout = logging.StreamHandler()
            stdout.setFormatter(formatter)
            self._handlers.append(stdout)
        if self.config.file_enabled and self.config.file_path:
            file_handler = logging.handlers.RotatingFileHandler(
                filename=self.config.file_path,
                maxBytes=self.config.file_max_bytes,
                backupCount=self.config.file_backup_count,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            self._handlers.append(file_handler)

        root = logging.getLogger()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        level = logging.getLevelName(self.config.level.upper())
        root.setLevel(level if isinstance(level, int) else logging.INFO)
        root.addHandler(self.routing)
        silence_http_client_debug()

        for source in (self.normal_queue, self.critical_queue):
            worker = _QueueWorker(source, self._handlers)
            worker.start()
            self._workers.append(worker)

        self._flusher = threading.Thread(
            target=self._flush_loop, name="log-flusher", daemon=True
        )
        self._flusher.start()
        self.started = True

    def _flush_loop(self) -> None:
        interval = max(0.5, min(self.config.aggregation_interval, 5.0))
        while not self._stop.wait(interval):
            for item in self.buffer.drain_due():
                self._emit_summary(item)

    def _emit_summary(self, item: dict[str, Any]) -> None:
        logging.getLogger("dcbot.aggregate").error(
            "重复错误汇总: fingerprint=%s count=%s suppressed=%s",
            item["fingerprint"],
            item["count"],
            item["suppressed"],
            extra={"event": "log_aggregate", "_aggregated": True},
        )

    def snapshot(self) -> dict[str, Any]:
        data = self.routing.snapshot()
        with self.buffer._lock:
            data["aggregation_keys"] = len(self.buffer._entries)
        data["aggregation_overflow"] = self.buffer.overflow
        data["lost_on_shutdown"] = self.lost_on_shutdown
        return data

    def shutdown(self) -> None:
        if not self.started:
            return
        self._stop.set()
        deadline = time.monotonic() + self.config.flush_timeout
        abandoned = False
        if self._flusher is not None:
            self._flusher.join(max(0.0, deadline - time.monotonic()))
        for worker in self._workers:
            remaining = max(0.0, deadline - time.monotonic())
            if not worker.stop(remaining):
                self.lost_on_shutdown += worker.source.qsize()
                abandoned = True
        root = logging.getLogger()
        root.removeHandler(self.routing)
        # 无论 Worker 是否全部退出，Handler 的 flush/close 都可能在
        # 磁盘或输出设备上阻塞；统一交给 daemon 线程并有界等待。
        closer = threading.Thread(
            target=self._close_handlers,
            name="log-close",
            daemon=True,
        )
        closer.start()
        closer.join(max(0.0, deadline - time.monotonic()))
        if closer.is_alive():
            abandoned = True
        self._workers.clear()
        self.started = False
        if abandoned:
            # 解释器退出时标准库还会再次调用 logging.shutdown()，它可能
            # 重新获取仍被后台线程持有的 Handler 锁。应用已经完成有界
            # 关闭，这里移除标准库注册，避免退出阶段再次阻塞。
            # 无法可靠中断阻塞的 OS I/O；进程级退出仍由容器停止期限兜底。
            atexit.unregister(logging.shutdown)

    def _close_handlers(self) -> None:
        handlers, self._handlers = self._handlers, []
        for handler in handlers:
            try:
                handler.flush()
            except Exception:
                continue
            try:
                handler.close()
            except Exception:
                continue
