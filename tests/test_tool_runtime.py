from __future__ import annotations

import asyncio

import pytest

from src.config import MCPSettings, ToolSettings
from src.llm.types import ImagePart, ToolCall
from src.tools.models import (
    Authority,
    Effect,
    ToolContext,
    ToolDefinition,
    ToolPolicy,
    ToolRunOutput,
    ToolSource,
    ToolStatus,
)
from src.tools.registry import ToolRegistration
from src.tools.runtime import ToolRuntime


@pytest.mark.asyncio
async def test_unregistered_tool_is_unavailable() -> None:
    runtime = ToolRuntime(ToolSettings(), MCPSettings())
    context = ToolContext(
        agent_id="a",
        user_id=1,
        guild_id=2,
        channel_id=3,
        trigger_message_id=4,
    )
    result = await runtime.execute(
        ToolCall(id="c1", name="missing", arguments={}), context
    )
    assert result.status is ToolStatus.UNAVAILABLE
    assert result.error_code == "tool_unregistered"


def _context() -> ToolContext:
    return ToolContext(
        agent_id="a",
        user_id=1,
        guild_id=2,
        channel_id=3,
        trigger_message_id=4,
        guild_permissions=frozenset({"manage_messages"}),
    )


def _register(
    runtime: ToolRuntime,
    handler,
    *,
    effect: Effect = Effect.READ_ONLY,
    authority: Authority = Authority.AGENT_AUTHORITY,
    name: str = "probe",
) -> None:
    runtime.registry.register(
        ToolRegistration(
            definition=ToolDefinition(
                name=name,
                description=name,
                input_schema={"type": "object"},
                source=ToolSource.LOCAL,
                internal_name=f"local:{name}",
            ),
            policy=ToolPolicy(
                authority=authority,
                effect=effect,
                required_permissions=("manage_messages",),
            ),
            handler=handler,
        )
    )


@pytest.mark.asyncio
async def test_cancellation_propagates() -> None:
    runtime = ToolRuntime(ToolSettings(), MCPSettings())

    async def handler(arguments, context):
        await asyncio.Event().wait()
        return ToolRunOutput(content="never")

    _register(runtime, handler)
    task = asyncio.create_task(
        runtime.execute(ToolCall(id="c1", name="probe", arguments={}), _context())
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_side_effect_exception_is_outcome_unknown() -> None:
    runtime = ToolRuntime(ToolSettings(), MCPSettings())

    async def handler(arguments, context):
        raise RuntimeError("sent maybe")

    _register(runtime, handler, effect=Effect.WRITE)
    result = await runtime.execute(
        ToolCall(id="c1", name="probe", arguments={}), _context()
    )
    assert result.status is ToolStatus.OUTCOME_UNKNOWN


@pytest.mark.asyncio
async def test_caller_authority_is_rechecked_at_execution() -> None:
    async def deny(context, policy):
        return False

    runtime = ToolRuntime(
        ToolSettings(), MCPSettings(), authorization_checker=deny
    )

    async def handler(arguments, context):
        return ToolRunOutput(content="should not run")

    _register(
        runtime,
        handler,
        authority=Authority.CALLER_AUTHORITY,
    )
    result = await runtime.execute(
        ToolCall(id="c1", name="probe", arguments={}), _context()
    )
    assert result.status is ToolStatus.ACCESS_DENIED


def test_snapshot_for_matches_visible_subset() -> None:
    runtime = ToolRuntime(ToolSettings(), MCPSettings())

    async def handler(arguments, context):
        return ToolRunOutput(content="ok")

    _register(runtime, handler, name="first")
    _register(runtime, handler, name="second")
    visible = runtime.visible(_context(), max_tools=1)
    snapshot = runtime.snapshot_for(visible)
    assert snapshot.names == frozenset({visible[0].name})
    assert all(name in snapshot.names for name, _ in snapshot.versions)


@pytest.mark.asyncio
async def test_tool_images_are_admitted_before_record() -> None:
    runtime = ToolRuntime(
        ToolSettings(), MCPSettings(), max_image_bytes=32
    )

    async def handler(arguments, context):
        return ToolRunOutput(
            content="ok",
            images=(ImagePart(data=b"not-an-image", mime_type="image/png"),),
        )

    _register(runtime, handler)
    result = await runtime.execute(
        ToolCall(id="c1", name="probe", arguments={}), _context()
    )
    assert result.status is ToolStatus.SUCCESS
    assert result.images == ()
    assert "images rejected" in result.content


@pytest.mark.asyncio
async def test_cancelled_side_effect_is_scoped_to_agent() -> None:
    runtime = ToolRuntime(ToolSettings(), MCPSettings())

    async def handler(arguments, context):
        await asyncio.Event().wait()
        return ToolRunOutput(content="never")

    _register(runtime, handler, effect=Effect.WRITE)
    context = _context()
    task = asyncio.create_task(
        runtime.execute(ToolCall(id="c1", name="probe", arguments={}), context)
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runtime.consume_cancelled_started("c1", "other-agent") is False
    assert runtime.consume_cancelled_started("c1", context.agent_id) is True
    assert runtime.consume_cancelled_started("c1", context.agent_id) is False
