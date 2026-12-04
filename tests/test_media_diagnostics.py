# pyright: reportAttributeAccessIssue=false
"""Media 与 Agent 图片预算的脱敏诊断测试。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest

from src.agent.service import AgentService
from src.config import MediaSettings
from src.core.logging import silence_http_client_debug
from src.llm.media import MediaService
from src.llm.pinned import pinned_connect_error
from src.llm.types import ImagePart, LLMError
from src.tools.models import ToolResultRecord, ToolStatus

SECRET = "TOP_SECRET_VALUE"


def event_record(caplog: pytest.LogCaptureFixture, event: str):
    matches = [item for item in caplog.records if getattr(item, "event", None) == event]
    assert matches, f"missing event: {event}"
    return matches[-1]


def assert_no_secret(caplog: pytest.LogCaptureFixture) -> None:
    assert SECRET not in caplog.text
    for record in caplog.records:
        assert SECRET not in str(record.__dict__)


def make_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False
    )


async def fetch_failure(handler, *, max_bytes: int = 1024) -> None:
    client = make_client(handler)
    service = MediaService(
        MediaSettings(max_image_bytes=max_bytes), client=client
    )
    try:
        with pytest.raises(LLMError):
            await service.fetch(f"https://cdn.example.com/a.png?token={SECRET}")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_media_connect_error_emits_safe_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed https://cdn.example.com/?token={SECRET}")

    with caplog.at_level(logging.INFO, logger="src.llm.media"):
        await fetch_failure(handler)

    record = event_record(caplog, "media_download_failed")
    assert record.stage == "tcp_tls_connect"
    assert record.reason == "connect_error"
    assert record.exception_type == "ConnectError"
    assert record.hostname == "cdn.example.com"
    assert record.error_code == "transport"
    assert_no_secret(caplog)


@pytest.mark.asyncio
async def test_media_dns_error_preserves_stage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise pinned_connect_error(SECRET, "dns_resolution")

    with caplog.at_level(logging.INFO, logger="src.llm.media"):
        await fetch_failure(handler)

    record = event_record(caplog, "media_download_failed")
    assert record.stage == "dns_resolution"
    assert record.reason == "connect_error"
    assert_no_secret(caplog)


@pytest.mark.asyncio
async def test_media_http_403_emits_status_without_body(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=f"body {SECRET}".encode())

    with caplog.at_level(logging.INFO, logger="src.llm.media"):
        await fetch_failure(handler)

    record = event_record(caplog, "media_download_failed")
    assert record.stage == "http_status"
    assert record.reason == "non_200"
    assert record.http_status == 403
    assert record.retryable is False
    assert_no_secret(caplog)


@pytest.mark.asyncio
async def test_media_url_admission_stage(caplog: pytest.LogCaptureFixture) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("SSRF 校验失败时不得发起请求")

    client = make_client(handler)
    service = MediaService(MediaSettings(), client=client)
    try:
        with caplog.at_level(logging.INFO, logger="src.llm.media"):
            with pytest.raises(LLMError):
                await service.fetch(f"http://127.0.0.1/{SECRET}")
    finally:
        await client.aclose()

    record = event_record(caplog, "media_download_failed")
    assert record.stage == "url_admission"
    assert record.reason == "private_ip"
    assert record.hostname == "127.0.0.1"
    assert_no_secret(caplog)


@pytest.mark.asyncio
async def test_media_size_limit_logs_limit(caplog: pytest.LogCaptureFixture) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 10)

    with caplog.at_level(logging.INFO, logger="src.llm.media"):
        await fetch_failure(handler, max_bytes=4)

    record = event_record(caplog, "media_download_failed")
    assert record.stage == "size_limit"
    assert record.reason in {"declared_length", "stream_bytes"}
    assert record.bytes == 10
    assert record.limit == 4


@pytest.mark.asyncio
async def test_media_mime_rejection_logs_stage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not an image")

    with caplog.at_level(logging.INFO, logger="src.llm.media"):
        await fetch_failure(handler)

    record = event_record(caplog, "media_download_failed")
    assert record.stage == "mime_signature"
    assert record.reason == "not_allowed"
    assert record.bytes == 12


@pytest.mark.asyncio
async def test_media_pillow_decode_failure_logs_stage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nbroken")

    with caplog.at_level(logging.INFO, logger="src.llm.media"):
        await fetch_failure(handler)

    record = event_record(caplog, "media_download_failed")
    assert record.stage == "pillow_decode"
    assert record.reason == "decode_failed"


def test_agent_image_budget_rejection_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = AgentService.__new__(AgentService)
    service.llm = SimpleNamespace(
        media=SimpleNamespace(
            settings=SimpleNamespace(max_agent_bytes=5)
        )
    )
    record = ToolResultRecord(
        call_id="c1",
        name="probe",
        status=ToolStatus.SUCCESS,
        content="ok",
        images=(ImagePart(data=b"123456", mime_type="image/png"),),
    )

    with caplog.at_level(logging.INFO, logger="src.agent.service"):
        admitted = service._admit_batch_images([], [record], 0)

    assert admitted[0].images == ()
    entry = event_record(caplog, "agent_image_budget_rejected")
    assert entry.stage == "agent_budget"
    assert entry.rejected_count == 1
    assert entry.limit == 5


def test_http_client_debug_loggers_are_silenced() -> None:
    names = ("httpx", "httpcore", "urllib3")
    original = {name: logging.getLogger(name).level for name in names}
    try:
        silence_http_client_debug()
        for name in names:
            assert logging.getLogger(name).level == logging.WARNING
    finally:
        for name, level in original.items():
            logging.getLogger(name).setLevel(level)
