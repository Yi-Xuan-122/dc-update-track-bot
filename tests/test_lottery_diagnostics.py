# pyright: reportAttributeAccessIssue=false, reportArgumentType=false
"""Lottery 题目生成诊断与请求隔离测试。"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from src.lottery.models import LotteryConfigError
from src.lottery.service import (
    QUIZ_GENERATION_SYSTEM_PROMPT,
    QUIZ_GENERATION_USER_PROMPT,
    LotteryService,
    build_quiz_generation_request,
)
from src.llm.types import (
    FinishReason,
    LLMAuthError,
    LLMConfigError,
    LLMError,
    LLMRequest,
    LLMResponse,
    Role,
    Usage,
    assistant_message,
)

SECRET = "TOP_SECRET_LOTTERY"


class FakeLLM:
    def __init__(
        self,
        *,
        exc: BaseException | None = None,
        result: LLMResponse | None = None,
        close_exc: BaseException | None = None,
    ) -> None:
        self.exc = exc
        self.result = result
        self.close_exc = close_exc
        self.requests: list[LLMRequest] = []
        self.closed = 0
        self.settings = SimpleNamespace(format="openai", model="test-model")
        self.provider = SimpleNamespace(
            format_name="openai", model="test-model"
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        assert self.result is not None
        return self.result

    async def close(self) -> None:
        self.closed += 1
        if self.close_exc is not None:
            raise self.close_exc


def make_response(
    text: str, finish: FinishReason = FinishReason.COMPLETED
) -> LLMResponse:
    return LLMResponse(
        text=text,
        tool_calls=(),
        finish_reason=finish,
        usage=Usage(),
        assistant=assistant_message(text),
        native={},
    )


def make_service(llm: Any) -> LotteryService:
    return LotteryService(
        object(),  # type: ignore[arg-type]
        lambda: SimpleNamespace(),
        llm_service_factory=lambda: llm,
    )


def failure_record(caplog: pytest.LogCaptureFixture):
    matches = [
        item
        for item in caplog.records
        if getattr(item, "event", None) == "lottery_quiz_generation_failed"
    ]
    assert matches
    return matches[-1]


async def run_failure(
    caplog: pytest.LogCaptureFixture,
    llm: FakeLLM,
) -> None:
    service = make_service(llm)
    with caplog.at_level(logging.INFO, logger="src.lottery.service"):
        with pytest.raises(Exception):
            await service.generate_quiz_question()


def assert_no_secret(
    caplog: pytest.LogCaptureFixture, record: logging.LogRecord
) -> None:
    assert SECRET not in caplog.text
    assert SECRET not in str(record.__dict__)


@pytest.mark.asyncio
async def test_lottery_http_400_reports_upstream_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = FakeLLM(exc=LLMError(f"upstream {SECRET}", status=400, retryable=False))
    await run_failure(caplog, llm)
    record = failure_record(caplog)
    assert record.stage == "upstream_response"
    assert record.http_status == 400
    assert record.error_code == "protocol"
    assert record.retryable is False
    assert llm.closed == 1
    assert_no_secret(caplog, record)


@pytest.mark.asyncio
async def test_lottery_auth_failure_reports_upstream_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = FakeLLM(exc=LLMAuthError(f"auth {SECRET}", status=401))
    await run_failure(caplog, llm)
    record = failure_record(caplog)
    assert record.stage == "upstream_response"
    assert record.http_status == 401
    assert record.error_code == "auth"
    assert_no_secret(caplog, record)


@pytest.mark.asyncio
async def test_lottery_empty_body_reports_json_extract(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = FakeLLM(result=make_response(""))
    await run_failure(caplog, llm)
    record = failure_record(caplog)
    assert record.stage == "json_extract"
    assert record.reason == "empty_body"
    assert record.response_text_length == 0


@pytest.mark.asyncio
async def test_lottery_finish_reason_reports_stage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = json.dumps(
        {"question": "q", "options": ["A", "B", "C", "D"], "answer": "A"}
    )
    llm = FakeLLM(result=make_response(text, FinishReason.MAX_TOKENS))
    await run_failure(caplog, llm)
    record = failure_record(caplog)
    assert record.stage == "finish_reason"
    assert record.finish_reason == "MAX_TOKENS"
    assert record.response_text_length == len(text)


@pytest.mark.asyncio
async def test_lottery_json_decode_reports_position(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = FakeLLM(result=make_response(f'{{"question": "{SECRET}",}}'))
    await run_failure(caplog, llm)
    record = failure_record(caplog)
    assert record.stage == "json_decode"
    assert record.reason == "json_decode"
    assert record.json_line == 1
    assert record.json_column > 0
    assert record.json_position > 0
    assert_no_secret(caplog, record)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (
            {"question": "", "options": ["A", "B", "C", "D"], "answer": "A"},
            "question_empty",
        ),
        (
            {"question": "q" * 1001, "options": ["A", "B", "C", "D"], "answer": "A"},
            "question_too_long",
        ),
        (
            {"question": "q", "options": ["A", "B", "C"], "answer": "A"},
            "options_count",
        ),
        (
            {"question": "q", "options": ["A", "B", "C", 1], "answer": "A"},
            "options_type",
        ),
        (
            {"question": "q", "options": ["A", "B", "C", ""], "answer": "A"},
            "options_empty",
        ),
        (
            {"question": "q", "options": ["A", "A", "C", "D"], "answer": "A"},
            "options_duplicate",
        ),
        (
            {"question": "q", "options": ["A" * 101, "B", "C", "D"], "answer": "A"},
            "options_too_long",
        ),
        (
            {"question": "q", "options": ["A", "B", "C", "D"], "answer": "E"},
            "answer_not_in_options",
        ),
    ],
)
async def test_lottery_payload_validation_reports_reason(
    caplog: pytest.LogCaptureFixture,
    payload: dict[str, Any],
    reason: str,
) -> None:
    llm = FakeLLM(result=make_response(json.dumps(payload, ensure_ascii=False)))
    await run_failure(caplog, llm)
    record = failure_record(caplog)
    assert record.stage == "payload_validation"
    assert record.reason == reason


@pytest.mark.asyncio
async def test_lottery_normal_generation_and_request_isolation() -> None:
    payload = {"question": "1+1?", "options": ["1", "2", "3", "4"], "answer": "2"}
    llm = FakeLLM(result=make_response(json.dumps(payload, ensure_ascii=False)))
    service = make_service(llm)

    result = await service.generate_quiz_question()

    assert result == payload
    assert len(llm.requests) == 1
    request = llm.requests[0]
    assert request == build_quiz_generation_request()
    assert request.system == QUIZ_GENERATION_SYSTEM_PROMPT
    assert len(request.messages) == 1
    message = request.messages[0]
    assert message.role is Role.USER
    assert message.text() == QUIZ_GENERATION_USER_PROMPT
    assert message.images() == ()
    assert request.tools == ()
    assert request.stream is False
    assert request.stop_sequences == ()
    assert request.extra_body == {}
    assert request.extra_headers == {}
    assert llm.closed == 1


@pytest.mark.asyncio
async def test_lottery_service_init_failure_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def factory() -> FakeLLM:
        raise RuntimeError(f"init {SECRET}")

    service = LotteryService(
        object(),  # type: ignore[arg-type]
        lambda: SimpleNamespace(),
        llm_service_factory=factory,
    )
    with caplog.at_level(logging.INFO, logger="src.lottery.service"):
        with pytest.raises(RuntimeError):
            await service.generate_quiz_question()

    record = failure_record(caplog)
    assert record.stage == "llm_service_init"
    assert record.exception_type == "RuntimeError"
    assert_no_secret(caplog, record)


@pytest.mark.asyncio
async def test_lottery_close_failure_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = {"question": "q", "options": ["A", "B", "C", "D"], "answer": "A"}
    llm = FakeLLM(
        result=make_response(json.dumps(payload)),
        close_exc=RuntimeError(f"close {SECRET}"),
    )
    service = make_service(llm)
    with caplog.at_level(logging.INFO, logger="src.lottery.service"):
        with pytest.raises(RuntimeError):
            await service.generate_quiz_question()

    record = failure_record(caplog)
    assert record.stage == "service_close"
    assert record.attempt == 1
    assert_no_secret(caplog, record)


@pytest.mark.asyncio
async def test_lottery_request_build_error_reports_request_build(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = FakeLLM(exc=LLMConfigError(f"build {SECRET}"))
    await run_failure(caplog, llm)
    record = failure_record(caplog)
    assert record.stage == "request_build"
    assert record.error_code == "config"
    # 确定性配置错误立即停止，不进行无意义重试。
    assert record.attempt == 1

@pytest.mark.asyncio
async def test_lottery_request_build_failure_closes_service(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = FakeLLM(result=make_response("{}"))
    service = make_service(llm)

    def fail_build() -> LLMRequest:
        raise RuntimeError(f"build {SECRET}")

    monkeypatch.setattr(
        "src.lottery.service.build_quiz_generation_request", fail_build
    )
    with caplog.at_level(logging.INFO, logger="src.lottery.service"):
        with pytest.raises(RuntimeError):
            await service.generate_quiz_question()

    assert llm.closed == 1
    record = failure_record(caplog)
    assert record.stage == "request_build"
    assert_no_secret(caplog, record)


@pytest.mark.asyncio
async def test_lottery_close_failure_keeps_original_business_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = FakeLLM(
        exc=RuntimeError(f"business {SECRET}"),
        close_exc=RuntimeError(f"close {SECRET}"),
    )
    service = make_service(llm)

    with caplog.at_level(logging.INFO, logger="src.lottery.service"):
        with pytest.raises(LotteryConfigError) as info:
            await service.generate_quiz_question()

    assert isinstance(info.value.__cause__, RuntimeError)
    assert "business" in str(info.value.__cause__)
    assert llm.closed == 1
    close_records = [
        record
        for record in caplog.records
        if getattr(record, "stage", None) == "service_close"
    ]
    assert close_records
    assert all(SECRET not in str(record.__dict__) for record in close_records)


@pytest.mark.asyncio
async def test_lottery_payload_error_keeps_generation_retries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = {"question": "", "options": ["A", "B", "C", "D"], "answer": "A"}
    llm = FakeLLM(result=make_response(json.dumps(payload)))

    await run_failure(caplog, llm)

    # 模型输出结构不符合格式时，重新生成仍是合理行为。
    assert len(llm.requests) == 3


@pytest.mark.asyncio
async def test_lottery_cancel_still_closes_service() -> None:
    class BlockingLLM(FakeLLM):
        async def complete(self, request: LLMRequest) -> LLMResponse:
            self.requests.append(request)
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    llm = BlockingLLM()
    service = make_service(llm)
    task = asyncio.create_task(service.generate_quiz_question())
    await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert llm.closed == 1

    assert llm.closed == 1

@pytest.mark.asyncio
async def test_lottery_memory_error_stops_retry_and_propagates(
    caplog: pytest.LogCaptureFixture,
) -> None:
    llm = FakeLLM(exc=MemoryError("allocation failed"))
    service = make_service(llm)

    with caplog.at_level(logging.INFO, logger="src.lottery.service"):
        with pytest.raises(MemoryError):
            await service.generate_quiz_question()

    # 内存不足不得被当作普通生成失败：不重试、不包装、仍需关闭服务。
    assert len(llm.requests) == 1
    assert llm.closed == 1
    assert not [
        record
        for record in caplog.records
        if getattr(record, "event", None)
        == "lottery_quiz_generation_failed"
    ]


@pytest.mark.asyncio
async def test_lottery_close_memory_error_is_propagated() -> None:
    payload = {
        "question": "q",
        "options": ["A", "B", "C", "D"],
        "answer": "A",
    }
    llm = FakeLLM(
        result=make_response(json.dumps(payload)),
        close_exc=MemoryError("close failed"),
    )
    service = make_service(llm)

    with pytest.raises(MemoryError):
        await service.generate_quiz_question()

    assert llm.closed == 1

