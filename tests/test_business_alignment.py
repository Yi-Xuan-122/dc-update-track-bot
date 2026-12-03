# pyright: reportArgumentType=false, reportAttributeAccessIssue=false, reportCallIssue=false
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.agent.service import AgentService, _custom_result
from src.chat.chat_src import LLM_Chat, _merge_trigger_message, load_chat_prompts
from src.config import AgentSettings, ChatSettings, LLMSettings, MediaSettings
from src.core.errors import ConfigError
from src.discord_output import smart_split_message
from src.llm.types import FinishReason, ImagePart
from src.summary.summary_aux import parse_user_ids
from src.summary.summary_command import (
    deliver_summary,
    summary_completion_issue,
    summarizerCog,
)
from src.tools.models import ToolResultRecord, ToolStatus
from src.tools.runtime import _render_image_markers


def fake_message(message_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=2),
        author=SimpleNamespace(id=3),
    )


class FakeHistory:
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
    # FakeHistory 返回 Discord 历史 API 的顺序：新到旧。
    cog = chat_stub(10, [fake_message(3), fake_message(2), fake_message(1)])
    trigger = fake_message(4)
    result = await cog._fetch_anchored_history(trigger)
    assert [item.id for item in result] == [1, 2, 3, 4]

    cog = chat_stub(3, [fake_message(3), fake_message(2), fake_message(1)])
    result = await cog._fetch_anchored_history(trigger)
    assert [item.id for item in result] == [2, 3, 4]


@pytest.mark.asyncio
async def test_chat_context_does_not_duplicate_trigger_message() -> None:
    # FakeHistory 返回 Discord 历史 API 的顺序：新到旧。
    messages = [fake_message(4), fake_message(2), fake_message(1)]
    cog = chat_stub(10, messages)
    trigger = fake_message(4)
    result = await cog._fetch_anchored_history(trigger)
    assert [item.id for item in result] == [1, 2, 4]


def test_merge_trigger_message_keeps_time_order() -> None:
    messages = [fake_message(1), fake_message(2), fake_message(3)]
    merged = _merge_trigger_message(messages, fake_message(4), 10)
    assert [item.id for item in merged] == [1, 2, 3, 4]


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
async def test_native_chat_initializes_without_custom_prompt_files(tmp_path) -> None:
    prompt = tmp_path / "chat.txt"
    prompt.write_text("system", encoding="utf-8")
    chat = ChatSettings(
        prompt_file=str(prompt),
        custom_prompt_1_file=str(tmp_path / "missing-1.txt"),
        custom_prompt_2_file=str(tmp_path / "missing-2.txt"),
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
    assert cog.custom_prompt_1 == ""
    assert cog.custom_prompt_2 == ""
    await cog.close()


@pytest.mark.asyncio
async def test_disabled_chat_initializes_without_custom_prompt_files(tmp_path) -> None:
    prompt = tmp_path / "chat.txt"
    prompt.write_text("system", encoding="utf-8")
    chat = ChatSettings(
        prompt_file=str(prompt),
        custom_prompt_1_file=str(tmp_path / "missing-1.txt"),
        custom_prompt_2_file=str(tmp_path / "missing-2.txt"),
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
    assert cog.custom_prompt_1 == ""
    assert cog.custom_prompt_2 == ""
    await cog.close()


def test_custom_chat_requires_custom_prompt_files(tmp_path) -> None:
    prompt = tmp_path / "chat.txt"
    prompt.write_text("system", encoding="utf-8")
    chat = ChatSettings(
        prompt_file=str(prompt),
        custom_prompt_1_file=str(tmp_path / "missing-1.txt"),
        custom_prompt_2_file=str(tmp_path / "missing-2.txt"),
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
