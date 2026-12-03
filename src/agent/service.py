"""Agent 决策循环：预算、原生 turn、Custom 工具与结构化结果。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import replace

from src.agent.models import (
    TRANSITIONS,
    AgentError,
    AgentRequest,
    AgentResult,
    AgentState,
)
from src.config import AgentSettings
from src.llm.service import LLMService
from src.llm.types import (
    FinishReason,
    LLMError,
    LLMRequest,
    LLMResponse,
    Message,
    Role,
    TextPart,
    ToolDeclaration,
    ToolCall,
    Usage,
    tool_result_message,
)
from src.tools.custom_parser import parse_custom_tool
from src.tools.models import (
    ToolContext,
    ToolResultRecord,
    ToolSnapshot,
    ToolStatus,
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
        self._idle = asyncio.Event()
        self._idle.set()

    async def run(
        self, request: AgentRequest, context: ToolContext
    ) -> AgentResult:
        self._active += 1
        self._idle.clear()
        acquired = False
        try:
            await self._acquire(context.user_id)
            acquired = True
            return await self._run_inner(request, context)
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

    async def _acquire(self, user_id: int) -> None:
        try:
            async with asyncio.timeout(self.settings.request_timeout):
                await self._global.acquire()
        except TimeoutError as exc:
            raise AgentError("Agent 全局并发已满", code="agent_global_limit") from exc
        try:
            async with self._lock:
                current = self._users.get(user_id, 0)
                if current >= self.settings.max_user_agents:
                    raise AgentError(
                        "单用户 Agent 并发已满", code="agent_user_limit"
                    )
                self._users[user_id] = current + 1
        except Exception:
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
        self, request: AgentRequest, context: ToolContext
    ) -> AgentResult:
        mode = request.tool_mode
        if mode not in {"native", "custom", "disabled"}:
            raise AgentError("未知工具模式", code="invalid_tool_mode")
        deadline = time.monotonic() + self.settings.total_timeout
        agent_id = context.agent_id or uuid.uuid4().hex
        context = replace(
            context,
            agent_id=agent_id,
            snapshot_id=uuid.uuid4().hex,
        )
        snapshot = (
            self.tools.snapshot(context)
            if mode != "disabled"
            else ToolSnapshot()
        )
        definitions = (
            self.tools.visible(context, self.settings.max_visible_tools)
            if mode == "native"
            else ()
        )
        tools = tuple(
            ToolDeclaration(
                name=item.name,
                description=item.description,
                parameters=item.input_schema,
            )
            for item in definitions
        )
        messages = list(request.messages)
        usage = Usage()
        records: list[ToolResultRecord] = []
        rounds = 0
        calls = 0
        max_rounds = min(request.max_rounds, self.settings.max_tool_rounds)
        max_calls = min(request.max_calls, self.settings.max_tool_calls)
        state = AgentState.PREPARING
        state = _advance(state, AgentState.REQUESTING)

        for round_index in range(1, max_rounds + 1):
            rounds = round_index
            if time.monotonic() >= deadline:
                return AgentResult(
                    state=AgentState.TIMEOUT,
                    usage=usage,
                    rounds=rounds,
                    tool_calls=calls,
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
                response = await self._complete(llm_request, deadline)
            except asyncio.CancelledError:
                raise
            except AgentError as exc:
                return AgentResult(
                    state=AgentState.TIMEOUT
                    if exc.code == "agent_timeout"
                    else AgentState.FAILED,
                    usage=usage,
                    rounds=rounds,
                    tool_calls=calls,
                    error_code=exc.code,
                    message=exc.message,
                )
            except LLMError as exc:
                return AgentResult(
                    state=AgentState.FAILED,
                    usage=usage,
                    rounds=rounds,
                    tool_calls=calls,
                    error_code=exc.category,
                    message=exc.message,
                )
            usage = usage.merged(response.usage)
            state = _advance(state, AgentState.PROCESSING)

            if response.tool_calls:
                if mode != "native":
                    return AgentResult(
                        state=AgentState.FAILED,
                        usage=usage,
                        rounds=rounds,
                        tool_calls=calls,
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
                        batch[index] = _limit_record(call.id, call.name)
                    else:
                        pending.append((index, call))
                if pending:
                    executed = await self._execute_tool_batch(
                        [call for _, call in pending], context, snapshot
                    )
                    for (index, _), record in zip(pending, executed):
                        batch[index] = record
                completed = [record for record in batch if record is not None]
                records.extend(completed)
                state = _advance(state, AgentState.TOOL_RESULT)
                messages.append(
                    tool_result_message(
                        tuple(record.to_llm_result() for record in completed)
                    )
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
                            return AgentResult(
                                state=AgentState.LIMIT_REACHED,
                                usage=usage,
                                rounds=rounds,
                                tool_calls=calls,
                                tool_results=tuple(records),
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
                        if request.custom_prompt_2:
                            messages.append(
                                Message(
                                    role=Role.ASSISTANT,
                                    parts=(TextPart(request.custom_prompt_2),),
                                )
                            )
                        state = _advance(state, AgentState.REQUESTING)
                        continue
                    assert parsed.call is not None
                    state = _advance(state, AgentState.TOOL_VALIDATION)
                    calls += 1
                    if calls > max_calls:
                        record = _limit_record(
                            parsed.call.id, parsed.call.name
                        )
                    else:
                        record = await self.tools.execute(
                            parsed.call, context, snapshot
                        )
                    state = _advance(state, AgentState.TOOL_EXECUTION)
                    records.append(record)
                    messages.append(
                        Message(
                            role=Role.USER,
                            parts=(
                                TextPart(
                                    _custom_result(
                                        record, calls, max_calls
                                    )
                                ),
                            ),
                        )
                    )
                    if request.custom_prompt_1:
                        messages.append(
                            Message(
                                role=Role.ASSISTANT,
                                parts=(TextPart(request.custom_prompt_1),),
                            )
                        )
                    state = _advance(state, AgentState.TOOL_RESULT)
                    state = _advance(state, AgentState.REQUESTING)
                    continue

            if response.finish_reason is FinishReason.TOOL_CALLS:
                return AgentResult(
                    state=AgentState.FAILED,
                    usage=usage,
                    finish_reason=response.finish_reason,
                    rounds=rounds,
                    tool_calls=calls,
                    tool_results=tuple(records),
                    error_code="tool_calls_missing",
                )

            text = response.text
            if response.finish_reason in {
                FinishReason.BLOCKED,
                FinishReason.MAX_TOKENS,
                FinishReason.CONTINUATION_REQUIRED,
                FinishReason.UNKNOWN,
            }:
                return AgentResult(
                    state=AgentState.FAILED,
                    text=text,
                    usage=usage,
                    finish_reason=response.finish_reason,
                    rounds=rounds,
                    tool_calls=calls,
                    tool_results=tuple(records),
                    error_code="blocked_or_truncated",
                )
            state = _advance(state, AgentState.RESPONDING)
            state = _advance(state, AgentState.COMPLETED)
            return AgentResult(
                state=state,
                text=text,
                usage=usage,
                finish_reason=response.finish_reason,
                rounds=rounds,
                tool_calls=calls,
                tool_results=tuple(records),
            )

        return AgentResult(
            state=AgentState.LIMIT_REACHED,
            usage=usage,
            rounds=rounds,
            tool_calls=calls,
            tool_results=tuple(records),
            error_code="agent_round_limit",
        )

    async def _execute_tool_batch(
        self,
        calls: list[ToolCall],
        context: ToolContext,
        snapshot: ToolSnapshot,
    ) -> list[ToolResultRecord]:
        concurrency = max(1, self.tools.settings.agent_concurrency)
        semaphore = asyncio.Semaphore(concurrency)

        async def one(call: ToolCall) -> ToolResultRecord:
            async with semaphore:
                return await self.tools.execute(call, context, snapshot)

        return list(await asyncio.gather(*(one(call) for call in calls)))

    async def _complete(self, request: LLMRequest, deadline: float) -> LLMResponse:
        attempt = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentError("Agent 总时限已到", code="agent_timeout")
            attempt += 1
            try:
                async with asyncio.timeout(
                    min(remaining, self.settings.request_timeout)
                ):
                    return await self.llm.complete(request, attempts=1)
            except asyncio.CancelledError:
                raise
            except TimeoutError as exc:
                raise AgentError("Agent 请求超时", code="agent_timeout") from exc
            except LLMError as exc:
                if (
                    not exc.retryable
                    or attempt > self.settings.extra_retries
                ):
                    raise
                await asyncio.sleep(min(2 ** (attempt - 1), 30.0))


def _advance(current: AgentState, target: AgentState) -> AgentState:
    if target is current:
        return current
    if target not in TRANSITIONS.get(current, frozenset()):
        raise AgentError(
            f"非法 Agent 状态转换: {current.value} -> {target.value}",
            code="invalid_agent_state",
        )
    return target


def _limit_record(call_id: str, name: str) -> ToolResultRecord:
    return ToolResultRecord(
        call_id=call_id,
        name=name,
        status=ToolStatus.LIMIT_EXCEEDED,
        content="Error: tool_call_limit",
        error_code="tool_call_limit",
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
