# pyright: reportArgumentType=false
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from src.agent.models import AgentError, AgentRequest, AgentState
from src.agent.service import AgentService
from src.config import AgentSettings
from src.llm.media import MediaBlob
from src.llm.types import (
    FinishReason,
    ImagePart,
    LLMError,
    LLMResponse,
    Message,
    Role,
    TextPart,
    ToolCall,
    ToolCallPart,
    Usage,
)
from src.tools.models import (
    ToolContext,
    ToolDefinition,
    ToolResultRecord,
    ToolSnapshot,
    ToolSource,
    ToolStatus,
)


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = responses

    async def complete(self, request: Any, *, attempts: int | None = None) -> LLMResponse:
        return self.responses.pop(0)


class RecordingLLM(FakeLLM):
    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__(responses)
        self.requests: list[Any] = []

    async def complete(
        self, request: Any, *, attempts: int | None = None
    ) -> LLMResponse:
        self.requests.append(request)
        return await super().complete(request, attempts=attempts)


def only_text(message: Message) -> str:
    assert message.parts
    part = message.parts[0]
    assert isinstance(part, TextPart)
    return part.text


def text_messages(messages: tuple[Message, ...]) -> list[str]:
    return [
        only_text(message)
        for message in messages
        if len(message.parts) == 1 and isinstance(message.parts[0], TextPart)
    ]


class FakeTools:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.settings = SimpleNamespace(agent_concurrency=1)

    def snapshot(self, context: ToolContext) -> ToolSnapshot:
        return ToolSnapshot(
            versions=(("echo", "1"),), names=frozenset({"echo"})
        )

    def visible(self, context: ToolContext, max_tools: int):
        return (
            ToolDefinition(
                name="echo",
                description="echo",
                input_schema={"type": "object"},
                source=ToolSource.LOCAL,
                internal_name="local:echo",
            ),
        )

    async def execute(self, call, context, snapshot) -> ToolResultRecord:
        self.executed.append(call.name)
        return ToolResultRecord(
            call_id=call.id,
            name=call.name,
            status=ToolStatus.SUCCESS,
            content="ok",
        )


def context() -> ToolContext:
    return ToolContext(
        agent_id="",
        user_id=1,
        guild_id=2,
        channel_id=3,
        trigger_message_id=4,
    )


def tool_response(call_id: str = "c1") -> LLMResponse:
    call = ToolCall(id=call_id, name="echo", arguments={"text": "hi"})
    return LLMResponse(
        text="",
        tool_calls=(call,),
        finish_reason=FinishReason.TOOL_CALLS,
        usage=Usage(input_tokens=1, output_tokens=1),
        assistant=Message(role=Role.ASSISTANT, parts=(ToolCallPart(call),)),
    )


def text_response(text: str = "done") -> LLMResponse:
    return LLMResponse(
        text=text,
        tool_calls=(),
        finish_reason=FinishReason.COMPLETED,
        usage=Usage(input_tokens=1, output_tokens=2),
        assistant=Message(role=Role.ASSISTANT, parts=(TextPart(text),)),
    )


@pytest.mark.asyncio
async def test_native_tool_batch_is_serial_by_default() -> None:
    class ConcurrentTools(FakeTools):
        def __init__(self) -> None:
            super().__init__()
            self.settings = SimpleNamespace(agent_concurrency=2)
            self.active = 0
            self.max_active = 0

        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
            )

    calls = (
        ToolCall(id="c1", name="echo", arguments={"text": "a"}),
        ToolCall(id="c2", name="echo", arguments={"text": "b"}),
    )
    response = LLMResponse(
        text="",
        tool_calls=calls,
        finish_reason=FinishReason.TOOL_CALLS,
        usage=Usage(),
        assistant=Message(
            role=Role.ASSISTANT,
            parts=(ToolCallPart(calls[0]), ToolCallPart(calls[1])),
        ),
    )
    tools = ConcurrentTools()
    service = AgentService(
        FakeLLM([response, text_response()]),  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert result.tool_calls == 2
    assert tools.max_active == 1


@pytest.mark.asyncio
async def test_agent_rejects_images_over_total_budget() -> None:
    class ImageTools(FakeTools):
        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            self.executed.append(call.name)
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
                images=(
                    ImagePart(data=b"x" * 700, mime_type="image/png"),
                    ImagePart(data=b"y" * 700, mime_type="image/png"),
                ),
            )

    class ImageLLM(FakeLLM):
        media = SimpleNamespace(
            settings=SimpleNamespace(max_agent_bytes=1000)
        )

    service = AgentService(
        ImageLLM([tool_response(), text_response()]),
        ImageTools(),
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert len(result.tool_results[0].images) == 1
    assert "agent_budget" in result.tool_results[0].content


@pytest.mark.asyncio
async def test_native_tool_loop_completes() -> None:
    tools = FakeTools()
    service = AgentService(
        FakeLLM([tool_response(), text_response()]),  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert result.text == "done"
    assert result.rounds == 2
    assert result.tool_calls == 1
    assert tools.executed == ["echo"]
    assert result.usage.input_tokens == 2
    assert result.usage.output_tokens == 3


@pytest.mark.asyncio
async def test_native_safe_readonly_tools_may_run_concurrently() -> None:
    class SafeTools(FakeTools):
        def __init__(self) -> None:
            super().__init__()
            self.settings = SimpleNamespace(agent_concurrency=2)
            self.active = 0
            self.max_active = 0

        def can_parallel(self, name: str) -> bool:
            return True

        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
            )

    calls = (
        ToolCall(id="c1", name="echo", arguments={}),
        ToolCall(id="c2", name="echo", arguments={}),
    )
    response = LLMResponse(
        text="",
        tool_calls=calls,
        finish_reason=FinishReason.TOOL_CALLS,
        usage=Usage(),
        assistant=Message(
            role=Role.ASSISTANT,
            parts=(ToolCallPart(calls[0]), ToolCallPart(calls[1])),
        ),
    )
    tools = SafeTools()
    service = AgentService(
        FakeLLM([response, text_response()]),  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert tools.max_active == 2


@pytest.mark.asyncio
async def test_request_attempts_and_extra_retries_are_independent(
    monkeypatch,
) -> None:
    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("src.agent.service.asyncio.sleep", no_sleep)

    class FailingLLM(FakeLLM):
        def __init__(self) -> None:
            super().__init__([])
            self.attempt_values: list[int | None] = []

        async def complete(self, request: Any, *, attempts: int | None = None) -> LLMResponse:
            self.attempt_values.append(attempts)
            from src.llm.types import LLMError

            raise LLMError("temporary", retryable=True)

    llm = FailingLLM()
    service = AgentService(
        llm,  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(attempts=3, extra_retries=2, request_timeout=30.0),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="disabled",
        ),
        context(),
    )
    assert result.state is AgentState.FAILED
    assert llm.attempt_values == [1, 1, 1, 1, 1]


@pytest.mark.asyncio
async def test_total_deadline_covers_acquisition_wait() -> None:
    service = AgentService(
        FakeLLM([]),  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(
            max_global_agents=1,
            total_timeout=0.01,
            request_timeout=0.01,
        ),
    )
    await service._global.acquire()
    try:
        result = await service.run(
            AgentRequest(
                messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
                tool_mode="disabled",
            ),
            context(),
        )
        assert result.state is AgentState.TIMEOUT
        assert result.error_code == "agent_timeout"
    finally:
        service._global.release()


@pytest.mark.asyncio
async def test_custom_tool_loop_completes() -> None:
    tools = FakeTools()
    service = AgentService(
        FakeLLM(
            [
                LLMResponse(
                    text='<custom_tool_call>name="echo", "text"="hi"</custom_tool_call>',
                    tool_calls=(),
                    finish_reason=FinishReason.COMPLETED,
                    usage=Usage(),
                    assistant=Message(role=Role.ASSISTANT, parts=()),
                ),
                text_response(),
            ]
        ),  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="custom",
            prefix_prompt="continue",
            tool_retry_prefix_prompt="fix",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert result.text == "done"
    assert result.tool_calls == 1
    assert tools.executed == ["echo"]


@pytest.mark.asyncio
async def test_custom_prefix_positions_match_rename_baseline() -> None:
    """解析失败用 Retry Prefix，工具结果后用普通 Prefix。"""

    llm = RecordingLLM(
        [
            LLMResponse(
                text="<custom_tool_call>bad</custom_tool_call>",
                tool_calls=(),
                finish_reason=FinishReason.COMPLETED,
                usage=Usage(),
                assistant=Message(role=Role.ASSISTANT, parts=()),
            ),
            LLMResponse(
                text='<custom_tool_call>name="echo", "text"="hi"</custom_tool_call>',
                tool_calls=(),
                finish_reason=FinishReason.COMPLETED,
                usage=Usage(),
                assistant=Message(role=Role.ASSISTANT, parts=()),
            ),
            text_response(),
        ]
    )
    service = AgentService(
        llm, FakeTools(), AgentSettings(max_tool_rounds=4)  # type: ignore[arg-type]
    )
    result = await service.run(
        AgentRequest(
            messages=(
                Message(role=Role.USER, parts=(TextPart("go"),)),
                # Chat 在调用 Agent 前追加初始 Prefix，与 chat_src 一致。
                Message(
                    role=Role.ASSISTANT,
                    parts=(TextPart("ASSISTANT-PREFIX"),),
                ),
            ),
            tool_mode="custom",
            prefix_prompt="ASSISTANT-PREFIX",
            tool_retry_prefix_prompt="RETRY-PREFIX",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    # 解析失败与真实调用各计一次工具调用。
    assert result.tool_calls == 2

    first, second, third = (request.messages for request in llm.requests)
    assert first[-1].role is Role.ASSISTANT
    assert only_text(first[-1]) == "ASSISTANT-PREFIX"

    # 解析失败：先追加用户错误提示，再追加 Retry Prefix。
    assert second[-2].role is Role.USER
    assert second[-1].role is Role.ASSISTANT
    assert only_text(second[-1]) == "RETRY-PREFIX"
    assert text_messages(second).count("ASSISTANT-PREFIX") == 1

    # 工具结果：先追加用户结果，再追加普通 Prefix。
    assert third[-2].role is Role.USER
    assert third[-1].role is Role.ASSISTANT
    assert only_text(third[-1]) == "ASSISTANT-PREFIX"
    assert text_messages(third).count("RETRY-PREFIX") == 1


@pytest.mark.asyncio
async def test_custom_empty_prefix_is_not_appended() -> None:
    """空字符串 Prefix 不产生空的 assistant 消息。"""

    llm = RecordingLLM(
        [
            LLMResponse(
                text="<custom_tool_call>bad</custom_tool_call>",
                tool_calls=(),
                finish_reason=FinishReason.COMPLETED,
                usage=Usage(),
                assistant=Message(role=Role.ASSISTANT, parts=()),
            ),
            LLMResponse(
                text='<custom_tool_call>name="echo", "text"="hi"</custom_tool_call>',
                tool_calls=(),
                finish_reason=FinishReason.COMPLETED,
                usage=Usage(),
                assistant=Message(role=Role.ASSISTANT, parts=()),
            ),
            text_response(),
        ]
    )
    service = AgentService(
        llm, FakeTools(), AgentSettings(max_tool_rounds=4)  # type: ignore[arg-type]
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="custom",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED

    second = llm.requests[1].messages
    assert second[-1].role is Role.USER
    third = llm.requests[2].messages
    assert third[-1].role is Role.USER


@pytest.mark.asyncio
async def test_round_limit_is_reported() -> None:
    tools = FakeTools()
    service = AgentService(
        FakeLLM([tool_response("c1"), tool_response("c2")]),  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=1),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
            max_rounds=1,
        ),
        context(),
    )
    assert result.state is AgentState.LIMIT_REACHED
    assert result.error_code == "agent_round_limit"


@pytest.mark.asyncio
async def test_disabled_mode_rejects_tool_calls() -> None:
    tools = FakeTools()
    service = AgentService(
        FakeLLM([tool_response()]),  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="disabled",
        ),
        context(),
    )
    assert result.state is AgentState.FAILED
    assert result.error_code == "unexpected_native_tool_call"


async def test_continuation_required_preserves_native_turn() -> None:
    """Anthropic pause_turn 必须回传完整 native content 后再继续。"""

    class RecordingLLM(FakeLLM):
        def __init__(self, responses: list[LLMResponse]) -> None:
            super().__init__(responses)
            self.requests: list[Any] = []

        async def complete(
            self, request: Any, *, attempts: int | None = None
        ) -> LLMResponse:
            self.requests.append(request)
            return await super().complete(request, attempts=attempts)

    native = {"content": [{"type": "server_tool_use", "id": "srv-1"}]}
    continuation = LLMResponse(
        text="",
        tool_calls=(),
        finish_reason=FinishReason.CONTINUATION_REQUIRED,
        usage=Usage(),
        assistant=Message(role=Role.ASSISTANT, parts=(), native=native),
    )
    llm = RecordingLLM([continuation, text_response("done")])
    service = AgentService(
        llm,  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert result.rounds == 2
    assert llm.requests[1].messages[1].native == native


async def test_completed_tool_results_survive_deadline() -> None:
    """总时限在批次中途到达时，已完成的工具结果不得丢失。"""

    class SlowSecondTools(FakeTools):
        def is_read_only(self, name: str) -> bool:
            return True

        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            self.executed.append(call.name)
            if call.id == "c2":
                await asyncio.sleep(0.5)
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
            )

    calls = (
        ToolCall(id="c1", name="echo", arguments={}),
        ToolCall(id="c2", name="echo", arguments={}),
    )
    response = LLMResponse(
        text="",
        tool_calls=calls,
        finish_reason=FinishReason.TOOL_CALLS,
        usage=Usage(),
        assistant=Message(
            role=Role.ASSISTANT,
            parts=(ToolCallPart(calls[0]), ToolCallPart(calls[1])),
        ),
    )
    tools = SlowSecondTools()
    service = AgentService(
        FakeLLM([response]),  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(
            max_tool_rounds=4,
            total_timeout=0.1,
            request_timeout=1.0,
        ),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.TIMEOUT
    assert len(result.tool_results) == 2
    assert result.tool_results[0].status is ToolStatus.SUCCESS
    assert result.tool_results[1].status is ToolStatus.TIMEOUT


async def test_acquisition_wait_uses_total_deadline() -> None:
    """排队等待不能被单次模型请求超时提前截断。"""

    service = AgentService(
        FakeLLM([text_response()]),  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(
            max_global_agents=1,
            total_timeout=2.0,
            request_timeout=0.01,
        ),
    )
    await service._global.acquire()
    try:
        task = asyncio.create_task(
            service.run(
                AgentRequest(
                    messages=(
                        Message(role=Role.USER, parts=(TextPart("go"),)),
                    ),
                    tool_mode="disabled",
                ),
                context(),
            )
        )
        await asyncio.sleep(0.05)
    finally:
        service._global.release()
    result = await task
    assert result.state is AgentState.COMPLETED


async def test_incomplete_response_does_not_execute_tools() -> None:
    call = ToolCall(id="c1", name="echo", arguments={})
    response = LLMResponse(
        text="partial",
        tool_calls=(call,),
        finish_reason=FinishReason.MAX_TOKENS,
        usage=Usage(input_tokens=1, output_tokens=1),
        assistant=Message(role=Role.ASSISTANT, parts=(ToolCallPart(call),)),
    )
    tools = FakeTools()
    service = AgentService(
        FakeLLM([response]),  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.FAILED
    assert result.error_code == "blocked_or_truncated"
    assert tools.executed == []


async def test_global_extra_retry_budget_spans_rounds(monkeypatch) -> None:
    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("src.agent.service.asyncio.sleep", no_sleep)

    class SequenceLLM:
        def __init__(self, items: list[Any]) -> None:
            self.items = items
            self.calls = 0

        async def complete(
            self, request: Any, *, attempts: int | None = None
        ) -> LLMResponse:
            self.calls += 1
            item = self.items.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    from src.llm.types import LLMError

    llm = SequenceLLM(
        [
            tool_response("c1"),
            LLMError("temporary", retryable=True),
            LLMError("temporary", retryable=True),
            LLMError("temporary", retryable=True),
            tool_response("c2"),
            LLMError("temporary", retryable=True),
            LLMError("temporary", retryable=True),
            LLMError("temporary", retryable=True),
        ]
    )
    tools = FakeTools()
    service = AgentService(
        llm,  # type: ignore[arg-type]
        tools,  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4, extra_retries=1),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.FAILED
    assert llm.calls == 8
    assert tools.executed == ["echo", "echo"]


def test_usage_added_keeps_unknown_fields() -> None:
    first = Usage(input_tokens=1, output_tokens=None)
    second = Usage(input_tokens=2, output_tokens=3)
    total = first.added(second)
    assert total.input_tokens == 3
    assert total.output_tokens is None


@pytest.mark.asyncio
async def test_custom_mode_applies_total_image_budget() -> None:
    class ImageTools(FakeTools):
        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            self.executed.append(call.name)
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
                images=(
                    ImagePart(data=b"x" * 700, mime_type="image/png"),
                    ImagePart(data=b"y" * 700, mime_type="image/png"),
                ),
            )

    class ImageLLM(FakeLLM):
        media = SimpleNamespace(settings=SimpleNamespace(max_agent_bytes=1000))

        def __init__(self, responses: list[LLMResponse]) -> None:
            super().__init__(responses)
            self.requests: list[Any] = []

        async def complete(
            self, request: Any, *, attempts: int | None = None
        ) -> LLMResponse:
            self.requests.append(request)
            return await super().complete(request, attempts=attempts)

    llm = ImageLLM(
        [
            LLMResponse(
                text='<custom_tool_call>name="echo", "text"="hi"</custom_tool_call>',
                tool_calls=(),
                finish_reason=FinishReason.COMPLETED,
                usage=Usage(),
                assistant=Message(role=Role.ASSISTANT, parts=()),
            ),
            text_response(),
        ]
    )
    service = AgentService(
        llm,
        ImageTools(),  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="custom",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert len(result.tool_results[0].images) == 1
    assert "agent_budget" in result.tool_results[0].content

    # Custom 结果中的已准入图片必须进入下一轮模型上下文。
    final_request = llm.requests[-1]
    image_parts = [
        part
        for message in final_request.messages
        for part in message.parts
        if isinstance(part, ImagePart)
    ]
    assert len(image_parts) == 1
    assert image_parts[0].data == b"x" * 700


@pytest.mark.asyncio
async def test_initial_context_images_consume_agent_budget() -> None:
    class ImageTools(FakeTools):
        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            self.executed.append(call.name)
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
                images=(ImagePart(data=b"x" * 700, mime_type="image/png"),),
            )

    class ImageLLM(FakeLLM):
        media = SimpleNamespace(settings=SimpleNamespace(max_agent_bytes=1000))

    service = AgentService(
        ImageLLM([tool_response(), text_response()]),
        ImageTools(),  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(
                Message(
                    role=Role.USER,
                    parts=(
                        TextPart("go"),
                        ImagePart(data=b"h" * 700, mime_type="image/png"),
                    ),
                ),
            ),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert result.tool_results[0].images == ()
    assert "agent_budget" in result.tool_results[0].content


@pytest.mark.asyncio
async def test_agent_cancellation_propagates_and_is_counted() -> None:
    class BlockingLLM:
        async def complete(self, request: Any, *, attempts: int | None = None):
            await asyncio.Event().wait()

    service = AgentService(
        BlockingLLM(),  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(),
    )
    task = asyncio.create_task(
        service.run(
            AgentRequest(
                messages=(Message(role=Role.USER, parts=(TextPart("go"),)),)
            ),
            context(),
        )
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service.cancelled == 1


def test_result_rejects_invalid_transition() -> None:
    service = AgentService(
        FakeLLM([]),  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(),
    )
    with pytest.raises(AgentError) as exc_info:
        service._result(
            AgentState.PREPARING,
            AgentState.COMPLETED,
            usage=Usage(),
            rounds=0,
            calls=0,
            records=[],
        )
    assert exc_info.value.code == "invalid_agent_state"


@pytest.mark.asyncio
async def test_custom_mode_enters_tool_execution_before_handler(
    monkeypatch,
) -> None:
    import src.agent.service as agent_service

    transitions: list[tuple[AgentState, AgentState]] = []
    original = agent_service._advance

    def recording(current: AgentState, target: AgentState) -> AgentState:
        transitions.append((current, target))
        return original(current, target)

    monkeypatch.setattr(agent_service, "_advance", recording)

    class RecordingTools(FakeTools):
        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            assert transitions[-1] == (
                AgentState.TOOL_VALIDATION,
                AgentState.TOOL_EXECUTION,
            )
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
            )

    service = AgentService(
        FakeLLM(
            [
                LLMResponse(
                    text='<custom_tool_call>name="echo", "text"="hi"</custom_tool_call>',
                    tool_calls=(),
                    finish_reason=FinishReason.COMPLETED,
                    usage=Usage(),
                    assistant=Message(role=Role.ASSISTANT, parts=()),
                ),
                text_response(),
            ]
        ),
        RecordingTools(),  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="custom",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED


@pytest.mark.asyncio
async def test_initial_url_images_are_resolved_for_budget() -> None:
    class FakeMedia:
        settings = SimpleNamespace(max_agent_bytes=1000)

        async def fetch(self, url: str) -> MediaBlob:
            return MediaBlob(
                data=b"h" * 700,
                mime_type="image/png",
                source_url=url,
            )

    class ImageTools(FakeTools):
        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            self.executed.append(call.name)
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
                images=(ImagePart(data=b"x" * 700, mime_type="image/png"),),
            )

    class ImageLLM(FakeLLM):
        media = FakeMedia()

    service = AgentService(
        ImageLLM([tool_response(), text_response()]),
        ImageTools(),  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(
                Message(
                    role=Role.USER,
                    parts=(
                        TextPart("go"),
                        ImagePart(url="https://example.com/a.png"),
                    ),
                ),
            ),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert result.tool_results[0].images == ()
    assert "agent_budget" in result.tool_results[0].content


@pytest.mark.asyncio
async def test_concurrent_tool_results_are_admitted_as_completed(
    monkeypatch,
) -> None:
    worker_tasks: list[asyncio.Task | None] = []
    original_admit = AgentService._admit_batch_images

    def spy(self, existing, batch, base_bytes=0):
        worker_tasks.append(asyncio.current_task())
        return original_admit(self, existing, batch, base_bytes)

    monkeypatch.setattr(AgentService, "_admit_batch_images", spy)

    class ConcurrentImageTools(FakeTools):
        def __init__(self) -> None:
            super().__init__()
            self.settings = SimpleNamespace(agent_concurrency=2)

        def can_parallel(self, name: str) -> bool:
            return True

        async def execute(self, call, context, snapshot) -> ToolResultRecord:
            await asyncio.sleep(0.01)
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=ToolStatus.SUCCESS,
                content="ok",
                images=(ImagePart(data=b"x" * 700, mime_type="image/png"),),
            )

    class ImageLLM(FakeLLM):
        media = SimpleNamespace(settings=SimpleNamespace(max_agent_bytes=1000))

    calls = (
        ToolCall(id="c1", name="echo", arguments={}),
        ToolCall(id="c2", name="echo", arguments={}),
    )
    response = LLMResponse(
        text="",
        tool_calls=calls,
        finish_reason=FinishReason.TOOL_CALLS,
        usage=Usage(),
        assistant=Message(
            role=Role.ASSISTANT,
            parts=(ToolCallPart(calls[0]), ToolCallPart(calls[1])),
        ),
    )
    service = AgentService(
        ImageLLM([response, text_response()]),
        ConcurrentImageTools(),  # type: ignore[arg-type]
        AgentSettings(max_tool_rounds=4),
    )
    result = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),),
            tool_mode="native",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert len(result.tool_results) == 2
    assert sum(len(record.images) for record in result.tool_results) == 1
    assert any(
        "agent_budget" in record.content for record in result.tool_results
    )
    # 准入必须在并发工作协程内完成，而不是等 Task 返回后在主管道处理。
    assert worker_tasks
    assert all(task is not asyncio.current_task() for task in worker_tasks)


@pytest.mark.asyncio
async def test_user_limit_returns_structured_failure() -> None:
    class BlockingLLM:
        async def complete(self, request: Any, *, attempts: int | None = None):
            await asyncio.Event().wait()

    service = AgentService(
        BlockingLLM(),  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(max_user_agents=1),
    )
    first = asyncio.create_task(
        service.run(
            AgentRequest(
                messages=(Message(role=Role.USER, parts=(TextPart("go"),)),)
            ),
            context(),
        )
    )
    await asyncio.sleep(0.01)
    second = await service.run(
        AgentRequest(
            messages=(Message(role=Role.USER, parts=(TextPart("go"),)),)
        ),
        context(),
    )
    assert second.state is AgentState.FAILED
    assert second.error_code == "agent_user_limit"
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first


@pytest.mark.asyncio
async def test_cancelled_acquire_releases_global_semaphore() -> None:
    service = AgentService(
        FakeLLM([]),  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(max_global_agents=1),
    )
    await service._lock.acquire()
    task = asyncio.create_task(
        service._acquire(1, time.monotonic() + 10)
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    service._lock.release()
    assert service._global._value == 1
    assert service._users == {}
    await service._global.acquire()
    service._global.release()


@pytest.mark.asyncio
async def test_failed_only_optional_image_rejects_empty_input() -> None:
    class FailingMedia:
        settings = SimpleNamespace(max_agent_bytes=1000)

        async def fetch(self, url: str) -> MediaBlob:
            raise LLMError(
                "图片超过单图大小上限",
                category="media",
                stage="size_limit",
                reason="single_image",
            )

    class ImageLLM(RecordingLLM):
        media = FailingMedia()

    llm = ImageLLM([text_response()])
    service = AgentService(
        llm,  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(),
    )
    result = await service.run(
        AgentRequest(
            messages=(
                Message(
                    role=Role.USER,
                    parts=(ImagePart(url="https://example.com/a.png"),),
                ),
            ),
            system="system prompt",
            prefix_prompt="prefix",
            optional_images=True,
        ),
        context(),
    )

    assert result.state is AgentState.FAILED
    assert result.error_code == "empty_input"
    assert llm.requests == []


@pytest.mark.asyncio
async def test_failed_optional_image_keeps_user_text() -> None:
    class FailingMedia:
        settings = SimpleNamespace(max_agent_bytes=1000)

        async def fetch(self, url: str) -> MediaBlob:
            raise LLMError(
                "图片超过单图大小上限",
                category="media",
                stage="size_limit",
                reason="single_image",
            )

    class ImageLLM(RecordingLLM):
        media = FailingMedia()

    llm = ImageLLM([text_response()])
    service = AgentService(
        llm,  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(),
    )
    result = await service.run(
        AgentRequest(
            messages=(
                Message(
                    role=Role.USER,
                    parts=(
                        TextPart("请描述这张图"),
                        ImagePart(url="https://example.com/a.png"),
                    ),
                ),
            ),
            optional_images=True,
        ),
        context(),
    )

    assert result.state is AgentState.COMPLETED
    parts = llm.requests[0].messages[-1].parts
    assert any(
        isinstance(part, TextPart) and part.text == "请描述这张图"
        for part in parts
    )
    assert any(
        isinstance(part, TextPart) and part.text.startswith("[图片不可用：")
        for part in parts
    )


@pytest.mark.asyncio
async def test_partial_optional_image_failure_keeps_valid_image() -> None:
    class PartialMedia:
        settings = SimpleNamespace(max_agent_bytes=1000)

        async def fetch(self, url: str) -> MediaBlob:
            if url.endswith("bad.png"):
                raise LLMError(
                    "图片超过单图大小上限",
                    category="media",
                    stage="size_limit",
                    reason="single_image",
                )
            return MediaBlob(
                data=b"valid-image-bytes",
                mime_type="image/png",
                source_url=url,
            )

    class ImageLLM(RecordingLLM):
        media = PartialMedia()

    llm = ImageLLM([text_response()])
    service = AgentService(
        llm,  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(),
    )
    result = await service.run(
        AgentRequest(
            messages=(
                Message(
                    role=Role.USER,
                    parts=(
                        ImagePart(url="https://example.com/bad.png"),
                        ImagePart(url="https://example.com/good.png"),
                    ),
                ),
            ),
            optional_images=True,
        ),
        context(),
    )

    assert result.state is AgentState.COMPLETED
    parts = llm.requests[0].messages[-1].parts
    assert len([part for part in parts if isinstance(part, ImagePart)]) == 1
    assert any(
        isinstance(part, TextPart) and part.text.startswith("[图片不可用：")
        for part in parts
    )
