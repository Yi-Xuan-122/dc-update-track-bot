"""Agent 决策循环：预算、原生 turn、Custom 工具与结构化结果。"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any

from src.agent.models import (
    TRANSITIONS,
    AgentError,
    AgentRequest,
    AgentResult,
    AgentState,
    InputSource,
)
from src.config import AgentSettings
from src.core.diagnostics import (
    exception_chain_types,
    mark_logged,
    was_logged,
)
from src.llm.media import media_failure_placeholder, validate_image_bytes
from src.llm.service import LLMService
from src.llm.types import (
    ContentPart,
    FinishReason,
    ImagePart,
    LLMError,
    LLMRequest,
    LLMResponse,
    Message,
    Role,
    TextPart,
    ToolDeclaration,
    ToolCall,
    ToolResultPart,
    Usage,
    tool_result_message,
)
from src.tools.custom_parser import parse_custom_tool
from src.tools.models import (
    ToolContext,
    ToolResultRecord,
    ToolSnapshot,
    ToolStatus,
    image_label,
)
from src.tools.runtime import ToolRuntime

log = logging.getLogger(__name__)


class AgentService:
    def __init__(
        self,
        llm: LLMService,
        tools: ToolRuntime,
        settings: AgentSettings,
    ) -> None:
        self.llm = llm
        self.tools = tools
        self.settings = settings
        self._global = asyncio.Semaphore(settings.max_global_agents)
        self._users: dict[int, int] = {}
        self._lock = asyncio.Lock()
        self._active = 0
        self.cancelled = 0
        self._idle = asyncio.Event()
        self._idle.set()

    async def run(
        self, request: AgentRequest, context: ToolContext
    ) -> AgentResult:
        self._active += 1
        self._idle.clear()
        acquired = False
        deadline = time.monotonic() + self.settings.total_timeout
        try:
            try:
                await self._acquire(context.user_id, deadline)
                acquired = True
            except AgentError as exc:
                target = (
                    AgentState.TIMEOUT
                    if exc.code == "agent_timeout"
                    else AgentState.FAILED
                )
                return self._result(
                    AgentState.PREPARING,
                    target,
                    usage=Usage(),
                    rounds=0,
                    calls=0,
                    records=[],
                    error_code=exc.code,
                    message=exc.message,
                )
            return await self._run_inner(request, context, deadline)
        except asyncio.CancelledError:
            # 取消必须继续传播；只记录终止观测，不返回伪造的结果。
            self.cancelled += 1
            log.info(
                "Agent 被取消 agent=%s",
                context.agent_id,
                extra={"event": "agent_cancelled"},
            )
            raise
        finally:
            if acquired:
                await self._release(context.user_id)
            self._active = max(0, self._active - 1)
            if self._active == 0:
                self._idle.set()

    async def wait_idle(self, timeout: float = 30.0) -> bool:
        if self._active == 0:
            return True
        try:
            await asyncio.wait_for(self._idle.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def _acquire(self, user_id: int, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AgentError("Agent 总时限已到", code="agent_timeout")
        try:
            # 排队只受 Agent 总时限约束；request_timeout 只约束单次模型请求，
            # 不能把等待全局并发配额的时间提前截断。
            async with asyncio.timeout(remaining):
                await self._global.acquire()
        except TimeoutError as exc:
            if time.monotonic() >= deadline:
                raise AgentError("Agent 总时限已到", code="agent_timeout") from exc
            raise AgentError("Agent 全局并发已满", code="agent_global_limit") from exc
        try:
            async with self._lock:
                current = self._users.get(user_id, 0)
                if current >= self.settings.max_user_agents:
                    raise AgentError(
                        "单用户 Agent 并发已满", code="agent_user_limit"
                    )
                self._users[user_id] = current + 1
        except BaseException:
            # 取消或任何异常都必须归还已取得的全局配额。
            self._global.release()
            raise

    async def _release(self, user_id: int) -> None:
        async with self._lock:
            current = self._users.get(user_id, 0)
            if current <= 1:
                self._users.pop(user_id, None)
            else:
                self._users[user_id] = current - 1
        self._global.release()

    async def _run_inner(
        self, request: AgentRequest, context: ToolContext, deadline: float
    ) -> AgentResult:
        started = time.monotonic()
        mode = request.tool_mode
        if mode not in {"native", "custom", "disabled"}:
            raise AgentError("未知工具模式", code="invalid_tool_mode")
        agent_id = context.agent_id or uuid.uuid4().hex
        context = replace(
            context,
            agent_id=agent_id,
            snapshot_id=uuid.uuid4().hex,
        )
        visible = (
            request.tool_definitions
            if request.tool_definitions is not None
            else (
                self.tools.visible(context, self.settings.max_visible_tools)
                if mode != "disabled"
                else ()
            )
        )
        snapshot_for = getattr(self.tools, "snapshot_for", None)
        snapshot = (
            snapshot_for(visible)
            if snapshot_for is not None
            else ToolSnapshot(
                versions=tuple(
                    sorted((item.name, item.version) for item in visible)
                ),
                names=frozenset(item.name for item in visible),
            )
        )
        definitions = visible if mode == "native" else ()
        tools = tuple(
            ToolDeclaration(
                name=item.name,
                description=item.description,
                parameters=item.input_schema,
            )
            for item in definitions
        )
        usage = Usage()
        usage_started = False
        records: list[ToolResultRecord] = []
        rounds = 0
        calls = 0
        budget = _RetryBudget(self.settings.extra_retries)
        max_rounds = min(request.max_rounds, self.settings.max_tool_rounds)
        max_calls = min(request.max_calls, self.settings.max_tool_calls)
        state = AgentState.PREPARING
        image_limit = self._image_budget()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return self._result(
                state,
                AgentState.TIMEOUT,
                usage=usage,
                rounds=0,
                calls=0,
                records=records,
                error_code="agent_timeout",
            )
        try:
            async with asyncio.timeout(remaining):
                resolved, image_base_bytes, effective_input = (
                    await self._resolve_initial_images(
                        request.messages,
                        image_limit,
                        optional=request.optional_images,
                        agent_id=agent_id,
                        input_source=request.input_source,
                    )
                )
        except TimeoutError:
            return self._result(
                state,
                AgentState.TIMEOUT,
                usage=usage,
                rounds=0,
                calls=0,
                records=records,
                error_code="agent_timeout",
            )
        except LLMError as exc:
            stage = getattr(exc, "stage", None) or "media_fetch"
            reason = getattr(exc, "reason", None) or "fetch_failed"
            log.warning(
                "Agent 初始图片解析失败 agent=%s stage=%s reason=%s "
                "error_code=%s retryable=%s elapsed_ms=%s",
                agent_id,
                stage,
                reason,
                exc.category,
                exc.retryable,
                int((time.monotonic() - started) * 1000),
                extra={
                    "event": "agent_initial_media_failed",
                    "agent_id": agent_id,
                    "stage": stage,
                    "reason": reason,
                    "error_code": exc.category,
                    "retryable": exc.retryable,
                    "exception_type": type(exc).__name__,
                    "exception_chain": exception_chain_types(exc),
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
            )
            return self._result(
                state,
                AgentState.FAILED,
                usage=usage,
                rounds=0,
                calls=0,
                records=records,
                error_code=exc.category,
                message=exc.message,
            )
        if image_base_bytes > image_limit:
            log.warning(
                "Agent 初始图片预算超限 agent=%s bytes=%s limit=%s",
                agent_id,
                image_base_bytes,
                image_limit,
                extra={
                    "event": "agent_initial_media_budget",
                    "agent_id": agent_id,
                    "stage": "agent_budget",
                    "reason": "initial_total",
                    "bytes": image_base_bytes,
                    "limit": image_limit,
                },
            )
            return self._result(
                state,
                AgentState.FAILED,
                usage=usage,
                rounds=0,
                calls=0,
                records=records,
                error_code="media_budget",
                message="初始上下文图片超过上限",
            )
        if request.optional_images and not effective_input:
            # 图片全部失败时只剩占位文本，不得把占位符当作业务输入。
            source = request.input_source
            if source is None:
                reason = "media_failure_only"
            elif not source.has_business_text:
                reason = "no_business_text"
            else:
                reason = "source_text_unavailable"
            log.warning(
                "Agent 当前请求没有有效业务输入 agent=%s",
                agent_id,
                extra={
                    "event": "agent_empty_input",
                    "agent_id": agent_id,
                    "stage": "initial_input",
                    "reason": reason,
                },
            )
            return self._result(
                state,
                AgentState.FAILED,
                usage=usage,
                rounds=0,
                calls=0,
                records=records,
                error_code="empty_input",
                message="当前消息没有有效内容",
            )
        messages = list(resolved)
        state = _advance(state, AgentState.REQUESTING)

        for round_index in range(1, max_rounds + 1):
            rounds = round_index
            if time.monotonic() >= deadline:
                return self._result(
                    state,
                    AgentState.TIMEOUT,
                    usage=usage,
                    rounds=rounds,
                    calls=calls,
                    records=records,
                    error_code="agent_timeout",
                )
            llm_request = LLMRequest(
                messages=tuple(messages),
                system=request.system,
                tools=tools,
                stream=request.stream,
                stop_sequences=request.stop_sequences,
            )
            try:
                response = await self._complete(llm_request, deadline, budget)
            except asyncio.CancelledError:
                raise
            except AgentError as exc:
                target = (
                    AgentState.TIMEOUT
                    if exc.code == "agent_timeout"
                    else AgentState.FAILED
                )
                return self._result(
                    state,
                    target,
                    usage=usage,
                    rounds=rounds,
                    calls=calls,
                    records=records,
                    error_code=exc.code,
                    message=exc.message,
                )
            except LLMError as exc:
                stage = getattr(exc, "stage", None) or "llm_request"
                reason = getattr(exc, "reason", None)
                log.warning(
                    "Agent LLM 请求失败 agent=%s round=%s stage=%s reason=%s "
                    "error_code=%s status=%s retryable=%s elapsed_ms=%s",
                    agent_id,
                    rounds,
                    stage,
                    reason,
                    exc.category,
                    exc.status,
                    exc.retryable,
                    int((time.monotonic() - started) * 1000),
                    extra={
                        "event": "agent_llm_request_failed",
                        "agent_id": agent_id,
                        "stage": stage,
                        "reason": reason,
                        "field": getattr(exc, "field", None),
                        "error_code": exc.category,
                        "http_status": exc.status,
                        "retryable": exc.retryable,
                        "exception_type": type(exc).__name__,
                        "exception_chain": exception_chain_types(exc),
                        "elapsed_ms": int((time.monotonic() - started) * 1000),
                    },
                )
                return self._result(
                    state,
                    AgentState.FAILED,
                    usage=usage,
                    rounds=rounds,
                    calls=calls,
                    records=records,
                    error_code=exc.category,
                    message=exc.message,
                )
            if usage_started:
                usage = usage.added(response.usage)
            else:
                # 第一轮直接采用其完整快照；后续轮次逐字段累加，
                # 任一轮缺失的字段保持未知。
                usage = response.usage
                usage_started = True
            state = _advance(state, AgentState.PROCESSING)

            # 不完整、异常结束或冲突的响应不得触发实际工具执行。
            if response.finish_reason in {
                FinishReason.BLOCKED,
                FinishReason.MAX_TOKENS,
                FinishReason.UNKNOWN,
            }:
                return self._result(
                    state,
                    AgentState.FAILED,
                    usage=usage,
                    rounds=rounds,
                    calls=calls,
                    records=records,
                    text=response.text,
                    finish_reason=response.finish_reason,
                    error_code="blocked_or_truncated",
                )
            if response.tool_calls and response.finish_reason not in {
                FinishReason.TOOL_CALLS,
                FinishReason.COMPLETED,
            }:
                return self._result(
                    state,
                    AgentState.FAILED,
                    usage=usage,
                    rounds=rounds,
                    calls=calls,
                    records=records,
                    text=response.text,
                    finish_reason=response.finish_reason,
                    error_code="invalid_tool_response",
                )

            if response.tool_calls:
                if time.monotonic() >= deadline:
                    return self._result(
                        state,
                        AgentState.TIMEOUT,
                        usage=usage,
                        rounds=rounds,
                        calls=calls,
                        records=records,
                        error_code="agent_timeout",
                    )
                if mode != "native":
                    return self._result(
                        state,
                        AgentState.FAILED,
                        usage=usage,
                        rounds=rounds,
                        calls=calls,
                        records=records,
                        error_code="unexpected_native_tool_call",
                    )
                messages.append(response.assistant)
                state = _advance(state, AgentState.TOOL_VALIDATION)
                state = _advance(state, AgentState.TOOL_EXECUTION)
                batch: list[ToolResultRecord | None] = [None] * len(
                    response.tool_calls
                )
                pending: list[tuple[int, ToolCall]] = []
                for index, call in enumerate(response.tool_calls):
                    calls += 1
                    if calls > max_calls:
                        batch[index] = _limit_record(call)
                    else:
                        pending.append((index, call))
                if pending:
                    executed = await self._execute_tool_batch(
                        [call for _, call in pending],
                        context,
                        snapshot,
                        deadline,
                        existing=records,
                        base_bytes=image_base_bytes,
                    )
                    for (index, _), record in zip(pending, executed):
                        batch[index] = record
                    # 总时限在批次中途到达时，未执行的调用仍必须有结构化结果。
                    for index, call in pending[len(executed) :]:
                        batch[index] = _not_started_record(call)
                completed = [record for record in batch if record is not None]
                records.extend(completed)
                state = _advance(state, AgentState.TOOL_RESULT)
                messages.append(
                    tool_result_message(
                        tuple(record.to_llm_result() for record in completed)
                    )
                )
                if time.monotonic() >= deadline:
                    return self._result(
                        state,
                        AgentState.TIMEOUT,
                        usage=usage,
                        rounds=rounds,
                        calls=calls,
                        records=records,
                        error_code="agent_timeout",
                    )
                state = _advance(state, AgentState.REQUESTING)
                continue

            if mode == "custom":
                parsed = parse_custom_tool(response.text)
                if parsed is not None:
                    messages.append(
                        Message(
                            role=Role.ASSISTANT,
                            parts=(TextPart(parsed.model_text),),
                        )
                    )
                    if parsed.error:
                        calls += 1
                        if calls > max_calls:
                            return self._result(
                                state,
                                AgentState.LIMIT_REACHED,
                                usage=usage,
                                rounds=rounds,
                                calls=calls,
                                records=records,
                                error_code="agent_call_limit",
                            )
                        messages.append(
                            Message(
                                role=Role.USER,
                                parts=(
                                    TextPart(_custom_error(parsed.error)),
                                ),
                            )
                        )
                        if request.tool_retry_prefix_prompt:
                            messages.append(
                                Message(
                                    role=Role.ASSISTANT,
                                    parts=(
                                        TextPart(
                                            request.tool_retry_prefix_prompt
                                        ),
                                    ),
                                )
                            )
                        state = _advance(state, AgentState.REQUESTING)
                        continue
                    assert parsed.call is not None
                    state = _advance(state, AgentState.TOOL_VALIDATION)
                    calls += 1
                    # 与 Native 模式一致：进入实际执行前进入 TOOL_EXECUTION。
                    state = _advance(state, AgentState.TOOL_EXECUTION)
                    if calls > max_calls:
                        record = _limit_record(parsed.call)
                    else:
                        record = await self._execute_tool(
                            parsed.call, context, snapshot, deadline
                        )
                    record = self._admit_batch_images(
                        records, [record], image_base_bytes
                    )[0]
                    records.append(record)
                    if time.monotonic() >= deadline:
                        return self._result(
                            state,
                            AgentState.TIMEOUT,
                            usage=usage,
                            rounds=rounds,
                            calls=calls,
                            records=records,
                            error_code="agent_timeout",
                        )
                    parts: list[ContentPart] = [
                        TextPart(
                            _custom_result(record, calls, max_calls)
                        )
                    ]
                    parts.extend(record.images)
                    messages.append(
                        Message(role=Role.USER, parts=tuple(parts))
                    )
                    if request.prefix_prompt:
                        messages.append(
                            Message(
                                role=Role.ASSISTANT,
                                parts=(TextPart(request.prefix_prompt),),
                            )
                        )
                    state = _advance(state, AgentState.TOOL_RESULT)
                    state = _advance(state, AgentState.REQUESTING)
                    continue

            if response.finish_reason is FinishReason.CONTINUATION_REQUIRED:
                # Anthropic pause_turn 等要求继续原生轮次；保留 assistant
                # native content（含服务端工具块）并消耗一轮预算。
                messages.append(response.assistant)
                state = _advance(state, AgentState.REQUESTING)
                continue

            if response.finish_reason is FinishReason.TOOL_CALLS:
                return self._result(
                    state,
                    AgentState.FAILED,
                    usage=usage,
                    rounds=rounds,
                    calls=calls,
                    records=records,
                    finish_reason=response.finish_reason,
                    error_code="tool_calls_missing",
                )

            text = response.text
            state = _advance(state, AgentState.RESPONDING)
            return self._result(
                state,
                AgentState.COMPLETED,
                usage=usage,
                rounds=rounds,
                calls=calls,
                records=records,
                text=text,
                finish_reason=response.finish_reason,
            )

        return self._result(
            state,
            AgentState.LIMIT_REACHED,
            usage=usage,
            rounds=rounds,
            calls=calls,
            records=records,
            error_code="agent_round_limit",
        )

    def _result(
        self,
        current: AgentState,
        target: AgentState,
        *,
        usage: Usage,
        rounds: int,
        calls: int,
        records: list[ToolResultRecord],
        text: str = "",
        finish_reason: FinishReason = FinishReason.UNKNOWN,
        error_code: str | None = None,
        message: str = "",
    ) -> AgentResult:
        """统一终止入口：先验证状态转移，再构造结果。"""

        state = _advance(current, target)
        return AgentResult(
            state=state,
            text=text,
            usage=usage,
            finish_reason=finish_reason,
            rounds=rounds,
            tool_calls=calls,
            tool_results=tuple(records),
            error_code=error_code,
            message=message,
        )

    async def _resolve_initial_images(
        self,
        messages: tuple[Message, ...],
        limit: int,
        *,
        optional: bool = False,
        agent_id: str = "",
        input_source: InputSource | None = None,
    ) -> tuple[tuple[Message, ...], int, bool]:
        """解析初始上下文中的 URL 图片，并返回实际字节数。

        ``optional=True`` 表示这些图片只是聊天上下文的一部分：可预期的
        Media 失败替换为同位置的文本占位，其他内容继续处理。整体超时、
        取消、MemoryError 与非预期内部异常仍然向上传播。

        ``input_source`` 非空时按触发消息来源判断当前输入是否有效，
        历史上下文与系统生成的描述不参与该判断；为空时保持既有语义。
        """

        media = getattr(self.llm, "media", None)
        media_settings = getattr(media, "settings", None)
        max_image_bytes = getattr(media_settings, "max_image_bytes", None)
        total = 0
        skipped = 0
        budget_skipped = 0
        last_user_index: int | None = None
        for index, message in enumerate(messages):
            if message.role is Role.USER:
                last_user_index = index
        original_text_flags = [
            any(
                isinstance(part, TextPart) and part.text.strip()
                for part in message.parts
            )
            for message in messages
        ]
        # 没有用户消息时不适用本轮空输入检查。
        effective_user_input = last_user_index is None

        def log_skipped(exc: LLMError) -> None:
            """同一次失败只输出一条 Warning，具体诊断由底层模块负责。"""

            if was_logged(exc):
                return
            stage = getattr(exc, "stage", None) or "media_fetch"
            reason = getattr(exc, "reason", None) or "fetch_failed"
            log.warning(
                "Agent 跳过不可用图片 agent=%s stage=%s reason=%s "
                "error_code=%s retryable=%s",
                agent_id,
                stage,
                reason,
                exc.category,
                exc.retryable,
                extra={
                    "event": "agent_media_skipped",
                    "agent_id": agent_id or None,
                    "stage": stage,
                    "reason": reason,
                    "error_code": exc.category,
                    "retryable": exc.retryable,
                    "exception_type": type(exc).__name__,
                    "exception_chain": exception_chain_types(exc),
                },
            )
            mark_logged(exc)

        async def resolve(image: ImagePart) -> ImagePart | TextPart:
            nonlocal total, skipped, budget_skipped
            if image.url and image.data is None:
                if media is None:
                    if not optional:
                        return image
                    skipped += 1
                    placeholder = "[图片不可用：加载失败]"
                    return TextPart(placeholder)
                try:
                    blob = await media.fetch(image.url)
                except LLMError as exc:
                    if not optional:
                        raise
                    skipped += 1
                    log_skipped(exc)
                    return TextPart(media_failure_placeholder(exc))
                data = blob.data
                mime_type = blob.mime_type
                # MediaService.fetch 返回前已完成大小、签名与解码校验。
                prevalidated = True
            else:
                data = image.data or b""
                mime_type = image.mime_type
                prevalidated = False

            if optional and not prevalidated and max_image_bytes is not None:
                try:
                    mime_type = validate_image_bytes(
                        data, mime_type, int(max_image_bytes)
                    )
                except LLMError as exc:
                    skipped += 1
                    log_skipped(exc)
                    return TextPart(media_failure_placeholder(exc))

            size = len(data)
            if total + size > limit:
                if not optional:
                    raise LLMError(
                        "初始上下文图片超过上限", category="media"
                    )
                # 预算不足只跳过当前图片；后续更小的图片仍可纳入。
                skipped += 1
                budget_skipped += 1
                return TextPart("[图片不可用：超出图片预算]")
            total += size
            return ImagePart(
                data=data,
                mime_type=mime_type,
                label=image.label,
            )

        resolved: list[Message] = []
        for index, message in enumerate(messages):
            parts: list[Any] = []
            for part in message.parts:
                if isinstance(part, ImagePart):
                    parts.append(await resolve(part))
                elif isinstance(part, ToolResultPart):
                    kept: list[ImagePart] = []
                    notes: list[str] = []
                    for image in part.result.images:
                        item = await resolve(image)
                        if isinstance(item, ImagePart):
                            kept.append(item)
                        else:
                            notes.append(item.text)
                    content = part.result.content
                    if notes:
                        content = (
                            content + "\n" if content else ""
                        ) + "\n".join(notes)
                    parts.append(
                        ToolResultPart(
                            replace(
                                part.result,
                                images=tuple(kept),
                                content=content,
                            )
                        )
                    )
                else:
                    parts.append(part)
            resolved.append(
                Message(
                    role=message.role,
                    parts=tuple(parts),
                    native=message.native,
                )
            )
            if input_source is None and index == last_user_index:
                # 原始文字不因图片失败而消失；成功图片按 ImagePart 计数。
                effective_user_input = original_text_flags[index] or any(
                    isinstance(part, ImagePart) for part in parts
                )
        if input_source is not None:
            # 结构化来源优先：只统计触发消息自身的真实文本与成功图片，
            # 历史上下文与系统生成的描述不参与判断。
            effective_user_input = _source_is_effective(input_source, resolved)
        if budget_skipped:
            log.warning(
                "Agent 初始图片预算不足，已跳过 agent=%s count=%s used=%s limit=%s",
                agent_id,
                budget_skipped,
                total,
                limit,
                extra={
                    "event": "agent_media_budget_skipped",
                    "agent_id": agent_id or None,
                    "stage": "agent_budget",
                    "reason": "initial_total",
                    "skipped_count": budget_skipped,
                    "used_bytes": total,
                    "limit": limit,
                },
            )
        if skipped:
            log.info(
                "Agent 已跳过不可用图片 agent=%s count=%s",
                agent_id,
                skipped,
                extra={
                    "event": "agent_media_skipped_summary",
                    "agent_id": agent_id or None,
                    "skipped_count": skipped,
                    "budget_skipped": budget_skipped,
                },
            )
        return tuple(resolved), total, effective_user_input

    async def _execute_tool(self, call: ToolCall, context: ToolContext, snapshot: ToolSnapshot, deadline: float) -> ToolResultRecord:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # 确定尚未进入执行，不得标记为副作用未知。
            return _not_started_record(call)
        try:
            async with asyncio.timeout(remaining):
                return await self.tools.execute(call, context, snapshot)
        except TimeoutError:
            # 外层总时限到达；查询 ToolRuntime 是否已经发出副作用请求。
            consume = getattr(self.tools, "consume_cancelled_started", None)
            scope = context.snapshot_id or context.agent_id
            if consume is None:
                started = False
            else:
                try:
                    started = bool(consume(call.id, scope))
                except TypeError:
                    started = bool(consume(call.id))
            if not started:
                return _not_started_record(call)
            return _deadline_record(call, self._tool_is_read_only(call.name))

    def _image_budget(self) -> int:
        media = getattr(self.llm, "media", None)
        settings = getattr(media, "settings", None)
        return int(getattr(settings, "max_agent_bytes", 32 * 1024 * 1024))

    def _admit_batch_images(
        self,
        existing: list[ToolResultRecord],
        batch: list[ToolResultRecord],
        base_bytes: int = 0,
    ) -> list[ToolResultRecord]:
        """在结果进入 Agent 前检查单 Agent 累计图片预算。"""

        limit = self._image_budget()
        used = base_bytes + sum(_image_bytes(record) for record in existing)
        admitted: list[ToolResultRecord] = []
        for record in batch:
            kept: list[Any] = []
            rejected: dict[str, str] = {}
            # 若该记录尚未经过 ToolRuntime 准入，先在当前原始顺序上
            # 固化默认标签，再执行累计预算裁剪。
            images = tuple(
                image
                if getattr(image, "label", "")
                else replace(image, label=image_label(image, index))
                for index, image in enumerate(record.images)
            )
            for index, image in enumerate(images):
                label = image_label(image, index)
                size = len(image.data or b"")
                if size > 0 and used + size > limit:
                    rejected[label] = "agent_budget"
                    continue
                used += size
                kept.append(image)
            content = _render_admitted_image_markers(
                record.content, tuple(kept), rejected
            )
            if rejected:
                log.warning(
                    "Agent 图片预算拒绝 rejected=%s used=%s limit=%s",
                    len(rejected),
                    used,
                    limit,
                    extra={
                        "event": "agent_image_budget_rejected",
                        "stage": "agent_budget",
                        "reason": "tool_result",
                        "rejected_count": len(rejected),
                        "used_bytes": used,
                        "limit": limit,
                    },
                )
                content += "\n[images rejected: " + ", ".join(
                    f"{label}: {reason}"
                    for label, reason in rejected.items()
                ) + "]"
            record = replace(
                record,
                images=tuple(kept),
                content=content,
            )
            admitted.append(record)
        return admitted

    def _tool_is_read_only(self, name: str) -> bool:
        checker = getattr(self.tools, "is_read_only", None)
        if checker is None:
            return False
        try:
            return bool(checker(name))
        except Exception:
            return False

    async def _execute_tool_batch(
        self,
        calls: list[ToolCall],
        context: ToolContext,
        snapshot: ToolSnapshot,
        deadline: float,
        *,
        existing: list[ToolResultRecord],
        base_bytes: int,
    ) -> list[ToolResultRecord]:
        # 默认严格串行；只有全部调用都是明确并发安全的只读工具时才并发。
        can_parallel = getattr(self.tools, "can_parallel", lambda _name: False)
        parallel = (
            len(calls) > 1
            and max(1, self.tools.settings.agent_concurrency) > 1
            and all(can_parallel(call.name) for call in calls)
        )
        if not parallel:
            serial_results: list[ToolResultRecord] = []
            admitted = list(existing)
            for call in calls:
                record = await self._execute_tool(
                    call, context, snapshot, deadline
                )
                # 串行路径在取得每个结果后立即完成图片准入。
                record = self._admit_batch_images(
                    admitted, [record], base_bytes
                )[0]
                admitted.append(record)
                serial_results.append(record)
                if time.monotonic() >= deadline:
                    # 保留已完成的记录；未执行的调用由调用方填充超时结果。
                    break
            return serial_results

        concurrency = max(1, self.tools.settings.agent_concurrency)
        semaphore = asyncio.Semaphore(concurrency)
        admitted = list(existing)

        async def one(
            index: int, call: ToolCall
        ) -> tuple[int, ToolResultRecord]:
            async with semaphore:
                record = await self._execute_tool(
                    call, context, snapshot, deadline
                )
                # 在协程返回前完成准入，Task 只保存裁剪后的结果。
                record = self._admit_batch_images(
                    admitted, [record], base_bytes
                )[0]
                admitted.append(record)
            return index, record

        tasks = [
            asyncio.create_task(one(index, call))
            for index, call in enumerate(calls)
        ]
        parallel_results: list[ToolResultRecord | None] = [None] * len(calls)
        pending = set(tasks)
        try:
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    index, record = task.result()
                    parallel_results[index] = record
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return [
            record for record in parallel_results if record is not None
        ]

    async def _complete(
        self,
        request: LLMRequest,
        deadline: float,
        budget: "_RetryBudget",
    ) -> LLMResponse:
        base_attempts = max(1, self.settings.attempts)
        used_in_request = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentError("Agent 总时限已到", code="agent_timeout")
            used_in_request += 1
            try:
                async with asyncio.timeout(
                    min(remaining, self.settings.request_timeout)
                ):
                    # Provider 内部不再重试；由 Agent 统一计量实际请求
                    # 次数，避免 attempts × extra_retries 放大。
                    return await self.llm.complete(request, attempts=1)
            except asyncio.CancelledError:
                raise
            except TimeoutError as exc:
                raise AgentError("Agent 请求超时", code="agent_timeout") from exc
            except LLMError as exc:
                if not exc.retryable:
                    raise
                if used_in_request >= base_attempts:
                    if budget.remaining <= 0:
                        raise
                    budget.remaining -= 1
                    used = base_attempts + (
                        self.settings.extra_retries - budget.remaining
                    )
                else:
                    used = used_in_request
                delay = _retry_delay(exc, used)
                remaining = deadline - time.monotonic()
                if remaining <= delay:
                    raise AgentError("Agent 总时限已到", code="agent_timeout") from exc
                await asyncio.sleep(delay)


_IMAGE_MARKER = re.compile(r"\[image:([A-Za-z0-9_.-]+)\]")


def _render_admitted_image_markers(
    content: str,
    images: tuple[ImagePart, ...],
    rejected: dict[str, str],
) -> str:
    """在累计预算检查后渲染工具正文中的图片占位标记。"""

    accepted = {
        image_label(image, index) for index, image in enumerate(images)
    }

    def replace(match: re.Match[str]) -> str:
        label = match.group(1)
        if label in accepted:
            return "attached"
        return f"not provided ({rejected.get(label, 'unavailable')})"

    return _IMAGE_MARKER.sub(replace, content)


@dataclass
class _RetryBudget:
    remaining: int


def _retry_delay(error: LLMError, used: int) -> float:
    """优先尊重上游 Retry-After，缺失时使用有上限的指数退避。"""

    if error.retry_after is not None:
        return max(0.0, error.retry_after)
    return min(2.0 ** (used - 1), 30.0)


def _image_bytes(record: ToolResultRecord) -> int:
    return sum(len(image.data or b"") for image in record.images)


def _source_is_effective(
    source: InputSource, messages: list[Message]
) -> bool:
    """按触发消息来源判断当前输入是否仍然有效。"""

    index = source.message_index
    if index < 0 or index >= len(messages):
        return False
    return source.is_effective(messages[index].parts)


def _advance(current: AgentState, target: AgentState) -> AgentState:
    if target is current:
        return current
    if target not in TRANSITIONS.get(current, frozenset()):
        raise AgentError(
            f"非法 Agent 状态转换: {current.value} -> {target.value}",
            code="invalid_agent_state",
        )
    return target


def _limit_record(call: ToolCall) -> ToolResultRecord:
    return ToolResultRecord(
        call_id=call.id,
        name=call.name,
        status=ToolStatus.LIMIT_EXCEEDED,
        content="Error: tool_call_limit",
        error_code="tool_call_limit",
        provider_id=call.provider_id,
    )


def _deadline_record(call: ToolCall, read_only: bool) -> ToolResultRecord:
    return ToolResultRecord(
        call_id=call.id,
        name=call.name,
        status=(
            ToolStatus.TIMEOUT if read_only else ToolStatus.OUTCOME_UNKNOWN
        ),
        content="Error: agent_timeout",
        error_code="agent_timeout",
        provider_id=call.provider_id,
    )


def _not_started_record(call: ToolCall) -> ToolResultRecord:
    return ToolResultRecord(
        call_id=call.id,
        name=call.name,
        status=ToolStatus.TIMEOUT,
        content="Error: agent_timeout_before_start",
        error_code="agent_timeout",
        provider_id=call.provider_id,
    )


def _custom_error(error: str) -> str:
    return (
        "[System]: 工具调用语法解析失败。\n"
        f"原因: {error}\n"
        '提示: 请严格遵循 "key"=value 格式。字符串须加双引号，'
        "数组须使用标准 JSON 的方括号 [] 格式。"
    )


def _custom_result(
    record: ToolResultRecord, current: int, maximum: int
) -> str:
    notice = (
        "这是最后一轮调用机会，请立即整合现有信息给出最终结论，严禁再次调用工具。"
        if current >= maximum
        else "请根据以上客观数据继续任务或继续下一个工具调用。"
    )
    return (
        "[System]:【【【\n"
        f'notify : "工具 {record.name} 执行完毕。\n'
        f'结果数据: {record.content}"\n'
        f"当前调用轮数:{current}/{maximum}\n"
        f'Notice: "{notice}"\n'
        "】】】"
    )
