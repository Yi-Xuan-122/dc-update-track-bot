"""MCP Server 生命周期、发现与调用管理。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import random
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable

from mcp.types import Tool

from src.config import MCPSettings
from src.mcp.client import MCPCallOutput, MCPClientError, MCPSession
from src.mcp.config import MCPServerConfig, MCPConfigError, load_mcp_config
from src.tools.models import Authority, Effect, ToolPolicy

log = logging.getLogger(__name__)


class MCPServerState(str, Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    DISCOVERING = "DISCOVERING"
    READY = "READY"
    RETRY_WAIT = "RETRY_WAIT"
    FAILED = "FAILED"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"


@dataclass(frozen=True)
class MCPToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    policy: ToolPolicy
    version: str


@dataclass
class MCPServerRuntime:
    config: MCPServerConfig
    state: MCPServerState = MCPServerState.DISCONNECTED
    session: MCPSession | None = None
    tools: tuple[MCPToolSpec, ...] = ()
    task: asyncio.Task[None] | None = None
    backoff: float = 0.0
    generation: int = 0
    semaphore: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(8)
    )
    last_error: str = ""


ToolsCallback = Callable[
    [str, tuple[MCPToolSpec, ...]], Awaitable[None] | None
]
StateCallback = Callable[[str, MCPServerState], Awaitable[None] | None]


class MCPManager:
    def __init__(
        self,
        settings: MCPSettings,
        on_tools_changed: ToolsCallback | None = None,
        on_state_changed: StateCallback | None = None,
    ) -> None:
        self.settings = settings
        self.on_tools_changed = on_tools_changed
        self.on_state_changed = on_state_changed
        self._runtimes: dict[str, MCPServerRuntime] = {}
        self._stop = asyncio.Event()

    async def start(self) -> None:
        config = load_mcp_config(self.settings.config_file, self.settings)
        for server in config.servers:
            if not server.enabled:
                continue
            runtime = MCPServerRuntime(
                config=server,
                semaphore=asyncio.Semaphore(server.max_concurrency),
            )
            self._runtimes[server.server_id] = runtime
            runtime.task = asyncio.create_task(
                self._run_server(runtime),
                name=f"mcp:{server.server_id}",
            )
        log.info(
            "MCP 管理器已启动 servers=%s",
            len(self._runtimes),
            extra={"event": "mcp_started"},
        )

    async def _run_server(self, runtime: MCPServerRuntime) -> None:
        attempt = 0
        while not self._stop.is_set():
            await self._set_state(runtime, MCPServerState.CONNECTING)
            try:
                async with MCPSession(
                    runtime.config,
                    response_max_bytes=self.settings.response_max_bytes,
                    connect_timeout=self.settings.connect_timeout,
                ) as session:
                    runtime.session = session
                    await self._set_state(runtime, MCPServerState.DISCOVERING)
                    # 连接代际只在建立新会话时递增，用于区分会话切换；
                    # 周期性发现不改变连接代际。
                    runtime.generation += 1
                    specs = await self._discover(runtime, session)
                    runtime.tools = specs
                    await self._set_state(runtime, MCPServerState.READY)
                    # 成功恢复后重置退避计数，下一次故障从初始退避重新开始。
                    attempt = 0
                    runtime.backoff = 0.0
                    await self._notify(runtime)
                    while not self._stop.is_set():
                        await asyncio.sleep(self.settings.discovery_interval)
                        if self._stop.is_set():
                            break
                        # 周期发现不改变连接代际；工具定义版本由
                        # 定义与策略内容计算，无变化时保持稳定。
                        specs = await self._discover(runtime, session)
                        runtime.tools = specs
                        await self._notify(runtime)
            except asyncio.CancelledError:
                raise
            except MCPConfigError as exc:
                runtime.last_error = str(exc)
                await self._set_state(runtime, MCPServerState.FAILED)
                await self._notify(runtime)
                log.error(
                    "MCP Server 配置失败 server=%s",
                    runtime.config.server_id,
                    extra={"event": "mcp_config_failed"},
                )
                return
            except MCPClientError as exc:
                runtime.last_error = exc.message
                runtime.tools = ()
                await self._notify(runtime)
                if exc.permanent:
                    await self._set_state(runtime, MCPServerState.FAILED)
                    log.error(
                        "MCP Server 永久失败 server=%s",
                        runtime.config.server_id,
                        extra={"event": "mcp_failed"},
                    )
                    return
                await self._set_state(runtime, MCPServerState.RETRY_WAIT)
            except Exception as exc:
                runtime.last_error = type(exc).__name__
                runtime.tools = ()
                await self._notify(runtime)
                await self._set_state(runtime, MCPServerState.RETRY_WAIT)
                log.warning(
                    "MCP Server 暂时失败 server=%s error=%s",
                    runtime.config.server_id,
                    type(exc).__name__,
                    extra={"event": "mcp_retry"},
                )
            finally:
                runtime.session = None
            attempt += 1
            delay = min(
                self.settings.backoff_max,
                self.settings.backoff_initial
                * (2 ** min(max(0, attempt - 1), 10)),
            )
            delay *= random.uniform(0.8, 1.2)
            runtime.backoff = delay
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                continue

    async def _discover(
        self, runtime: MCPServerRuntime, session: MCPSession
    ) -> tuple[MCPToolSpec, ...]:
        tools = await session.list_tools(self.settings.max_tools_per_server)
        specs: list[MCPToolSpec] = []
        for tool in tools:
            if tool.name not in runtime.config.allowed_tools:
                continue
            policy = _policy(runtime.config, tool.name)
            schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
            specs.append(
                MCPToolSpec(
                    name=tool.name,
                    description=tool.description or tool.name,
                    input_schema=schema,
                    policy=policy,
                    version=_version(tool, policy),
                )
            )
            if len(specs) >= self.settings.max_tools_per_server:
                break
        return tuple(specs)

    async def _notify(self, runtime: MCPServerRuntime) -> None:
        if self.on_tools_changed is None:
            return
        result = self.on_tools_changed(runtime.config.server_id, runtime.tools)
        if inspect.isawaitable(result):
            await result

    async def _set_state(
        self, runtime: MCPServerRuntime, state: MCPServerState
    ) -> None:
        if runtime.state is state:
            return
        runtime.state = state
        if self.on_state_changed is not None:
            result = self.on_state_changed(runtime.config.server_id, state)
            if inspect.isawaitable(result):
                await result

    async def call(
        self,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        effect: Effect | None = None,
        expected_version: str | None = None,
        authorize: Callable[[], Awaitable[bool] | bool] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> MCPCallOutput:
        runtime = self._runtimes.get(server_id)
        if runtime is None:
            raise MCPClientError("MCP Server 不存在")
        async with runtime.semaphore:
            # 等待 Server 并发配额期间可能发生重连、工具发现更新或
            # 状态变化；获得执行权后必须重新确认当前会话与工具身份。
            initial_session = _ready_session(
                runtime, tool_name, expected_version
            )
            # 调用者授权必须在获得该 Server 执行配额后复核；等待配额
            # 期间权限可能被撤销，进入 Manager 之前的检查不再充分。
            if authorize is not None:
                allowed = authorize()
                if inspect.isawaitable(allowed):
                    allowed = await allowed
                if not allowed:
                    raise MCPClientError(
                        "调用者权限已失效", permanent=True, denied=True
                    )
                # 授权复核可能等待 Discord API。返回后重新检查 READY、
                # 工具版本与 Session，且单次调用不得跨越连接代际。
                session = _ready_session(
                    runtime, tool_name, expected_version
                )
                if session is not initial_session:
                    raise MCPClientError("MCP 连接已切换", retryable=True)
            else:
                session = initial_session
            # 从这里开始请求可能已经离开进程，副作用结果不再可确定。
            if on_dispatch is not None:
                on_dispatch()
            return await session.call_tool(
                tool_name, arguments, effect=effect
            )

    async def close(self) -> None:
        self._stop.set()
        for runtime in self._runtimes.values():
            await self._set_state(runtime, MCPServerState.CLOSING)
            if runtime.task is not None:
                runtime.task.cancel()
        tasks = [
            runtime.task
            for runtime in self._runtimes.values()
            if runtime.task is not None
        ]
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=10.0,
                )
            except TimeoutError:
                log.warning(
                    "MCP 关闭超时，部分任务未在期限内退出",
                    extra={"event": "mcp_close_timeout"},
                )
        for runtime in self._runtimes.values():
            runtime.session = None
            await self._set_state(runtime, MCPServerState.CLOSED)
        log.info(
            "MCP 管理器已关闭", extra={"event": "mcp_closed"}
        )

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {
            server_id: {
                "state": runtime.state.value,
                "tools": len(runtime.tools),
                "backoff": round(runtime.backoff, 2),
                "error": runtime.last_error,
            }
            for server_id, runtime in self._runtimes.items()
        }

    async def wait_ready(self, timeout: float = 30.0) -> bool:
        if not self._runtimes:
            return True
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            states = [runtime.state for runtime in self._runtimes.values()]
            if all(
                state in {MCPServerState.READY, MCPServerState.FAILED}
                for state in states
            ):
                return all(state is MCPServerState.READY for state in states)
            await asyncio.sleep(0.05)
        return False


def _ready_session(
    runtime: MCPServerRuntime,
    tool_name: str,
    expected_version: str | None,
) -> MCPSession:
    """同步确认 Server 状态、工具版本与当前会话一致。"""

    if runtime.state is not MCPServerState.READY:
        raise MCPClientError("MCP Server 不可用", retryable=True)
    if expected_version is not None:
        current = next(
            (spec for spec in runtime.tools if spec.name == tool_name),
            None,
        )
        if current is None or current.version != expected_version:
            raise MCPClientError("MCP 工具定义已变化", permanent=True)
    session = runtime.session
    if session is None:
        raise MCPClientError("MCP 会话不可用", retryable=True)
    return session


def _policy(config: MCPServerConfig, tool_name: str) -> ToolPolicy:
    configured = config.policy_for(tool_name)
    return ToolPolicy(
        authority=Authority(configured.authority),
        effect=Effect(configured.effect),
        allowed_in_dm=configured.allowed_in_dm,
        requires_admin=configured.requires_admin,
        required_permissions=configured.required_permissions,
    )


def _version(tool: Tool, policy: ToolPolicy) -> str:
    # 版本只由工具定义与授权策略决定。连接代际变化或周期性发现
    # 不改变工具身份，避免无变化刷新使已有快照失效。
    payload = json.dumps(
        {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.input_schema,
            "authority": policy.authority.value,
            "effect": policy.effect.value,
            "allowed_in_dm": policy.allowed_in_dm,
            "requires_admin": policy.requires_admin,
            "required_permissions": list(policy.required_permissions),
            "concurrent_safe": policy.concurrent_safe,
            "enabled": policy.enabled,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
