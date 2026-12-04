from __future__ import annotations

import json
import logging
from queue import Queue

from src.core.logging import (
    AggregationBuffer,
    JsonFormatter,
    RoutingHandler,
    TextFormatter,
    build_fingerprint,
)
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


def diagnostic_record() -> logging.LogRecord:
    record = logging.LogRecord(
        "module", logging.WARNING, __file__, 1, "failed", (), None
    )
    record.event = "demo_event"
    record.stage = "request_build"
    record.reason = "protected_body_field"
    record.field = "stream"
    record.http_status = 429
    record.retryable = True
    record.elapsed_ms = 12.5
    record.attempt = 2
    record.exception_type = "LLMConfigError"
    record.exception_chain = "LLMConfigError <- ValueError"
    record.error_summary = "Authorization: Bearer top-secret"
    record.response_text_length = 10
    record.json_line = 1
    record.json_column = 2
    record.json_position = 3
    record.private_value = "must-not-print"
    return record


def test_text_formatter_outputs_safe_diagnostic_fields() -> None:
    output = TextFormatter().format(diagnostic_record())

    for expected in (
        "stage=request_build",
        "reason=protected_body_field",
        "field=stream",
        "http_status=429",
        "retryable=True",
        "elapsed_ms=12.5",
        "attempt=2",
        "exception_type=LLMConfigError",
        "exception_chain=LLMConfigError <- ValueError",
        "response_text_length=10",
        "json_line=1",
    ):
        assert expected in output
    assert "top-secret" not in output
    assert "must-not-print" not in output


def test_json_formatter_outputs_typed_diagnostic_fields() -> None:
    payload = json.loads(JsonFormatter().format(diagnostic_record()))

    assert payload["stage"] == "request_build"
    assert payload["field"] == "stream"
    assert payload["http_status"] == 429
    assert payload["retryable"] is True
    assert payload["elapsed_ms"] == 12.5
    assert payload["attempt"] == 2
    assert payload["json_position"] == 3
    assert "private_value" not in payload
    assert "top-secret" not in payload["error_summary"]


def test_diagnostic_fields_reject_invalid_types_and_unsafe_names() -> None:
    record = diagnostic_record()
    record.reason = {"unexpected": "object"}
    record.field = "bad field!"
    record.attempt = "3"
    record.retryable = 1
    record.bytes = True

    payload = json.loads(JsonFormatter().format(record))

    assert "reason" not in payload
    assert "field" not in payload
    assert "attempt" not in payload
    assert "retryable" not in payload
    assert "bytes" not in payload


def test_http_status_accepts_legacy_status_alias() -> None:
    record = diagnostic_record()
    record.http_status = None
    record.status = 503

    payload = json.loads(JsonFormatter().format(record))

    assert payload["http_status"] == 503
    assert "status" not in payload


def test_diagnostic_text_is_bounded() -> None:
    record = diagnostic_record()
    record.model = "m" * 1000

    payload = json.loads(JsonFormatter().format(record))

    assert len(payload["model"]) <= 200

    assert safe_url("not a url") in ("", "***")
