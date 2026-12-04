"""Chat 展示链路的思考标签回归测试。

测试走真实的 ``LLM_Chat.on_message`` → ``AgentService`` → ``_send_reply``
路径，断言 Discord 收到的正文不再包含思考内容或控制字符。
"""

from __future__ import annotations

import datetime
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from src.agent.service import AgentService
from src.chat.chat_src import LLM_Chat
from src.config import AgentSettings
from src.llm.types import (
    FinishReason,
    LLMResponse,
    Message,
    Role,
    TextPart,
    Usage,
)
from src.tools.models import ToolDefinition

UTC = datetime.timezone.utc
EMPTY_DISPLAY = "*(Thinking... or Empty Response)*"


class _FakeLLM:
    def __init__(self, text: str) -> None:
        self.responses = [
            LLMResponse(
                text=text,
                tool_calls=(),
                finish_reason=FinishReason.COMPLETED,
                usage=Usage(),
                assistant=Message(role=Role.ASSISTANT, parts=(TextPart(text),)),
            )
        ]
        self.requests: list[Any] = []

    async def complete(
        self, request: Any, *, attempts: int | None = None
    ) -> LLMResponse:
        self.requests.append(request)
        return self.responses.pop(0)


class _Tools:
    """Chat 与 Agent 共用的最小工具运行时替身。"""

    def __init__(self) -> None:
        self.settings = SimpleNamespace(agent_concurrency=1)

    def is_user_blacklisted(self, user_id: int) -> bool:
        return False

    def visible(self, context: Any, limit: int) -> tuple[ToolDefinition, ...]:
        return ()

    def custom_tools_prompt(self, context: Any, limit: int, visible: Any) -> str:
        return ""


class _Typing:
    async def __aenter__(self) -> "_Typing":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Channel:
    id = 3
    parent_id = None

    def typing(self) -> _Typing:
        return _Typing()


class _History:
    async def fetch(self, request: Any) -> list[Any]:
        return []


class _BotUser:
    id = 999


def _chat_cog(text: str, mode: str) -> tuple[Any, Any]:
    bot_user = _BotUser()
    tools = _Tools()
    cog = LLM_Chat.__new__(LLM_Chat)
    cog.bot = SimpleNamespace(user=bot_user, tools=tools, history=_History())
    cog.config = SimpleNamespace(  # type: ignore[assignment]
        bot=SimpleNamespace(admin_ids=frozenset({1})),
        llm=SimpleNamespace(
            tool_call_mode=mode,
            stream=False,
            allow_channels=frozenset({3}),
        ),
        chat=SimpleNamespace(
            max_tool_rounds=2, history_limit=10, history_timeout=1.0
        ),
        agent=SimpleNamespace(max_tool_calls=2, max_visible_tools=4),
    )
    cog.tools = tools
    cog.system_prompt = "system"
    cog.prefix_prompt = "<think>"
    cog.tool_retry_prefix_prompt = ""
    llm = _FakeLLM(text)
    cog.llm = llm  # type: ignore[assignment]
    cog.agent = AgentService(llm, tools, AgentSettings())  # type: ignore[arg-type]
    cog.log = logging.getLogger("tests.chat.thinking")
    return cog, _message(bot_user)


def _message(bot_user: _BotUser) -> Any:
    message = SimpleNamespace(
        id=4,
        content="你好",
        author=SimpleNamespace(id=7, display_name="user7", bot=False),
        created_at=datetime.datetime(2025, 1, 1, tzinfo=UTC),
        reference=None,
        attachments=[],
        embeds=[],
        snapshots=[],
        mentions=[bot_user],
        channel=_Channel(),
        guild=SimpleNamespace(id=1),
        replies=[],
        reactions=[],
    )

    async def reply(text: str, **kwargs: Any) -> None:
        message.replies.append((text, kwargs))

    async def add_reaction(emoji: str) -> None:
        message.reactions.append(emoji)

    message.reply = reply
    message.add_reaction = add_reaction
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "text", "expected"),
    [
        ("disabled", "思考内容</think>对外正文", "对外正文"),
        (
            "custom",
            "思考内容</thinking>对外正文<||reply_end||>续写内容",
            "对外正文",
        ),
        (
            "custom",
            "第一行思考\n第二行思考</thinking>\n\n正文第一行\n正文第二行",
            "正文第一行\n正文第二行",
        ),
        ("disabled", "只有思考</thinking>", EMPTY_DISPLAY),
    ],
)
async def test_on_message_strips_thinking(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    text: str,
    expected: str,
) -> None:
    monkeypatch.setattr(
        "src.chat.chat_aux.get_config",
        lambda: SimpleNamespace(
            chat=SimpleNamespace(image_view=True),
            summary=SimpleNamespace(utc_zone=0),
        ),
    )
    cog, message = _chat_cog(text, mode)

    await cog.on_message(message)

    assert message.replies
    assert message.replies[0][0].startswith(expected)
    assert message.reactions == []
