"""工具运行时：本地/MCP 注册、授权、执行与结果归一。"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
import uuid
from dataclasses import replace
from typing import Any, Awaitable, Callable, Mapping

from src.chat.tool_src.custom_tool.DiscordTool import DiscordTool
from src.chat.tool_src.custom_tool.WebPageContextTool import WebPageContextTool
from src.chat.tool_src.custom_tool.searxng import SearxngTool
from src.config import AppConfig, MCPSettings, ToolSettings, get_config, read_text
from src.llm.media import MediaService, validate_image_bytes
from src.llm.types import ToolCall
from src.mcp.client import MCPClientError
from src.mcp.manager import MCPManager, MCPToolSpec
from src.tools.models import (
    Authority,
    Effect,
    ToolContext,
    ToolDefinition,
    ToolPolicy,
    ToolResultRecord,
    ToolRunOutput,
    ToolSnapshot,
    ToolStatus,
)
from src.tools.registry import ToolRegistrationError, ToolRegistry

log = logging.getLogger(__name__)


AuthorizationChecker = Callable[
    [ToolContext, ToolPolicy], Awaitable[bool] | bool
]


class ToolRuntime:
    def __init__(
        self,
        tool_settings: ToolSettings,
        mcp_settings: MCPSettings,
        discord_tool: DiscordTool | None = None,
        owns_discord_tool: bool = True,
        authorization_checker: AuthorizationChecker | None = None,
        media: MediaService | None = None,
        max_image_bytes: int = 10 * 1024 * 1024,
    ) -> None:
        self.settings = tool_settings
        self.mcp_settings = mcp_settings
        self.max_image_bytes = max_image_bytes
        self.registry = ToolRegistry(
            schema_max_bytes=tool_settings.schema_max_bytes,
            schema_max_depth=tool_settings.schema_max_depth,
        )
        self.discord_tool = discord_tool or DiscordTool(media=media)
        self._owns_discord_tool = owns_discord_tool
        self.mcp: MCPManager | None = None
        self.on_mcp_state: Callable[[str, str], None] | None = None
        self.authorization_checker = authorization_checker
        self._semaphore = asyncio.Semaphore(tool_settings.global_concurrency)
        self._pending = 0
        self.outcome_unknown_on_cancel = 0
        self._cancelled_started: set[str] = set()
        self._started = False

    def set_bot(self, bot: Any) -> None:
        self.discord_tool.set_bot(bot)

    def release_discord_tool(self) -> None:
        self._owns_discord_tool = False

    def claim_discord_tool(self) -> None:
        self._owns_discord_tool = True

    def configure(self, config: AppConfig | None = None) -> None:
        cfg = config or get_config()
        self.settings = cfg.tools
        self.mcp_settings = cfg.mcp
        self.registry.remove_source("local:")
        if not cfg.chat.enable_custom_tools:
            return
        self.registry.register_local(SearxngTool())
        self.registry.register_local(WebPageContextTool())
        self.registry.register_local(self.discord_tool)

    async def start(self, bot: Any, config: AppConfig | None = None) -> None:
        cfg = config or get_config()
        self.settings = cfg.tools
        self.mcp_settings = cfg.mcp
        self.set_bot(bot)
        self.configure(cfg)
        if self.mcp_settings.enabled:
            self.mcp = MCPManager(
                self.mcp_settings,
                self._on_mcp_tools,
                self._on_mcp_state,
            )
            await self.mcp.start()
        self._started = True

    async def close(self) -> None:
        if self.mcp is not None:
            await self.mcp.close()
            self.mcp = None
        if self._owns_discord_tool:
            await self.discord_tool.close()
        self._started = False

    async def reload_mcp(self, config: AppConfig) -> None:
        self.settings = config.tools
        self.mcp_settings = config.mcp
        self.registry.remove_source("mcp:")
        old = self.mcp
        self.mcp = None
        if old is not None:
            await old.close()
        self.configure(config)
        if config.mcp.enabled:
            self.mcp = MCPManager(
                self.mcp_settings,
                self._on_mcp_tools,
                self._on_mcp_state,
            )
            await self.mcp.start()

    def is_user_blacklisted(self, user_id: int) -> bool:
        return self.discord_tool.is_user_blocked(user_id)

    def visible(self, context: ToolContext, max_tools: int) -> tuple[ToolDefinition, ...]:
        return self.registry.visible(context, max_tools)

    def snapshot(self, context: ToolContext) -> ToolSnapshot:
        return self.registry.snapshot(context)

    def snapshot_for(
        self, definitions: tuple[ToolDefinition, ...]
    ) -> ToolSnapshot:
        """快照必须与 Agent 实际看到的工具集合完全一致。"""

        return ToolSnapshot(
            versions=tuple(
                sorted((item.name, item.version) for item in definitions)
            ),
            names=frozenset(item.name for item in definitions),
        )

    def can_parallel(self, name: str) -> bool:
        registration = self.registry.resolve(name)
        return bool(
            registration is not None
            and registration.policy.effect is Effect.READ_ONLY
            and registration.policy.concurrent_safe
        )

    def is_read_only(self, name: str) -> bool:
        """供 Agent 在超时/异常时决定是否可标记 OUTCOME_UNKNOWN。"""

        registration = self.registry.resolve(name)
        return bool(
            registration is not None
            and registration.policy.effect is Effect.READ_ONLY
        )

    def mcp_snapshot(self) -> dict[str, dict[str, Any]]:
        return self.mcp.snapshot() if self.mcp is not None else {}

    def custom_tools_prompt(
        self,
        context: ToolContext,
        max_tools: int,
        definitions: tuple[ToolDefinition, ...] | None = None,
    ) -> str:
        visible = (
            definitions
            if definitions is not None
            else self.registry.visible(context, max_tools)
        )
        if not visible:
            return ""
        schema = json.dumps(
            {
                "tools": [
                    {
                        "name": item.name,
                        "description": item.description,
                        "parameters": item.input_schema,
                    }
                    for item in visible
                ]
            },
            ensure_ascii=False,
            indent=2,
        )
        template = read_text(get_config().chat.custom_tool_prompt_file)
        return f"<custom_tool_list>\n{schema}\n</custom_tool_list>\n{template}"

    async def execute(
        self,
        call: ToolCall,
        context: ToolContext,
        snapshot: ToolSnapshot | None = None,
    ) -> ToolResultRecord:
        started = time.monotonic()
        registration = self.registry.resolve(call.name)
        if registration is None:
            return _failure(call, ToolStatus.UNAVAILABLE, "tool_unregistered", started)
        if snapshot is not None and not snapshot.allows(
            call.name, registration.definition.version
        ):
            return _failure(call, ToolStatus.UNAVAILABLE, "tool_version_changed", started)
        if not _authorized(registration.policy, context):
            return _failure(call, ToolStatus.ACCESS_DENIED, "access_denied", started)
        try:
            encoded = json.dumps(call.arguments, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return _failure(call, ToolStatus.INVALID_ARGUMENTS, "arguments_not_json", started)
        if len(encoded) > self.settings.argument_max_bytes:
            return _failure(call, ToolStatus.INVALID_ARGUMENTS, "arguments_too_large", started)
        if any(str(key).startswith("_") for key in call.arguments):
            return _failure(call, ToolStatus.INVALID_ARGUMENTS, "reserved_argument", started)
        validation = self.registry.validate_arguments(registration, call.arguments)
        if validation is not None:
            return _failure(
                call,
                ToolStatus.INVALID_ARGUMENTS,
                "schema_invalid",
                started,
                content=validation,
            )
        execution_id = uuid.uuid4().hex
        self._cancelled_started.discard(call.id)
        if not self._enter_pending():
            return _failure(
                call, ToolStatus.LIMIT_EXCEEDED, "tool_pending_limit", started
            )
        started_execution = False
        try:
            try:
                async with self._semaphore:
                    # 等待配额期间注册表或权限可能变化；进入实际执行前再次复核。
                    current = self.registry.resolve(call.name)
                    if current is None:
                        return _failure(
                            call,
                            ToolStatus.UNAVAILABLE,
                            "tool_unregistered",
                            started,
                        )
                    if snapshot is not None and not snapshot.allows(
                        call.name, current.definition.version
                    ):
                        return _failure(
                            call,
                            ToolStatus.UNAVAILABLE,
                            "tool_version_changed",
                            started,
                        )
                    if not _authorized(current.policy, context):
                        return _failure(
                            call, ToolStatus.ACCESS_DENIED, "access_denied", started
                        )
                    if not await self._recheck_authorization(context, current.policy):
                        return _failure(
                            call, ToolStatus.ACCESS_DENIED, "access_denied", started
                        )
                    # 授权检查可能等待外部 API；返回后必须确认工具身份
                    # 与版本没有在执行前被替换。
                    confirmed = self.registry.resolve(call.name)
                    if (
                        confirmed is None
                        or confirmed.definition.version
                        != current.definition.version
                        or confirmed.definition.internal_name
                        != current.definition.internal_name
                    ):
                        return _failure(
                            call,
                            ToolStatus.UNAVAILABLE,
                            "tool_version_changed",
                            started,
                        )
                    registration = confirmed
                    started_execution = True
                    async with asyncio.timeout(self.settings.timeout):
                        output = await registration.handler(
                            call.arguments, context
                        )
            except TimeoutError:
                status = (
                    ToolStatus.OUTCOME_UNKNOWN
                    if registration.policy.effect is not Effect.READ_ONLY
                    else ToolStatus.TIMEOUT
                )
                return _failure(
                    call, status, "tool_timeout", started, execution_id
                )
            except asyncio.CancelledError:
                # 取消必须向上传播；已发出副作用的调用不能伪装成普通失败。
                if (
                    started_execution
                    and registration.policy.effect is not Effect.READ_ONLY
                ):
                    self.outcome_unknown_on_cancel += 1
                    self._cancelled_started.add(call.id)
                    log.warning(
                        "工具执行被取消，副作用结果未知 tool=%s execution=%s",
                        call.name,
                        execution_id,
                        extra={
                            "event": "tool_cancelled_outcome_unknown",
                            "tool": call.name,
                            "execution_id": execution_id,
                        },
                    )
                raise
            except Exception as exc:
                log.warning(
                    "工具执行失败 tool=%s error=%s",
                    call.name,
                    type(exc).__name__,
                    extra={"event": "tool_failed", "tool": call.name},
                )
                status = (
                    ToolStatus.OUTCOME_UNKNOWN
                    if registration.policy.effect is not Effect.READ_ONLY
                    else ToolStatus.EXECUTION_ERROR
                )
                return _failure(
                    call,
                    status,
                    "tool_exception",
                    started,
                    execution_id,
                )
            content, truncated = _truncate(
                output.content or "", self.settings.text_result_max_bytes
            )
            images, rejected = self._admit_images(output.images)
            if rejected:
                content += "\n[images rejected: " + ", ".join(rejected) + "]"
            return ToolResultRecord(
                call_id=call.id,
                name=call.name,
                status=output.status,
                content=content,
                structured_content=output.structured,
                error_code=output.error_code,
                duration_ms=int((time.monotonic() - started) * 1000),
                truncated=truncated,
                execution_id=execution_id,
                images=images,
                provider_id=call.provider_id,
            )
        finally:
            self._leave_pending()

    async def _recheck_authorization(
        self, context: ToolContext, policy: ToolPolicy
    ) -> bool:
        checker = self.authorization_checker
        if checker is None:
            return True
        try:
            result = checker(context, policy)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "工具执行时授权复核失败 tool_authority=%s",
                policy.authority.value,
                extra={"event": "tool_authorization_recheck_failed"},
            )
            return False

    def _enter_pending(self) -> bool:
        # 事件循环单线程内增减计数即可；取消时 finally 同步释放，不会
        # 因为再次 await 锁而泄漏配额。
        if self._pending >= self.settings.pending_tasks:
            return False
        self._pending += 1
        return True

    def _leave_pending(self) -> None:
        self._pending = max(0, self._pending - 1)

    def _admit_images(
        self, images: tuple[Any, ...]
    ) -> tuple[tuple[Any, ...], list[str]]:
        """工具结果进入 Agent 所有前完成图片准入。"""

        valid: list[Any] = []
        rejected: list[str] = []
        for image in images:
            if getattr(image, "data", None) is None:
                rejected.append("url")
                continue
            try:
                actual = validate_image_bytes(
                    image.data,
                    image.mime_type,
                    self.max_image_bytes,
                )
            except Exception:
                rejected.append("invalid")
                continue
            valid.append(
                replace(image, mime_type=actual)
                if actual != image.mime_type
                else image
            )
        return tuple(valid), rejected

    def consume_cancelled_started(self, call_id: str) -> bool:
        """返回并在取消后消费“已开始执行”的标记。"""

        if call_id in self._cancelled_started:
            self._cancelled_started.discard(call_id)
            return True
        return False

    def _on_mcp_state(self, server_id: str, state: Any) -> None:
        if self.on_mcp_state is None:
            return
        self.on_mcp_state(server_id, getattr(state, "value", str(state)))

    async def _on_mcp_tools(
        self, server_id: str, tools: tuple[MCPToolSpec, ...]
    ) -> None:
        self.registry.remove_server(server_id)
        for spec in tools:
            async def handler(
                arguments: Mapping[str, Any],
                context: ToolContext,
                _server_id: str = server_id,
                _tool_name: str = spec.name,
                _effect: Effect = spec.policy.effect,
                _version: str = spec.version,
            ) -> ToolRunOutput:
                if self.mcp is None:
                    raise MCPClientError("MCP 管理器不可用")
                try:
                    output = await self.mcp.call(
                        _server_id,
                        _tool_name,
                        dict(arguments),
                        effect=_effect,
                        expected_version=_version,
                    )
                except MCPClientError as exc:
                    status = (
                        ToolStatus.OUTCOME_UNKNOWN
                        if exc.outcome_unknown
                        else (
                            ToolStatus.EXECUTION_ERROR
                            if exc.permanent
                            else ToolStatus.UNAVAILABLE
                        )
                    )
                    return ToolRunOutput(
                        content=exc.message,
                        status=status,
                        error_code="mcp_error",
                    )
                status = (
                    ToolStatus.EXECUTION_ERROR
                    if output.is_error
                    else ToolStatus.SUCCESS
                )
                return ToolRunOutput(
                    content=output.text,
                    structured=output.structured,
                    status=status,
                    error_code="mcp_is_error" if output.is_error else None,
                    images=output.images,
                )

            try:
                self.registry.register_mcp(
                    server_id=server_id,
                    original_name=spec.name,
                    description=spec.description,
                    input_schema=spec.input_schema,
                    policy=spec.policy,
                    handler=handler,
                    version=spec.version,
                )
            except ToolRegistrationError:
                log.warning(
                    "MCP 工具注册失败 server=%s tool=%s",
                    server_id,
                    spec.name,
                    extra={"event": "mcp_tool_rejected"},
                )


def _authorized(policy: ToolPolicy, context: ToolContext) -> bool:
    if not policy.enabled:
        return False
    if context.guild_id is None and not policy.allowed_in_dm:
        return False
    if policy.requires_admin and not context.is_admin:
        return False
    if policy.authority is Authority.CALLER_AUTHORITY and not context.is_admin:
        if not policy.required_permissions:
            return False
        if not all(
            permission in context.guild_permissions
            for permission in policy.required_permissions
        ):
            return False
    return True


def _failure(
    call: ToolCall,
    status: ToolStatus,
    code: str,
    started: float,
    execution_id: str = "",
    content: str = "",
) -> ToolResultRecord:
    return ToolResultRecord(
        call_id=call.id,
        name=call.name,
        status=status,
        content=content or f"Error: {code}",
        error_code=code,
        duration_ms=int((time.monotonic() - started) * 1000),
        execution_id=execution_id,
        provider_id=call.provider_id,
    )


def _truncate(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated + "\n...[truncated]", True
