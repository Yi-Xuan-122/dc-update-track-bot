"""LLM Service：图片解析、重试、流式聚合与统一响应。"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any, AsyncIterator, Mapping

from src.config import LLMSettings
from src.core.diagnostics import (
    exception_chain_types,
    mark_logged,
    was_logged,
)
from src.llm.media import MediaService, validate_image_bytes
from src.llm.providers import create_provider, validate_provider_settings
from src.llm.transport import Transport, TransportConfig
from src.llm.types import (
    FinishReason,
    ImagePart,
    LLMDelta,
    LLMError,
    LLMProtocolError,
    LLMRequest,
    LLMResponse,
    Message,
    ThinkingPart,
    ToolCallAccumulator,
    ToolResultPart,
    Usage,
    assistant_message,
)

log = logging.getLogger(__name__)
_MAX_ATTEMPTS = 3
_MAX_BACKOFF = 30.0


class LLMService:
    def __init__(
        self,
        settings: LLMSettings,
        *,
        transport: Transport | None = None,
        media: MediaService | None = None,
        transport_config: TransportConfig | None = None,
        owns_media: bool = True,
    ) -> None:
        # 先完成无网络副作用的静态预检；失败时尚未创建 Transport，
        # 避免构造异常路径遗留长期 HTTP 客户端。
        validate_provider_settings(settings)
        self.settings = settings
        self.transport = transport or Transport(transport_config)
        self.media = media
        self._owns_media = owns_media
        self.provider = create_provider(settings, self.transport)
        self._owns_transport = transport is None
        self._active = 0
        self._closed = False
        self._idle = asyncio.Event()
        self._idle.set()

    async def _enter(self) -> None:
        if self._closed:
            raise LLMError(
                "LLM Service 已关闭", category="closed", retryable=False
            )
        self._active += 1
        self._idle.clear()

    async def _leave(self) -> None:
        self._active = max(0, self._active - 1)
        if self._active == 0:
            self._idle.set()

    async def complete(
        self, request: LLMRequest, *, attempts: int | None = None
    ) -> LLMResponse:
        await self._enter()
        try:
            return await self._complete_inner(request, attempts)
        finally:
            await self._leave()

    async def _complete_inner(
        self, request: LLMRequest, attempts: int | None = None
    ) -> LLMResponse:
        request.validate()
        resolved = await self._resolve_images(request)
        if request.stream or self.settings.stream:
            return await self._complete_stream(resolved, attempts)
        max_attempts = max(1, attempts or _MAX_ATTEMPTS)
        attempt = 0
        while True:
            attempt += 1
            try:
                response = await self.provider.complete(resolved)
                if response.finish_reason is FinishReason.UNKNOWN:
                    raise LLMProtocolError("LLM 响应缺少可识别的结束原因")
                return response
            except asyncio.CancelledError:
                raise
            except LLMError as exc:
                if not exc.retryable or attempt >= max_attempts:
                    raise
                delay = _delay(exc, attempt)
                log.warning(
                    "LLM 请求失败，准备重试 attempt=%s delay=%.2f category=%s",
                    attempt,
                    delay,
                    exc.category,
                    extra={"event": "llm_retry"},
                )
                await asyncio.sleep(delay)

    async def stream(self, request: LLMRequest) -> AsyncIterator[LLMDelta]:
        await self._enter()
        try:
            async for delta in self._stream_inner(request):
                yield delta
        finally:
            await self._leave()

    async def _stream_inner(self, request: LLMRequest) -> AsyncIterator[LLMDelta]:
        request.validate()
        resolved = await self._resolve_images(request)
        attempt = 0
        while True:
            attempt += 1
            emitted = False
            try:
                async for delta in self.provider.stream(resolved):
                    emitted = True
                    yield delta
                return
            except asyncio.CancelledError:
                raise
            except LLMError as exc:
                if emitted or not exc.retryable or attempt >= _MAX_ATTEMPTS:
                    raise
                await asyncio.sleep(_delay(exc, attempt))

    async def _complete_stream(
        self, request: LLMRequest, attempts: int | None = None
    ) -> LLMResponse:
        max_attempts = max(1, attempts or _MAX_ATTEMPTS)
        attempt = 0
        text_parts: list[str] = []
        usage = Usage()
        finish = FinishReason.UNKNOWN
        accumulator = ToolCallAccumulator()
        thinking_parts: list[ThinkingPart] = []
        native_blocks: list[tuple[int, Mapping[str, Any]]] = []
        while True:
            attempt += 1
            emitted = False
            try:
                async for delta in self.provider.stream(request):
                    emitted = True
                    if delta.text:
                        text_parts.append(delta.text)
                    if delta.thinking is not None:
                        thinking_parts.append(delta.thinking)
                    if delta.native_block is not None:
                        native_blocks.append(
                            (delta.native_index or 0, delta.native_block)
                        )
                    if delta.tool_call is not None:
                        accumulator.apply(delta.tool_call)
                    if delta.usage is not None:
                        usage = usage.merged(delta.usage)
                    if delta.finish_reason is not None:
                        finish = delta.finish_reason
                break
            except asyncio.CancelledError:
                raise
            except LLMError as exc:
                if emitted:
                    # 已收到部分流式内容时禁止重新拼接一次完整回答。
                    raise LLMError(
                        exc.message,
                        category=exc.category,
                        status=exc.status,
                        retryable=False,
                        retry_after=exc.retry_after,
                    ) from exc
                if not exc.retryable or attempt >= max_attempts:
                    raise
                await asyncio.sleep(_delay(exc, attempt))
        if finish is FinishReason.UNKNOWN:
            raise LLMProtocolError("流式响应未正常结束")
        if (
            usage.total_tokens is None
            and usage.input_tokens is not None
            and usage.output_tokens is not None
        ):
            usage = dataclasses.replace(
                usage, total_tokens=usage.input_tokens + usage.output_tokens
            )
        calls = accumulator.build()
        if calls and finish is FinishReason.COMPLETED:
            finish = FinishReason.TOOL_CALLS
        if finish is FinishReason.TOOL_CALLS and not calls:
            raise LLMProtocolError("流式响应声明工具调用但缺少工具数据")
        text = "".join(text_parts)
        native: dict[str, Any] = {}
        ordered = [block for _, block in sorted(native_blocks, key=lambda item: item[0])]
        if ordered:
            if self.provider.format_name == "anthropic":
                native = {"content": ordered}
            elif self.provider.format_name == "gemini":
                native = {"parts": ordered}
        assistant = assistant_message(text, calls)
        if thinking_parts:
            assistant = dataclasses.replace(
                assistant, parts=tuple(thinking_parts) + assistant.parts
            )
        if native:
            assistant = dataclasses.replace(assistant, native=native)
        return LLMResponse(
            text=text,
            tool_calls=calls,
            finish_reason=finish,
            usage=usage,
            assistant=assistant,
            native=native,
        )

    async def _resolve_images(self, request: LLMRequest) -> LLMRequest:
        if self.media is None:
            return request
        media = self.media
        limit = media.settings.max_agent_bytes
        total_bytes = 0

        async def resolve_image(image: ImagePart) -> ImagePart:
            nonlocal total_bytes
            source = "url" if image.url and image.data is None else "data"
            observed_bytes = len(image.data or b"")
            try:
                if image.url and image.data is None:
                    blob = await media.fetch(image.url)
                    observed_bytes = len(blob.data)
                    total_bytes += observed_bytes
                    if total_bytes > limit:
                        raise LLMProtocolError(
                            "单次请求图片总量超过上限",
                            stage="agent_budget",
                            reason="request_total",
                        )
                    return ImagePart(
                        data=blob.data,
                        mime_type=blob.mime_type,
                        label=image.label,
                    )
                if image.data is not None:
                    actual_mime = validate_image_bytes(
                        image.data,
                        image.mime_type,
                        media.settings.max_image_bytes,
                    )
                    observed_bytes = len(image.data)
                    total_bytes += observed_bytes
                    if total_bytes > limit:
                        raise LLMProtocolError(
                            "单次请求图片总量超过上限",
                            stage="agent_budget",
                            reason="request_total",
                        )
                    if actual_mime != image.mime_type:
                        return dataclasses.replace(image, mime_type=actual_mime)
                return image
            except LLMError as exc:
                stage = getattr(exc, "stage", None) or "media_fetch"
                reason = getattr(exc, "reason", None) or "fetch_failed"
                if not was_logged(exc):
                    log.warning(
                        "LLM 请求图片解析失败 stage=%s reason=%s error_code=%s "
                        "retryable=%s source=%s bytes=%s limit=%s",
                        stage,
                        reason,
                        exc.category,
                        exc.retryable,
                        source,
                        observed_bytes,
                        limit,
                        extra={
                            "event": "llm_image_resolution_failed",
                            "stage": stage,
                            "reason": reason,
                            "error_code": exc.category,
                            "retryable": exc.retryable,
                            "exception_type": type(exc).__name__,
                            "exception_chain": exception_chain_types(exc),
                            "source": source,
                            "bytes": observed_bytes,
                            "limit": limit,
                        },
                    )
                    mark_logged(exc)
                raise

        messages: list[Message] = []
        for message in request.messages:
            parts: list = []
            for part in message.parts:
                if isinstance(part, ImagePart):
                    parts.append(await resolve_image(part))
                elif isinstance(part, ToolResultPart):
                    images = tuple(
                        [await resolve_image(image) for image in part.result.images]
                    )
                    parts.append(
                        ToolResultPart(
                            dataclasses.replace(part.result, images=images)
                        )
                    )
                else:
                    parts.append(part)
            messages.append(
                Message(
                    role=message.role,
                    parts=tuple(parts),
                    native=message.native,
                )
            )
        return dataclasses.replace(request, messages=tuple(messages))

    async def close(self, timeout: float = 30.0) -> None:
        self._closed = True
        if self._active:
            try:
                await asyncio.wait_for(self._idle.wait(), timeout=timeout)
            except TimeoutError:
                log.warning(
                    "LLM Service 关闭等待超时",
                    extra={"event": "llm_close_timeout", "active": self._active},
                )
        if self._owns_transport:
            await self.transport.close()
        if self.media is not None and self._owns_media:
            await self.media.close()


def _delay(error: LLMError, attempt: int) -> float:
    if error.retry_after is not None:
        return min(max(0.0, error.retry_after), _MAX_BACKOFF)
    return min(2.0 ** (attempt - 1), _MAX_BACKOFF)
