"""模型动态 URL 的有界 HTTP 读取。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urljoin

import httpx

from src.llm.media import require_identity_encoding, validate_public_url
from src.llm.pinned import PinnedTransport
from src.llm.types import LLMError

_REDIRECTS = {301, 302, 303, 307, 308}


class FetchError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class FetchResult:
    data: bytes
    final_url: str
    content_type: str
    charset: str


async def fetch_limited(
    url: str,
    *,
    max_bytes: int = 8 * 1024 * 1024,
    timeout: float = 30.0,
    headers: Mapping[str, str] | None = None,
    max_redirects: int = 5,
) -> FetchResult:
    try:
        validate_public_url(url)
    except LLMError as exc:
        raise FetchError(str(exc)) from exc
    async with httpx.AsyncClient(
        transport=PinnedTransport(),
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        trust_env=False,
        http2=False,
    ) as client:
        current = url
        deadline = time.monotonic() + timeout
        request_headers = dict(headers or {})
        # 禁止压缩协商，避免 HTTPX 解压后再按 chunk_size 切分；
        # chunk_size 只限制调用者收到的块大小，不限制解压器分配量。
        request_headers["Accept-Encoding"] = "identity"
        for _ in range(max_redirects + 1):
            try:
                validate_public_url(current)
            except LLMError as exc:
                raise FetchError(str(exc)) from exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FetchError("下载超过总时限")
            try:
                async with asyncio.timeout(remaining):
                    async with client.stream(
                        "GET", current, headers=request_headers
                    ) as response:
                        if response.status_code in _REDIRECTS:
                            location = response.headers.get("location")
                            if not location:
                                raise FetchError("重定向缺少 Location")
                            current = urljoin(current, location)
                            continue
                        if response.status_code != 200:
                            raise FetchError(
                                f"HTTP 状态码: {response.status_code}",
                                response.status_code,
                            )
                        try:
                            require_identity_encoding(response.headers)
                        except LLMError as exc:
                            raise FetchError(str(exc)) from exc
                        declared = _declared_length(response.headers)
                        if declared is not None and declared > max_bytes:
                            raise FetchError("下载超过大小上限")
                        data = bytearray()
                        async for chunk in response.aiter_bytes(
                            chunk_size=64 * 1024
                        ):
                            if len(data) + len(chunk) > max_bytes:
                                raise FetchError("下载超过大小上限")
                            data.extend(chunk)
                        content_type = response.headers.get(
                            "content-type", ""
                        )
                        charset = response.encoding or "utf-8"
                        return FetchResult(
                            data=bytes(data),
                            final_url=current,
                            content_type=content_type,
                            charset=charset,
                        )
            except TimeoutError as exc:
                raise FetchError("下载超过总时限") from exc
            except httpx.HTTPError as exc:
                raise FetchError(
                    f"网络请求失败: {type(exc).__name__}"
                ) from exc
    raise FetchError("重定向次数超过上限")


def _declared_length(headers: Mapping[str, str]) -> int | None:
    value = headers.get("content-length")
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def decode_text(result: FetchResult) -> str:
    return result.data.decode(result.charset, errors="replace")
