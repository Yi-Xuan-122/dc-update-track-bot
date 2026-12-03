from __future__ import annotations

import pytest

from src.config import MCPSettings, ToolSettings
from src.llm.types import ToolCall
from src.tools.models import ToolContext, ToolStatus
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
