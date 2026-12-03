from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from src.agent.models import AgentRequest, AgentState
from src.agent.service import AgentService
from src.config import AgentSettings
from src.llm.types import (
    FinishReason,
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
        usage=Usage(input_tokens=1),
        assistant=Message(role=Role.ASSISTANT, parts=(ToolCallPart(call),)),
    )


def text_response(text: str = "done") -> LLMResponse:
    return LLMResponse(
        text=text,
        tool_calls=(),
        finish_reason=FinishReason.COMPLETED,
        usage=Usage(output_tokens=2),
        assistant=Message(role=Role.ASSISTANT, parts=(TextPart(text),)),
    )


@pytest.mark.asyncio
async def test_native_tool_batch_uses_agent_concurrency() -> None:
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
    assert tools.max_active == 2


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
    assert result.usage.input_tokens == 1
    assert result.usage.output_tokens == 2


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
            custom_prompt_1="continue",
            custom_prompt_2="fix",
        ),
        context(),
    )
    assert result.state is AgentState.COMPLETED
    assert result.text == "done"
    assert result.tool_calls == 1
    assert tools.executed == ["echo"]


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
