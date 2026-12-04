"""结构化诊断字段的类型校验与最终输出回归测试。

只验证最终日志文本与 JSON，不通过检查 LogRecord 属性代替输出测试。
"""

from __future__ import annotations

import json
import logging

import pytest

from src.core.logging import JsonFormatter, TextFormatter


def make_record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="dcbot.test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Agent 已跳过不可用图片",
        args=(),
        exc_info=None,
    )
    record.event = "agent_media_skipped_summary"
    for key, value in extra.items():
        setattr(record, key, value)
    return record


@pytest.mark.parametrize("count", [0, 1, 3])
def test_text_formatter_outputs_budget_skipped(count: int) -> None:
    line = TextFormatter().format(make_record(budget_skipped=count))

    assert f"budget_skipped={count}" in line


@pytest.mark.parametrize("count", [0, 1, 3])
def test_json_formatter_keeps_integer_budget_skipped(count: int) -> None:
    payload = json.loads(
        JsonFormatter().format(make_record(budget_skipped=count))
    )

    assert payload["budget_skipped"] == count
    assert isinstance(payload["budget_skipped"], int)


@pytest.mark.parametrize("value", [True, False, "1", 1.5, None])
def test_illegal_budget_skipped_type_is_rejected(value: object) -> None:
    line = TextFormatter().format(make_record(budget_skipped=value))
    payload = json.loads(
        JsonFormatter().format(make_record(budget_skipped=value))
    )

    assert "budget_skipped" not in line
    assert "budget_skipped" not in payload


def test_text_and_json_formatters_agree_on_other_fields() -> None:
    record = make_record(
        budget_skipped=2,
        skipped_count=2,
        stage="agent_budget",
        reason="initial_total",
        used_bytes=10,
        limit=100,
        retryable=False,
    )
    line = TextFormatter().format(record)
    payload = json.loads(JsonFormatter().format(record))

    assert "skipped_count=2" in line
    assert "stage=agent_budget" in line
    assert payload["skipped_count"] == 2
    assert payload["stage"] == "agent_budget"
    assert payload["retryable"] is False
    assert payload["used_bytes"] == 10
    assert payload["limit"] == 100
