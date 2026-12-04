"""聊天上下文图片失败隔离的回归测试。"""

from __future__ import annotations

import asyncio
import random
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from src.agent.models import AgentRequest, AgentState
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
    Usage,
)
from src.tools.models import ToolContext, ToolSnapshot


def png_bytes(size: tuple[int, int] = (1, 1), noise: bool = False) -> bytes:
    image = Image.new("RGB", size)
    if noise:
        image.putdata(
            [
                (
                    random.randrange(256),
                    random.randrange(256),
                    random.randrange(256),
                )
                for _ in range(size[0] * size[1])
            ]
        )
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class FakeMedia:
    def __init__(
        self,
        outcomes: dict[str, MediaBlob | BaseException],
        *,
        max_agent_bytes: int = 10_000,
        max_image_bytes: int = 10_000,
    ) -> None:
        self.outcomes = outcomes
        self.calls: list[str] = []
        self.settings = SimpleNamespace(
            max_agent_bytes=max_agent_bytes,
            max_image_bytes=max_image_bytes,
        )

    async def fetch(self, url: str) -> MediaBlob:
        self.calls.append(url)
        outcome = self.outcomes[url]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class RecordingLLM:
    def __init__(self, media: FakeMedia) -> None:
        self.media = media
        self.requests: list[Any] = []

    async def complete(self, request: Any, *, attempts: int | None = None) -> LLMResponse:
        self.requests.append(request)
        return LLMResponse(
            text="done",
            tool_calls=(),
            finish_reason=FinishReason.COMPLETED,
            usage=Usage(input_tokens=1, output_tokens=1),
            assistant=Message(role=Role.ASSISTANT, parts=(TextPart("done"),)),
        )


class FakeTools:
    settings = SimpleNamespace(agent_concurrency=1)

    def snapshot_for(self, visible: tuple[Any, ...]) -> ToolSnapshot:
        return ToolSnapshot(versions=(), names=frozenset())

    def visible(self, context: ToolContext, max_tools: int) -> tuple[Any, ...]:
        return ()


def context() -> ToolContext:
    return ToolContext(
        agent_id="",
        user_id=1,
        guild_id=2,
        channel_id=3,
        trigger_message_id=4,
    )


async def run_agent(
    media: FakeMedia,
    messages: tuple[Message, ...],
    *,
    optional: bool,
    agent_settings: AgentSettings | None = None,
) -> tuple[Any, RecordingLLM]:
    llm = RecordingLLM(media)
    service = AgentService(
        llm,  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        agent_settings or AgentSettings(max_tool_rounds=2),
    )
    result = await service.run(
        AgentRequest(
            messages=messages,
            tool_mode="disabled",
            optional_images=optional,
        ),
        context(),
    )
    return result, llm


def user_message(text: str, *urls: str) -> Message:
    parts: list[Any] = []
    if text:
        parts.append(TextPart(text))
    parts.extend(ImagePart(url=url) for url in urls)
    return Message(role=Role.USER, parts=tuple(parts))


def request_parts(llm: RecordingLLM) -> tuple[Any, ...]:
    return llm.requests[0].messages[0].parts


@pytest.mark.asyncio
async def test_normal_image_is_resolved_without_placeholder() -> None:
    data = png_bytes()
    media = FakeMedia(
        {"https://example.com/a.png": MediaBlob(data, "image/png", "https://example.com/a.png")}
    )
    result, llm = await run_agent(
        media,
        (user_message("hello", "https://example.com/a.png"),),
        optional=True,
    )

    assert result.state is AgentState.COMPLETED
    parts = request_parts(llm)
    assert isinstance(parts[0], TextPart)
    assert parts[0].text == "hello"
    assert isinstance(parts[1], ImagePart)
    assert parts[1].data == data


@pytest.mark.asyncio
async def test_oversized_image_is_replaced_by_placeholder() -> None:
    error = LLMError(
        "图片超过单图大小上限",
        category="media",
        stage="size_limit",
        reason="declared_length",
    )
    media = FakeMedia({"https://example.com/big.png": error})
    result, llm = await run_agent(
        media,
        (user_message("hello", "https://example.com/big.png"),),
        optional=True,
    )

    assert result.state is AgentState.COMPLETED
    parts = request_parts(llm)
    assert isinstance(parts[0], TextPart)
    assert parts[0].text == "hello"
    assert isinstance(parts[1], TextPart)
    assert "超过大小限制" in parts[1].text


@pytest.mark.asyncio
async def test_partial_image_failure_keeps_remaining_image() -> None:
    good = png_bytes()
    media = FakeMedia(
        {
            "https://example.com/bad.png": LLMError(
                "图片下载失败",
                category="media",
                stage="http_status",
                reason="non_200",
                status=404,
            ),
            "https://example.com/good.png": MediaBlob(
                good, "image/png", "https://example.com/good.png"
            ),
        }
    )
    result, llm = await run_agent(
        media,
        (
            user_message(
                "hello",
                "https://example.com/bad.png",
                "https://example.com/good.png",
            ),
        ),
        optional=True,
    )

    assert result.state is AgentState.COMPLETED
    parts = request_parts(llm)
    assert isinstance(parts[1], TextPart)
    assert "下载失败" in parts[1].text
    assert isinstance(parts[2], ImagePart)
    assert parts[2].data == good


@pytest.mark.asyncio
async def test_all_images_failed_but_text_remains() -> None:
    media = FakeMedia(
        {
            "https://example.com/a.png": LLMError(
                "图片格式不在白名单", category="media", stage="mime_signature"
            ),
            "https://example.com/b.png": LLMError(
                "图片 URL 指向本地主机", category="media", stage="url_admission"
            ),
        }
    )
    result, llm = await run_agent(
        media,
        (
            user_message(
                "valid text",
                "https://example.com/a.png",
                "https://example.com/b.png",
            ),
        ),
        optional=True,
    )

    assert result.state is AgentState.COMPLETED
    parts = request_parts(llm)
    assert parts[0].text == "valid text"
    assert isinstance(parts[1], TextPart)
    assert isinstance(parts[2], TextPart)
    assert any("格式不受支持" in part.text for part in parts if isinstance(part, TextPart))
    assert any("链接不可用" in part.text for part in parts if isinstance(part, TextPart))


@pytest.mark.asyncio
async def test_budget_skip_does_not_block_later_smaller_image() -> None:
    big = png_bytes((24, 24), noise=True)
    small = png_bytes()
    budget = len(big) + len(small)
    media = FakeMedia(
        {
            "https://example.com/a.png": MediaBlob(big, "image/png", "a"),
            "https://example.com/b.png": MediaBlob(big, "image/png", "b"),
            "https://example.com/c.png": MediaBlob(small, "image/png", "c"),
        },
        max_agent_bytes=budget,
    )
    result, llm = await run_agent(
        media,
        (
            user_message(
                "text",
                "https://example.com/a.png",
                "https://example.com/b.png",
                "https://example.com/c.png",
            ),
        ),
        optional=True,
    )

    assert result.state is AgentState.COMPLETED
    parts = request_parts(llm)
    assert isinstance(parts[1], ImagePart)
    assert parts[1].data == big
    assert isinstance(parts[2], TextPart)
    assert "超出图片预算" in parts[2].text
    assert isinstance(parts[3], ImagePart)
    assert parts[3].data == small


@pytest.mark.asyncio
async def test_ssrf_rejection_does_not_stop_other_content() -> None:
    good = png_bytes()
    media = FakeMedia(
        {
            "https://example.com/private.png": LLMError(
                "图片 URL 指向非公网地址",
                category="media",
                stage="url_admission",
                reason="private_ip",
            ),
            "https://example.com/good.png": MediaBlob(
                good, "image/png", "https://example.com/good.png"
            ),
        }
    )
    result, llm = await run_agent(
        media,
        (
            user_message(
                "before",
                "https://example.com/private.png",
                "https://example.com/good.png",
            ),
        ),
        optional=True,
    )

    assert result.state is AgentState.COMPLETED
    parts = request_parts(llm)
    assert any("链接不可用" in part.text for part in parts if isinstance(part, TextPart))
    assert any(isinstance(part, ImagePart) for part in parts)


@pytest.mark.asyncio
async def test_optional_media_timeout_still_fails_agent() -> None:
    class SlowMedia(FakeMedia):
        async def fetch(self, url: str) -> MediaBlob:
            await asyncio.sleep(0.2)
            return MediaBlob(png_bytes(), "image/png", url)

    media = SlowMedia({})
    result, _ = await run_agent(
        media,
        (user_message("hello", "https://example.com/a.png"),),
        optional=True,
        agent_settings=AgentSettings(total_timeout=0.05),
    )

    assert result.state is AgentState.TIMEOUT


@pytest.mark.asyncio
async def test_optional_media_cancellation_is_not_swallowed() -> None:
    started = asyncio.Event()

    class SlowMedia(FakeMedia):
        async def fetch(self, url: str) -> MediaBlob:
            started.set()
            await asyncio.sleep(10)
            return MediaBlob(png_bytes(), "image/png", url)

    media = SlowMedia({})
    llm = RecordingLLM(media)
    service = AgentService(
        llm,  # type: ignore[arg-type]
        FakeTools(),  # type: ignore[arg-type]
        AgentSettings(),
    )
    task = asyncio.create_task(
        service.run(
            AgentRequest(
                messages=(user_message("hello", "https://example.com/a.png"),),
                tool_mode="disabled",
                optional_images=True,
            ),
            context(),
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_strict_image_failure_keeps_existing_contract() -> None:
    media = FakeMedia(
        {
            "https://example.com/a.png": LLMError(
                "图片超过单图大小上限", category="media", stage="size_limit"
            )
        }
    )
    result, llm = await run_agent(
        media,
        (user_message("hello", "https://example.com/a.png"),),
        optional=False,
    )

    assert result.state is AgentState.FAILED
    assert result.error_code == "media"
    assert llm.requests == []
