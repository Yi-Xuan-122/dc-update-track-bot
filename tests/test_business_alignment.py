# pyright: reportArgumentType=false, reportAttributeAccessIssue=false, reportCallIssue=false
from __future__ import annotations

import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from src.agent.service import AgentService, _custom_result
from src.chat.chat_aux import ChatHistoryTemplate, chat_prompt_callback
from src.chat.chat_src import LLM_Chat, _merge_trigger_message, load_chat_prompts
from src.config import (
    AgentSettings,
    ChatSettings,
    LLMSettings,
    MCPSettings,
    MediaSettings,
    SchedulerSettings,
    ToolSettings,
)
from src.core.errors import ConfigError
from src.discord_output import smart_split_message
from src.scheduler.service import HistoryService
from src.llm.types import FinishReason, ImagePart
from src.summary.summary_aux import parse_user_ids
from src.summary.summary_command import (
    deliver_summary,
    summary_completion_issue,
    summarizerCog,
)
from src.tools.models import ToolResultRecord, ToolStatus
from src.tools.runtime import ToolRuntime, _render_image_markers


def fake_message(message_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=2),
        author=SimpleNamespace(id=3),
    )


class FakeHistory:
    """按 HistoryService 契约返回 Oldest -> Newest。"""

    def __init__(self, messages: list[Any]) -> None:
        self.messages = messages
        self.requests: list[Any] = []

    async def fetch(self, request: Any) -> list[Any]:
        self.requests.append(request)
        return self.messages


def chat_stub(history_limit: int, messages: list[Any]) -> LLM_Chat:
    cog = LLM_Chat.__new__(LLM_Chat)
    cog.config = SimpleNamespace(
        chat=SimpleNamespace(
            history_limit=history_limit,
            history_timeout=5.0,
        )
    )
    cog.bot = SimpleNamespace(history=FakeHistory(messages))
    return cog


@pytest.mark.asyncio
async def test_chat_history_request_uses_configured_limit() -> None:
    cog = chat_stub(7, [])
    trigger = fake_message(10)
    result = await cog._fetch_anchored_history(trigger)
    request = cog.bot.history.requests[0]
    assert request.requested_count == 7
    assert request.context == "chat"
    assert result == [trigger]


@pytest.mark.asyncio
async def test_chat_context_compensates_missing_trigger_message() -> None:
    # FakeHistory 遵循 HistoryService 契约：Oldest -> Newest。
    cog = chat_stub(10, [fake_message(1), fake_message(2), fake_message(3)])
    trigger = fake_message(4)
    result = await cog._fetch_anchored_history(trigger)
    assert [item.id for item in result] == [4, 3, 2, 1]

    cog = chat_stub(3, [fake_message(1), fake_message(2), fake_message(3)])
    result = await cog._fetch_anchored_history(trigger)
    assert [item.id for item in result] == [4, 3, 2]


@pytest.mark.asyncio
async def test_chat_context_does_not_duplicate_trigger_message() -> None:
    # FakeHistory 遵循 HistoryService 契约：Oldest -> Newest。
    messages = [fake_message(1), fake_message(2), fake_message(4)]
    cog = chat_stub(10, messages)
    trigger = fake_message(4)
    result = await cog._fetch_anchored_history(trigger)
    assert [item.id for item in result] == [4, 2, 1]


def test_merge_trigger_message_keeps_newest_first_order() -> None:
    messages = [fake_message(3), fake_message(2), fake_message(1)]
    merged = _merge_trigger_message(messages, fake_message(4), 10)
    assert [item.id for item in merged] == [4, 3, 2, 1]


def chain_message(message_id: int, content: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        content=content,
        author=SimpleNamespace(
            id=100 + message_id,
            display_name=f"user{message_id}",
            bot=False,
        ),
        created_at=datetime.datetime(
            2024, 1, 1, tzinfo=datetime.timezone.utc
        )
        + datetime.timedelta(seconds=message_id),
        reference=None,
        attachments=[],
        embeds=[],
        snapshots=[],
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=2),
    )


def chain_fetcher(chronological: list[Any]):
    async def fetcher(channel_id: int, before: int | None, limit: int):
        upper = before if before is not None else 10**12
        page = [
            item
            for item in reversed(chronological)
            if item.id < upper
        ]
        return page[:limit]

    return fetcher


async def build_chat_prompt(
    monkeypatch,
    chronological: list[Any],
    trigger: Any,
    limit: int,
) -> tuple[list[Any], str]:
    monkeypatch.setattr(
        "src.chat.chat_aux.get_config",
        lambda: SimpleNamespace(
            chat=SimpleNamespace(image_view=False),
            summary=SimpleNamespace(utc_zone=0),
        ),
    )
    settings = SchedulerSettings(
        history_page_size=2,
        history_workers=1,
        history_max_inflight=8,
        history_max_per_user=4,
        history_max_per_channel=4,
        page_timeout=1.0,
        backoff_initial=0.01,
    )
    service = HistoryService(
        settings, chain_fetcher(chronological), clock=lambda: 0.0
    )
    await service.start()
    try:
        cog = LLM_Chat.__new__(LLM_Chat)
        cog.config = SimpleNamespace(
            chat=SimpleNamespace(
                history_limit=limit,
                history_timeout=5.0,
            )
        )
        cog.bot = SimpleNamespace(history=service)
        history = await cog._fetch_anchored_history(trigger)
    finally:
        await service.stop()
    template = ChatHistoryTemplate(
        bot_user=SimpleNamespace(id=999), admin_ids=set()
    )
    messages = await template.parse_messages(history, chat_prompt_callback)
    messages = await template.finalize_prompt(
        messages, chat_prompt_callback
    )
    return history, "".join(message.text() for message in messages)


@pytest.mark.asyncio
async def test_chat_history_chain_orders_prompt_oldest_to_newest(
    monkeypatch,
) -> None:
    history, text = await build_chat_prompt(
        monkeypatch,
        [
            chain_message(1, "oldest"),
            chain_message(2, "second"),
            chain_message(3, "third"),
        ],
        chain_message(4, "trigger"),
        10,
    )
    assert [item.id for item in history] == [4, 3, 2, 1]
    assert text.count("trigger") == 1
    assert (
        text.index("oldest")
        < text.index("second")
        < text.index("third")
        < text.index("trigger")
    )


@pytest.mark.asyncio
async def test_chat_history_chain_matches_when_trigger_present(
    monkeypatch,
) -> None:
    missing_history, missing_text = await build_chat_prompt(
        monkeypatch,
        [
            chain_message(1, "oldest"),
            chain_message(2, "second"),
            chain_message(3, "third"),
        ],
        chain_message(4, "trigger"),
        10,
    )
    present_history, present_text = await build_chat_prompt(
        monkeypatch,
        [
            chain_message(1, "oldest"),
            chain_message(2, "second"),
            chain_message(3, "third"),
            chain_message(4, "trigger"),
        ],
        chain_message(4, "trigger"),
        10,
    )
    assert [item.id for item in missing_history] == [4, 3, 2, 1]
    assert [item.id for item in present_history] == [4, 3, 2, 1]
    assert missing_text.count("trigger") == 1
    assert present_text.count("trigger") == 1
    for text in (missing_text, present_text):
        assert (
            text.index("oldest")
            < text.index("second")
            < text.index("third")
            < text.index("trigger")
        )


@pytest.mark.asyncio
async def test_chat_history_chain_keeps_trigger_after_truncation(
    monkeypatch,
) -> None:
    history, text = await build_chat_prompt(
        monkeypatch,
        [
            chain_message(1, "oldest"),
            chain_message(2, "second"),
            chain_message(3, "third"),
        ],
        chain_message(4, "trigger"),
        3,
    )
    assert [item.id for item in history] == [4, 3, 2]
    assert "oldest" not in text
    assert text.count("trigger") == 1
    assert text.index("second") < text.index("third") < text.index("trigger")


def test_member_filter_distinguishes_absent_and_invalid() -> None:
    assert parse_user_ids(None) == set()
    assert parse_user_ids("<@123> <@!456>") == {123, 456}
    with pytest.raises(ValueError):
        parse_user_ids("普通昵称")
    with pytest.raises(ValueError):
        parse_user_ids("")


class FakeResponse:
    def __init__(self) -> None:
        self.deferred = False

    async def defer(self, ephemeral: bool = True) -> None:
        self.deferred = ephemeral


class FakeInteraction:
    def __init__(self) -> None:
        self.channel_id = 30
        self.channel = SimpleNamespace(parent_id=None)
        self.user = SimpleNamespace(id=99)
        self.response = FakeResponse()
        self.edits: list[dict[str, Any]] = []

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


@pytest.mark.asyncio
async def test_summary_rejects_count_over_history_max() -> None:
    cog = summarizerCog.__new__(summarizerCog)
    cog.config = SimpleNamespace(
        llm=SimpleNamespace(allow_channels=frozenset({30})),
        summary=SimpleNamespace(history_max=10, history_timeout=60.0),
    )
    interaction = FakeInteraction()
    url = "https://discord.com/channels/1/2/3"
    await summarizerCog.summary.callback(cog, interaction, url, 500, None)
    assert interaction.response.deferred
    assert interaction.edits
    assert "超过 Summary 上限" in interaction.edits[0]["content"]


@pytest.mark.asyncio
async def test_summary_rejects_invalid_members_before_confirmation() -> None:
    cog = summarizerCog.__new__(summarizerCog)
    cog.config = SimpleNamespace(
        llm=SimpleNamespace(allow_channels=frozenset({30})),
        summary=SimpleNamespace(history_max=10, history_timeout=60.0),
    )
    interaction = FakeInteraction()
    url = "https://discord.com/channels/1/2/3"
    await summarizerCog.summary.callback(cog, interaction, url, 5, "普通昵称")
    assert interaction.response.deferred
    assert interaction.edits
    assert "没有可识别的成员" in interaction.edits[0]["content"]


@pytest.mark.asyncio
async def test_native_chat_initializes_without_prefix_prompt_files(tmp_path) -> None:
    prompt = tmp_path / "chat.txt"
    prompt.write_text("system", encoding="utf-8")
    chat = ChatSettings(
        prompt_file=str(prompt),
        prefix_prompt_file=str(tmp_path / "missing-prefix.txt"),
        tool_retry_prefix_prompt_file=str(tmp_path / "missing-retry-prefix.txt"),
    )
    config = SimpleNamespace(
        llm=LLMSettings(model="test-model", tool_call_mode="native"),
        chat=chat,
        agent=AgentSettings(),
        media=MediaSettings(),
    )
    cog = LLM_Chat(
        SimpleNamespace(),
        config,
        tools=SimpleNamespace(),
        media=SimpleNamespace(settings=MediaSettings()),
    )
    assert cog.system_prompt == "system"
    assert cog.prefix_prompt == ""
    assert cog.tool_retry_prefix_prompt == ""
    await cog.close()


@pytest.mark.asyncio
async def test_disabled_chat_initializes_without_prefix_prompt_files(tmp_path) -> None:
    prompt = tmp_path / "chat.txt"
    prompt.write_text("system", encoding="utf-8")
    chat = ChatSettings(
        prompt_file=str(prompt),
        prefix_prompt_file=str(tmp_path / "missing-prefix.txt"),
        tool_retry_prefix_prompt_file=str(tmp_path / "missing-retry-prefix.txt"),
    )
    config = SimpleNamespace(
        llm=LLMSettings(model="test-model", tool_call_mode="disabled"),
        chat=chat,
        agent=AgentSettings(),
        media=MediaSettings(),
    )
    cog = LLM_Chat(
        SimpleNamespace(),
        config,
        tools=SimpleNamespace(),
        media=SimpleNamespace(settings=MediaSettings()),
    )
    assert cog.system_prompt == "system"
    assert cog.prefix_prompt == ""
    assert cog.tool_retry_prefix_prompt == ""
    await cog.close()


def test_custom_chat_requires_prefix_prompt_files(tmp_path) -> None:
    prompt = tmp_path / "chat.txt"
    prompt.write_text("system", encoding="utf-8")
    chat = ChatSettings(
        prompt_file=str(prompt),
        prefix_prompt_file=str(tmp_path / "missing-prefix.txt"),
        tool_retry_prefix_prompt_file=str(tmp_path / "missing-retry-prefix.txt"),
    )
    with pytest.raises(ConfigError):
        load_chat_prompts(chat, "custom")


def test_summary_completion_classification() -> None:
    assert summary_completion_issue(FinishReason.COMPLETED) is None
    assert summary_completion_issue(FinishReason.MAX_TOKENS) is not None
    assert summary_completion_issue(FinishReason.BLOCKED) is not None
    assert summary_completion_issue(FinishReason.TOOL_CALLS) is not None


class FakeFollowup:
    def __init__(self, fail_at: int | None = None) -> None:
        self.fail_at = fail_at
        self.calls: list[dict[str, Any]] = []

    async def send(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.fail_at is not None and len(self.calls) == self.fail_at:
            raise RuntimeError("send failed")


class DeliveryInteraction:
    def __init__(self, fail_at: int | None = None) -> None:
        self.user = SimpleNamespace(mention="@user")
        self.followup = FakeFollowup(fail_at)
        self.edits: list[dict[str, Any]] = []

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


@pytest.mark.asyncio
async def test_summary_delivery_reports_partial_delivery() -> None:
    interaction = DeliveryInteraction(fail_at=2)
    delivery = await deliver_summary(
        interaction,
        ["first", "second", "third"],
        "footer",
    )
    assert delivery.sent == 1
    assert delivery.total == 3
    assert delivery.error is not None
    assert len(interaction.followup.calls) == 2
    assert interaction.edits == []


@pytest.mark.asyncio
async def test_summary_delivery_marks_incomplete_report() -> None:
    interaction = DeliveryInteraction()
    delivery = await deliver_summary(
        interaction,
        ["first"],
        "footer",
        incomplete=True,
    )
    assert delivery.sent == 1
    assert delivery.error is None
    embed = interaction.followup.calls[0]["embed"]
    assert "不完整" in embed.title
    assert "模型输出达到上限" in embed.description


def test_unlabeled_image_identity_survives_first_admission_rejection(
    monkeypatch,
) -> None:
    def validate(data: bytes, mime_type: str, max_bytes: int) -> str:
        if data == b"bad":
            raise ValueError("bad image")
        return "image/png"

    monkeypatch.setattr("src.tools.runtime.validate_image_bytes", validate)
    runtime = ToolRuntime(ToolSettings(), MCPSettings())
    valid, rejected = runtime._admit_images(
        (
            ImagePart(data=b"bad", mime_type="image/png"),
            ImagePart(data=b"one", mime_type="image/png"),
            ImagePart(data=b"two", mime_type="image/png"),
        )
    )
    assert rejected == {"image[0]": "invalid_image"}
    assert [image.label for image in valid] == ["image[1]", "image[2]"]


def test_agent_budget_rejection_keeps_unlabeled_identity() -> None:
    record = ToolResultRecord(
        call_id="c1",
        name="mcp_tool",
        status=ToolStatus.SUCCESS,
        content="result",
        images=(
            ImagePart(data=b"a" * 150, mime_type="image/png"),
            ImagePart(data=b"b" * 70, mime_type="image/png"),
        ),
    )
    service = AgentService.__new__(AgentService)
    service.llm = SimpleNamespace(
        media=SimpleNamespace(
            settings=SimpleNamespace(max_agent_bytes=100)
        )
    )
    admitted = service._admit_batch_images([], [record], 0)[0]
    assert [image.label for image in admitted.images] == ["image[1]"]
    assert "image[0]: agent_budget" in admitted.content


def test_image_budget_keeps_label_correspondence() -> None:
    record = ToolResultRecord(
        call_id="c1",
        name="profile",
        status=ToolStatus.SUCCESS,
        content=(
            "Avatar: [image:global_avatar], "
            "Banner: [image:banner]"
        ),
        images=(
            ImagePart(
                data=b"a" * 70,
                mime_type="image/png",
                label="global_avatar",
            ),
            ImagePart(
                data=b"b" * 70,
                mime_type="image/png",
                label="banner",
            ),
        ),
    )
    service = AgentService.__new__(AgentService)
    service.llm = SimpleNamespace(
        media=SimpleNamespace(
            settings=SimpleNamespace(max_agent_bytes=100)
        )
    )
    admitted = service._admit_batch_images([], [record], 0)[0]
    assert [image.label for image in admitted.images] == ["global_avatar"]
    assert "Avatar: attached" in admitted.content
    assert "Banner: not provided (agent_budget)" in admitted.content
    assert "banner: agent_budget" in admitted.content
    llm_result = admitted.to_llm_result()
    assert "global_avatar" in llm_result.content
    assert "attached images: banner" not in llm_result.content
    custom_text = _custom_result(admitted, 1, 4)
    assert "Banner: not provided (agent_budget)" in custom_text


def test_image_marker_rendering_reports_rejection() -> None:
    rendered = _render_image_markers(
        "Avatar: [image:global_avatar], Banner: [image:banner]",
        {"banner": "agent_budget"},
    )
    assert "[image:global_avatar]" in rendered
    assert "Banner: not provided (agent_budget)" in rendered


def test_code_block_with_oversized_header_terminates() -> None:
    header = "```" + "x" * 120
    text = header + "\ncontent\n```"
    chunks = smart_split_message(text, max_length=100)
    assert chunks
    assert all(len(chunk) <= 100 for chunk in chunks)


def test_normal_code_block_split_respects_limit() -> None:
    text = "```python\n" + "print(1)\n" * 100 + "```"
    chunks = smart_split_message(text, max_length=100)
    assert chunks
    assert all(len(chunk) <= 100 for chunk in chunks)
    assert all(chunk.startswith("```python") for chunk in chunks)
    assert all(chunk.endswith("```") for chunk in chunks)
