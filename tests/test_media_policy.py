from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from src.config import LLMSettings, MediaSettings
from src.llm.media import (
    MediaBlob,
    MediaService,
    require_identity_encoding,
    sniff_mime,
    validate_public_url,
)
from src.llm.pinned import is_public_ip
from src.llm.service import LLMService
from src.llm.types import (
    ImagePart,
    LLMError,
    LLMRequest,
    Message,
    Role,
    TextPart,
    ToolResult,
    ToolResultPart,
)


def test_public_ip_classification() -> None:
    assert is_public_ip("8.8.8.8")
    assert not is_public_ip("127.0.0.1")
    assert not is_public_ip("10.0.0.1")
    assert not is_public_ip("192.168.1.1")
    assert not is_public_ip("169.254.169.254")
    assert not is_public_ip("::1")
    assert not is_public_ip("::ffff:127.0.0.1")
    assert not is_public_ip("fc00::1")


def test_validate_public_url_rejects_local_and_userinfo() -> None:
    for url in (
        "file:///etc/passwd",
        "http://user:pass@example.com/a",
        "http://127.0.0.1/a",
        "http://localhost/a",
        "http://[::1]/a",
        "http://169.254.169.254/latest/meta-data",
    ):
        with pytest.raises(LLMError):
            validate_public_url(url)


def test_validate_public_url_accepts_public_domain() -> None:
    validate_public_url("https://cdn.discordapp.com/avatars/1/a.png")


def test_sniff_mime_signatures() -> None:
    assert sniff_mime(b"\x89PNG\r\n\x1a\nxxxx") == "image/png"
    assert sniff_mime(b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert sniff_mime(b"GIF89a") == "image/gif"
    assert sniff_mime(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert sniff_mime(b"\x00\x00\x00\x18ftypheic") == "image/heic"
    assert sniff_mime(b"not an image") is None


def test_identity_encoding_is_required() -> None:
    require_identity_encoding({})
    require_identity_encoding({"content-encoding": "identity"})
    with pytest.raises(LLMError):
        require_identity_encoding({"content-encoding": "gzip"})
    with pytest.raises(LLMError):
        require_identity_encoding({"content-encoding": "gzip, br"})


def test_media_cache_replacement_does_not_double_count() -> None:
    service = MediaService(
        MediaSettings(cache_bytes=1000, cache_items=10),
        client=object(),  # type: ignore[arg-type]
    )
    service._put(
        "u",
        MediaBlob(data=b"a" * 10, mime_type="image/png", source_url="u"),
    )
    service._put(
        "u",
        MediaBlob(data=b"b" * 20, mime_type="image/png", source_url="u"),
    )
    assert service.snapshot()["bytes"] == 20


def test_media_blob_holds_raw_bytes() -> None:
    blob = MediaBlob(data=b"abc", mime_type="image/png", source_url="https://x")
    assert blob.data == b"abc"
    assert blob.mime_type == "image/png"


def png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_image_budget_counts_url_binary_and_tool_images() -> None:
    image = png_bytes()

    class FakeMedia:
        settings = MediaSettings(max_agent_bytes=1000)

        async def fetch(self, url: str) -> MediaBlob:
            return MediaBlob(data=image, mime_type="image/png", source_url=url)

    class FakeTransport:
        async def close(self) -> None:
            return None

    service = LLMService(
        LLMSettings(format="openai", model="m"),
        transport=FakeTransport(),  # type: ignore[arg-type]
        media=FakeMedia(),  # type: ignore[arg-type]
    )
    request = LLMRequest(
        messages=(
            Message(
                role=Role.USER,
                parts=(TextPart("x"), ImagePart(url="https://example.com/a.png")),
            ),
            Message(
                role=Role.TOOL,
                parts=(
                    ToolResultPart(
                        ToolResult(
                            call_id="c1",
                            name="probe",
                            content="ok",
                            images=(
                                ImagePart(data=image, mime_type="image/png"),
                            ),
                        )
                    ),
                ),
            ),
        )
    )
    resolved = await service._resolve_images(request)
    assert resolved.messages[0].images()[0].data == image
    tool_image = resolved.messages[1].parts[0]
    assert isinstance(tool_image, ToolResultPart)
    assert tool_image.result.images[0].data == image

    request_oversized = LLMRequest(
        messages=(
            Message(
                role=Role.USER,
                parts=tuple(
                    ImagePart(data=image, mime_type="image/png")
                    for _ in range(20)
                ),
            ),
        )
    )
    with pytest.raises(LLMError):
        await service._resolve_images(request_oversized)
