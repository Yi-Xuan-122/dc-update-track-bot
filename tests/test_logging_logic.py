from __future__ import annotations

import logging
from queue import Queue

from src.core.logging import AggregationBuffer, RoutingHandler, build_fingerprint
from src.core.redaction import redact, safe_url


def make_record(
    message: str = "message",
    level: int = logging.ERROR,
    name: str = "module",
    event_code: str = "event",
    error_code: str = "error",
    scope_id: str = "scope",
) -> logging.LogRecord:
    record = logging.LogRecord(name, level, __file__, 1, message, (), None)
    record.event_code = event_code
    record.error_code = error_code
    record.scope_id = scope_id
    return record


def test_fingerprint_is_stable() -> None:
    first = make_record()
    second = make_record(message="different")
    assert build_fingerprint(first) == build_fingerprint(second)


def test_fingerprint_changes_with_scope() -> None:
    first = make_record(scope_id="a")
    second = make_record(scope_id="b")
    assert build_fingerprint(first) != build_fingerprint(second)


def test_fingerprint_uses_event_field() -> None:
    first = make_record()
    second = make_record()
    first.event = "db_timeout"
    second.event = "mcp_timeout"
    assert build_fingerprint(first) != build_fingerprint(second)


def test_aggregation_period_boundary_keeps_suppressed_counts() -> None:
    clock = [0.0]
    buffer = AggregationBuffer(
        max_keys=4, interval=60.0, clock=lambda: clock[0]
    )
    assert buffer.should_emit("a") is True
    clock[0] = 1.0
    assert buffer.should_emit("a") is False
    clock[0] = 60.0
    # 新错误先于后台 drain 到达，不能清空上一周期计数。
    assert buffer.should_emit("a") is True
    due = buffer.drain_due(61.0)
    assert due[0]["suppressed"] == 1
    assert due[0]["count"] == 3


def test_aggregation_first_emits_then_suppresses() -> None:
    clock = [0.0]
    buffer = AggregationBuffer(max_keys=2, interval=60.0, clock=lambda: clock[0])
    assert buffer.should_emit("a") is True
    assert buffer.should_emit("a") is False
    assert buffer.should_emit("a") is False
    due = buffer.drain_due(60.0)
    assert due[0]["suppressed"] == 2
    assert due[0]["count"] == 3
    # 汇总后 emitted_at 更新到当前周期；下一个周期才再次放行。
    clock[0] = 121.0
    assert buffer.should_emit("a") is True


def test_aggregation_ttl_removes_entries() -> None:
    clock = [0.0]
    buffer = AggregationBuffer(
        max_keys=2, interval=60.0, ttl=10.0, clock=lambda: clock[0]
    )
    assert buffer.should_emit("a") is True
    assert buffer.should_emit("a") is False
    clock[0] = 100.0
    assert buffer.drain_due(100.0) == []
    assert buffer.should_emit("a") is True


def test_aggregation_overflow_is_counted() -> None:
    clock = [0.0]
    buffer = AggregationBuffer(max_keys=1, interval=60.0, clock=lambda: clock[0])
    assert buffer.should_emit("a") is True
    assert buffer.should_emit("b") is True
    assert buffer.overflow == 1


def test_routing_handler_drops_when_normal_queue_full() -> None:
    handler = RoutingHandler(Queue(maxsize=1), Queue(maxsize=1))
    handler.emit(make_record(level=logging.INFO))
    handler.emit(make_record(level=logging.INFO))
    snapshot = handler.snapshot()
    assert snapshot["dropped"] == 1
    assert snapshot["normal_pending"] == 1


def test_routing_handler_critical_uses_separate_queue() -> None:
    handler = RoutingHandler(Queue(maxsize=1), Queue(maxsize=1))
    handler.emit(make_record(level=logging.INFO))
    handler.emit(make_record(level=logging.ERROR))
    snapshot = handler.snapshot()
    assert snapshot["normal_pending"] == 1
    assert snapshot["critical_pending"] == 1


def test_redact_removes_credentials() -> None:
    text = "Authorization: secret-value"
    result = redact(text)
    assert "secret-value" not in result
    assert "***" in result


def test_redact_removes_base64_payload() -> None:
    result = redact("data:image/png;base64,AAAA")
    assert result == "data:***"


def test_redact_is_bounded() -> None:
    result = redact("a" * 100, max_length=20)
    assert len(result) <= 40
    assert result.endswith("...(truncated)")


def test_safe_url_removes_userinfo_and_query() -> None:
    result = safe_url("https://user:password@example.com/path?token=1#frag")
    assert result == "https://example.com/path"


def test_safe_url_rejects_invalid_input() -> None:
    assert safe_url("not a url") in ("", "***")
