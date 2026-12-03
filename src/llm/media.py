"""Media Service：有界下载、格式签名校验与 TTL/LRU 缓存。"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from collections import OrderedDict
from dataclasses import dataclass
from io import BytesIO
from typing import Callable, Iterable, Mapping
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

from src.config import MediaSettings
from src.llm.pinned import PinnedTransport, is_public_ip
from src.llm.types import LLMError

_ALLOWED_MIME = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/heic",
    "image/heif",
    "image/avif",
}
_REDIRECTS = {301, 302, 303, 307, 308}


@dataclass(frozen=True)
class MediaBlob:
    data: bytes
    mime_type: str
    source_url: str


class MediaService:
    def __init__(
        self,
        settings: MediaSettings,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self._cache: OrderedDict[str, tuple[MediaBlob, float]] = OrderedDict()
        self._cache_bytes = 0
        self._semaphore = asyncio.Semaphore(settings.concurrency)
        self._client = client or httpx.AsyncClient(
            transport=PinnedTransport(),
            timeout=httpx.Timeout(settings.timeout),
            follow_redirects=False,
            trust_env=False,
            http2=False,
        )
        self._owns_client = client is None

    async def fetch(self, url: str) -> MediaBlob:
        cached = self._get(url)
        if cached is not None:
            return cached
        async with self._semaphore:
            cached = self._get(url)
            if cached is not None:
                return cached
            blob = await self._download(url)
            self._put(url, blob)
            return blob

    async def fetch_many(
        self, urls: Iterable[str], max_total_bytes: int | None = None
    ) -> list[MediaBlob]:
        unique = list(dict.fromkeys(urls))
        blobs = await asyncio.gather(*(self.fetch(url) for url in unique))
        total = sum(len(blob.data) for blob in blobs)
        limit = max_total_bytes or self.settings.max_agent_bytes
        if total > limit:
            raise LLMError("图片总量超过上限", category="media", retryable=False)
        return blobs

    async def _download(self, url: str) -> MediaBlob:
        current = url
        deadline = time.monotonic() + self.settings.timeout
        for _ in range(4):
            validate_public_url(current)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LLMError(
                    "图片下载超过总时限",
                    category="media",
                    retryable=True,
                )
            try:
                async with asyncio.timeout(remaining):
                    # 禁用自动压缩协商，并在读取正文前拒绝非 identity 编码，
                    # 避免 HTTPX 在解压阶段先行分配未受限的缓冲区。
                    async with self._client.stream(
                        "GET",
                        current,
                        headers={"Accept-Encoding": "identity"},
                    ) as response:
                        if response.status_code in _REDIRECTS:
                            location = response.headers.get("location")
                            if not location:
                                raise LLMError(
                                    "图片重定向缺少 Location",
                                    category="media",
                                )
                            current = urljoin(current, location)
                            continue
                        if response.status_code != 200:
                            raise LLMError(
                                f"图片下载失败: {response.status_code}",
                                category="media",
                                status=response.status_code,
                                retryable=response.status_code == 429
                                or response.status_code >= 500,
                            )
                        require_identity_encoding(response.headers)
                        declared = _declared_length(response.headers)
                        if (
                            declared is not None
                            and declared > self.settings.max_image_bytes
                        ):
                            raise LLMError(
                                "图片超过单图大小上限", category="media"
                            )
                        data = bytearray()
                        async for chunk in response.aiter_bytes(
                            chunk_size=64 * 1024
                        ):
                            if (
                                len(data) + len(chunk)
                                > self.settings.max_image_bytes
                            ):
                                raise LLMError(
                                    "图片超过单图大小上限", category="media"
                                )
                            data.extend(chunk)
                        mime_type = sniff_mime(bytes(data))
                        if mime_type is None or mime_type not in _ALLOWED_MIME:
                            raise LLMError(
                                "图片格式不在白名单", category="media"
                            )
                        validate_image_bytes(
                            bytes(data),
                            mime_type,
                            self.settings.max_image_bytes,
                        )
                        return MediaBlob(
                            data=bytes(data),
                            mime_type=mime_type,
                            source_url=current,
                        )
            except TimeoutError as exc:
                raise LLMError(
                    "图片下载超过总时限",
                    category="media",
                    retryable=True,
                ) from exc
            except httpx.HTTPError as exc:
                raise LLMError(
                    f"图片下载失败: {type(exc).__name__}",
                    category="media",
                    retryable=True,
                ) from exc
        raise LLMError("图片重定向次数超过上限", category="media")

    def _get(self, url: str) -> MediaBlob | None:
        item = self._cache.get(url)
        if item is None:
            return None
        blob, expires_at = item
        if self.clock() >= expires_at:
            self._cache.pop(url, None)
            self._cache_bytes -= len(blob.data)
            return None
        self._cache.move_to_end(url)
        return blob

    def _put(self, url: str, blob: MediaBlob) -> None:
        if len(blob.data) > self.settings.cache_bytes:
            return
        now = self.clock()
        self._drop_expired(now)
        existing = self._cache.pop(url, None)
        if existing is not None:
            self._cache_bytes -= len(existing[0].data)
        while self._cache and (
            len(self._cache) >= self.settings.cache_items
            or self._cache_bytes + len(blob.data) > self.settings.cache_bytes
        ):
            _, (old, _) = self._cache.popitem(last=False)
            self._cache_bytes -= len(old.data)
        self._cache[url] = (blob, now + self.settings.ttl)
        self._cache_bytes += len(blob.data)

    def _drop_expired(self, now: float) -> None:
        expired = [
            key
            for key, (_, expires_at) in self._cache.items()
            if now >= expires_at
        ]
        for key in expired:
            blob, _ = self._cache.pop(key)
            self._cache_bytes -= len(blob.data)

    def snapshot(self) -> dict[str, int]:
        return {
            "items": len(self._cache),
            "bytes": self._cache_bytes,
        }

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def validate_public_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise LLMError("图片 URL 非法", category="media") from exc
    if parsed.scheme not in {"http", "https"}:
        raise LLMError("图片 URL 只允许 HTTP(S)", category="media")
    if not parsed.hostname:
        raise LLMError("图片 URL 缺少主机", category="media")
    if parsed.username or parsed.password:
        raise LLMError("图片 URL 不允许 userinfo", category="media")
    if port is not None and not 1 <= port <= 65535:
        raise LLMError("图片 URL 端口非法", category="media")
    host = parsed.hostname.lower()
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".local"):
        raise LLMError("图片 URL 指向本地主机", category="media")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not is_public_ip(host):
        raise LLMError("图片 URL 指向非公网地址", category="media")


def _verify_image(data: bytes, mime_type: str) -> None:
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
        Image.DecompressionBombError,
    ) as exc:
        raise LLMError(
            f"图片解码失败: {mime_type}",
            category="media",
            retryable=False,
        ) from exc


def validate_image_bytes(data: bytes, mime_type: str, max_bytes: int) -> str:
    """统一的二进制图片准入：大小、签名与可解码性。

    返回实际签名类型；调用方不得仅依赖外部声明的 MIME。
    """

    if len(data) > max_bytes:
        raise LLMError("图片超过单图大小上限", category="media")
    actual = sniff_mime(data)
    if actual is None or actual not in _ALLOWED_MIME:
        raise LLMError("图片格式不在白名单", category="media")
    _verify_image(data, actual)
    return actual


def require_identity_encoding(headers: Mapping[str, str]) -> None:
    """拒绝非 identity 的 Content-Encoding。

    应用层的大小限制无法约束 HTTP 解压器内部缓冲区，因此 V1 直接
    要求服务器返回未压缩正文。
    """

    raw = headers.get("content-encoding", "")
    encodings = [item.strip().lower() for item in raw.split(",") if item.strip()]
    if any(item != "identity" for item in encodings):
        raise LLMError(
            "响应使用了不被接受的压缩编码", category="media"
        )


def _declared_length(headers: Mapping[str, str]) -> int | None:
    value = headers.get("content-length")
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def sniff_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in {b"heic", b"heix", b"hevc", b"hevx"}:
            return "image/heic"
        if brand in {b"mif1", b"msf1"}:
            return "image/heif"
        if brand in {b"avif", b"avis"}:
            return "image/avif"
    return None
