"""真实 Chat 请求构建链路的输入来源回归测试。

覆盖 Discord Message → ChatHistoryTemplate → chat_prompt_callback →
AgentRequest → Media 解析 → 是否调用 LLM 的完整路径。测试只使用
Mock Discord 消息与 Mock MediaService，不访问正式 Discord 服务。
"""

# pyright: reportArgumentType=false
from __future__ import annotations

import datetime
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from src.agent.models import AgentRequest, AgentState
from src.agent.service import AgentService
from src.chat.chat_aux import ChatHistoryTemplate, chat_prompt_callback
from src.chat.chat_src import LLM_Chat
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
    Usage,
)
from src.tools.models import ToolContext

UTC = datetime.timezone.utc


class RecordingLLM:
    def __init__(self, media: Any, responses: list[LLMResponse]) -> None:
        self.media = media
        self.responses = responses
        self.requests: list[Any] = []

    async def complete(
        self, request: Any, *, attempts: int | None = None
    ) -> LLMResponse:
        self.requests.append(request)
        return self.responses.pop(0)


class FakeMedia:
    def __init__(self, failing: set[str], payload: bytes = b"image") -> None:
        self.settings = SimpleNamespace(
            max_agent_bytes=10**9, max_image_bytes=10**9
        )
        self.failing = failing
        self.payload = payload

    async def fetch(self, url: str) -> MediaBlob:
        if url in self.failing:
            raise LLMError(
                "图片下载失败",
                category="media",
                stage="http_status",
                reason="fetch_failed",
            )
        return MediaBlob(
            data=self.payload, mime_type="image/png", source_url=url
        )


class FakeTools:
    settings = SimpleNamespace(agent_concurrency=1)


def _text_response() -> LLMResponse:
    return LLMResponse(
        text="收到",
        tool_calls=(),
        finish_reason=FinishReason.COMPLETED,
        usage=Usage(),
        assistant=Message(role=Role.ASSISTANT, parts=(TextPart("收到"),)),
    )


def _context() -> ToolContext:
    return ToolContext(
        agent_id="",
        user_id=1,
        guild_id=2,
        channel_id=3,
        trigger_message_id=4,
    )


def _attachment(url: str) -> Any:
    return SimpleNamespace(
        filename="image.png",
        content_type="image/png",
        url=url,
        proxy_url=url,
    )


def _embed(description: str | None = None, image: str | None = None) -> Any:
    return SimpleNamespace(
        type="rich",
        title=None,
        description=description,
        url=None,
        author=None,
        provider=None,
        fields=[],
        footer=None,
        image=SimpleNamespace(url=image) if image else None,
        thumbnail=None,
    )


def _snapshot(content: str) -> Any:
    return SimpleNamespace(
        message=SimpleNamespace(
            content=content,
            author=SimpleNamespace(display_name="forwarder", name="forwarder"),
            attachments=[],
            embeds=[],
        )
    )


def _message(
    message_id: int,
    content: str = "",
    *,
    attachments: tuple[Any, ...] = (),
    embeds: tuple[Any, ...] = (),
    snapshots: tuple[Any, ...] = (),
    author_id: int = 1,
) -> Any:
    return SimpleNamespace(
        id=message_id,
        content=content,
        author=SimpleNamespace(
            id=author_id, display_name=f"user{author_id}", bot=False
        ),
        created_at=datetime.datetime(2025, 1, 1, tzinfo=UTC)
        + datetime.timedelta(minutes=message_id),
        reference=None,
        attachments=list(attachments),
        embeds=list(embeds),
        snapshots=list(snapshots),
    )


async def _build_prompt(
    monkeypatch: pytest.MonkeyPatch,
    history: list[Any],
    trigger: Any,
    *,
    image_view: bool = True,
) -> tuple[list[Any], Any]:
    monkeypatch.setattr(
        "src.chat.chat_aux.get_config",
        lambda: SimpleNamespace(
            chat=SimpleNamespace(image_view=image_view),
            summary=SimpleNamespace(utc_zone=0),
        ),
    )
    template = ChatHistoryTemplate(
        bot_user=SimpleNamespace(id=999),
        admin_ids=set(),
        trigger_message_id=trigger.id,
    )
    messages = await template.parse_messages(history, chat_prompt_callback)
    messages = await template.finalize_prompt(
        messages, chat_prompt_callback
    )
    return messages, template.input_source


async def _run_agent(
    messages: list[Any], source: Any, media: Any
) -> tuple[Any, RecordingLLM]:
    llm = RecordingLLM(media, [_text_response()])
    service = AgentService(llm, FakeTools(), AgentSettings())  # type: ignore[arg-type]
    result = await service.run(
        AgentRequest(
            messages=tuple(messages),
            system="system",
            optional_images=True,
            input_source=source,
        ),
        _context(),
    )
    return result, llm


@pytest.mark.asyncio
async def test_trigger_text_survives_failed_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _message(
        3,
        "帮我看看这张图",
        attachments=(_attachment("https://example.com/bad.png"),),
    )
    messages, source = await _build_prompt(
        monkeypatch, [trigger, _message(2, "历史文本")], trigger
    )

    result, llm = await _run_agent(
        messages, source, FakeMedia({"https://example.com/bad.png"})
    )

    assert result.state is AgentState.COMPLETED
    assert len(llm.requests) == 1


@pytest.mark.asyncio
async def test_trigger_image_only_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    trigger = _message(
        2, attachments=(_attachment("https://example.com/ok.png"),)
    )
    messages, source = await _build_prompt(monkeypatch, [trigger], trigger)

    result, llm = await _run_agent(messages, source, FakeMedia(set()))

    assert result.state is AgentState.COMPLETED
    assert len(llm.requests) == 1


@pytest.mark.asyncio
async def test_trigger_partial_image_failure_keeps_valid_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _message(
        2,
        attachments=(
            _attachment("https://example.com/bad.png"),
            _attachment("https://example.com/ok.png"),
        ),
    )
    messages, source = await _build_prompt(monkeypatch, [trigger], trigger)

    result, llm = await _run_agent(
        messages, source, FakeMedia({"https://example.com/bad.png"})
    )

    assert result.state is AgentState.COMPLETED
    parts = llm.requests[0].messages[0].parts
    assert len([part for part in parts if isinstance(part, ImagePart)]) == 1


@pytest.mark.asyncio
async def test_failed_trigger_image_ignores_history_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _message(
        3, attachments=(_attachment("https://example.com/bad.png"),)
    )
    messages, source = await _build_prompt(
        monkeypatch, [trigger, _message(2, "很早以前的对话")], trigger
    )

    result, llm = await _run_agent(
        messages, source, FakeMedia({"https://example.com/bad.png"})
    )

    assert result.state is AgentState.FAILED
    assert result.error_code == "empty_input"
    assert llm.requests == []


@pytest.mark.asyncio
async def test_failed_trigger_image_ignores_history_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _message(
        3, attachments=(_attachment("https://example.com/bad.png"),)
    )
    older = _message(
        2, attachments=(_attachment("https://example.com/history.png"),)
    )
    messages, source = await _build_prompt(monkeypatch, [trigger, older], trigger)

    result, llm = await _run_agent(
        messages, source, FakeMedia({"https://example.com/bad.png"})
    )

    assert result.state is AgentState.FAILED
    assert result.error_code == "empty_input"
    assert llm.requests == []


@pytest.mark.asyncio
async def test_metadata_only_trigger_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _message(
        2, attachments=(_attachment("https://example.com/ok.png"),)
    )
    messages, source = await _build_prompt(
        monkeypatch, [trigger, _message(1, "历史文本")], trigger, image_view=False
    )

    result, llm = await _run_agent(messages, source, FakeMedia(set()))

    assert result.state is AgentState.FAILED
    assert result.error_code == "empty_input"
    assert llm.requests == []


@pytest.mark.asyncio
async def test_forwarded_text_counts_as_business_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _message(
        2,
        snapshots=(_snapshot("转发的正文内容"),),
        attachments=(_attachment("https://example.com/bad.png"),),
    )
    messages, source = await _build_prompt(monkeypatch, [trigger], trigger)

    result, llm = await _run_agent(
        messages, source, FakeMedia({"https://example.com/bad.png"})
    )

    assert result.state is AgentState.COMPLETED
    assert len(llm.requests) == 1


@pytest.mark.asyncio
async def test_embed_description_counts_as_business_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _message(
        2,
        embeds=(_embed(description="Embed 正文", image="https://example.com/bad.png"),),
    )
    messages, source = await _build_prompt(monkeypatch, [trigger], trigger)

    result, llm = await _run_agent(
        messages, source, FakeMedia({"https://example.com/bad.png"})
    )

    assert result.state is AgentState.COMPLETED
    assert len(llm.requests) == 1


@pytest.mark.asyncio
async def test_missing_trigger_message_has_no_effective_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _message(9, "触发消息")
    messages, source = await _build_prompt(
        monkeypatch, [_message(2, "只是历史文本")], trigger
    )

    result, llm = await _run_agent(messages, source, FakeMedia(set()))

    assert result.state is AgentState.FAILED
    assert result.error_code == "empty_input"
    assert llm.requests == []


@pytest.mark.asyncio
async def test_strict_non_chat_image_request_still_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = RecordingLLM(
        FakeMedia({"https://example.com/bad.png"}), [_text_response()]
    )
    service = AgentService(llm, FakeTools(), AgentSettings())  # type: ignore[arg-type]
    result = await service.run(
        AgentRequest(
            messages=(
                Message(
                    role=Role.USER,
                    parts=(ImagePart(url="https://example.com/bad.png"),),
                ),
            ),
        ),
        _context(),
    )

    assert result.state is AgentState.FAILED
    assert result.error_code == "media"
    assert llm.requests == []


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
    def __init__(self, older: list[Any]) -> None:
        self.older = older

    async def fetch(self, request: Any) -> list[Any]:
        return list(self.older)


class _BotUser:
    id = 999


class _BotTools:
    @staticmethod
    def is_user_blacklisted(user_id: int) -> bool:
        return False


def _chat_cog(
    media: Any, older: list[Any]
) -> tuple[Any, RecordingLLM, _BotUser]:
    bot_user = _BotUser()
    cog = LLM_Chat.__new__(LLM_Chat)
    cog.bot = SimpleNamespace(
        user=bot_user, tools=_BotTools(), history=_History(older)
    )
    cog.config = SimpleNamespace(  # type: ignore[assignment]
        bot=SimpleNamespace(admin_ids=frozenset({1})),
        llm=SimpleNamespace(
            tool_call_mode="disabled",
            stream=False,
            allow_channels=frozenset({3}),
        ),
        chat=SimpleNamespace(
            max_tool_rounds=2, history_limit=10, history_timeout=1.0
        ),
        agent=SimpleNamespace(max_tool_calls=2, max_visible_tools=4),
    )
    cog.tools = cog.bot.tools
    cog.system_prompt = "system"
    cog.prefix_prompt = ""
    cog.tool_retry_prefix_prompt = ""
    llm = RecordingLLM(media, [_text_response()])
    cog.llm = llm  # type: ignore[assignment]
    cog.agent = AgentService(llm, FakeTools(), AgentSettings())  # type: ignore[arg-type]
    cog.log = logging.getLogger("tests.chat")
    return cog, llm, bot_user


def _discord_message(
    bot_user: _BotUser,
    message_id: int,
    content: str = "",
    *,
    attachments: tuple[Any, ...] = (),
) -> Any:
    message = _message(message_id, content, attachments=attachments)
    message.mentions = [bot_user]
    message.channel = _Channel()
    message.guild = SimpleNamespace(id=1)
    message.replies = []
    message.reactions = []

    async def reply(text: str, **kwargs: Any) -> None:
        message.replies.append((text, kwargs))

    async def add_reaction(emoji: str) -> None:
        message.reactions.append(emoji)

    message.reply = reply
    message.add_reaction = add_reaction
    return message


@pytest.mark.asyncio
async def test_on_message_rejects_metadata_only_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.chat.chat_aux.get_config",
        lambda: SimpleNamespace(
            chat=SimpleNamespace(image_view=True),
            summary=SimpleNamespace(utc_zone=0),
        ),
    )
    older = _message(2, "很早以前的对话")
    cog, llm, bot_user = _chat_cog(
        FakeMedia({"https://example.com/bad.png"}), [older]
    )
    trigger = _discord_message(
        bot_user,
        3,
        attachments=(_attachment("https://example.com/bad.png"),),
    )

    await cog.on_message(trigger)

    assert llm.requests == []
    assert trigger.replies
    assert "当前消息没有有效内容" in trigger.replies[0][0]
    assert trigger.reactions == []


@pytest.mark.asyncio
async def test_on_message_answers_trigger_with_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.chat.chat_aux.get_config",
        lambda: SimpleNamespace(
            chat=SimpleNamespace(image_view=True),
            summary=SimpleNamespace(utc_zone=0),
        ),
    )
    older = _message(2, "很早以前的对话")
    cog, llm, bot_user = _chat_cog(
        FakeMedia({"https://example.com/bad.png"}), [older]
    )
    trigger = _discord_message(
        bot_user,
        3,
        "这张图里是什么",
        attachments=(_attachment("https://example.com/bad.png"),),
    )

    await cog.on_message(trigger)

    assert len(llm.requests) == 1
    assert trigger.replies
    assert "当前消息没有有效内容" not in trigger.replies[0][0]
