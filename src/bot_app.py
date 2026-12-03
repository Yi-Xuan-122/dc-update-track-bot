"""组合根。

MyBot 显式创建并持有数据库、调度器与配置快照；业务 Cog 通过构造
参数或 Bot 属性取得明确依赖，不在导入阶段启动后台任务。
"""

from __future__ import annotations

import asyncio
import datetime
import inspect
import logging
from typing import Any

import discord
from discord.ext import commands
from discord.errors import Forbidden

from src.config import (
    AppConfig,
    ConfigError,
    get_config,
    get_utc8_now_str,
)
from src.config_reload import prepare_reload, publish
from src.core.errors import StartupError
from src.core.lifecycle import (
    ApplicationLifecycle,
    ApplicationState,
    HealthRegistry,
    LifecycleError,
    ModuleState,
)
from src.database import Database
from src.llm.media import MediaService
from src.scheduler.models import FetchError, HistoryRequest
from src.scheduler.service import HistoryError, HistoryService
from src.tools.models import Authority, ToolContext, ToolPolicy
from src.tools.runtime import ToolRuntime
from src.lottery.db import setup_lottery_tables
from src.lottery.command import setup_lottery_commands
from src.lottery.repository import LotteryRepository
from src.lottery.scheduler import LotteryScheduler
from src.lottery.service import LotteryService
from src.lottery.ui import LotteryJoinButton, LotteryPreviewButton
from src.track.db import check_and_create_user, setup_database
from src.track.track_command import SubscriptionView, setup_commands
from src.track.track_ui import TrackNewThreadView

log = logging.getLogger(__name__)


class MyBot(commands.Bot):
    def __init__(
        self,
        config: AppConfig,
        runtime_file: str = "config/runtime.env",
    ) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        super().__init__(command_prefix="!", intents=intents)
        self.config = config
        self.runtime_file = runtime_file
        self.lifecycle = ApplicationLifecycle()
        self.health = HealthRegistry()
        self.database = Database(config.database)
        self.media = MediaService(config.media)
        self.history = HistoryService(
            config.scheduler,
            self._fetch_history_page,
            authorizer=self._authorize_history,
        )
        self.tools = ToolRuntime(
            config.tools,
            config.mcp,
            authorization_checker=self._check_tool_authorization,
            media=self.media,
            max_image_bytes=config.media.max_image_bytes,
        )
        self.db_pool = None
        self.lottery_repository = LotteryRepository(self.database)
        self.lottery_service = LotteryService(
            self.lottery_repository, lambda: get_config().lottery
        )
        self.thread_creation_queue: asyncio.Queue[discord.Thread] = asyncio.Queue(
            maxsize=config.track.new_thread_queue_size
        )
        self.start_time = datetime.datetime.now(datetime.timezone.utc)
        self.lottery_scheduler: LotteryScheduler | None = None
        self._thread_task: asyncio.Task[None] | None = None
        self._closing = False
        self._ready_logged = False
        self._retiring: set[asyncio.Task[None]] = set()
        self._rollbacks: set[asyncio.Task[Any]] = set()
        self._reload_lock = asyncio.Lock()
        self.health.register("database")
        self.health.register("thread_notifier")
        self.health.register("lottery_scheduler")
        self.health.register("tools")
        self.health.register("mcp")
        self.tools.on_mcp_state = self._on_mcp_state
        self.apply_settings(config)

    def apply_settings(self, config: AppConfig) -> None:
        """把不可变快照映射为旧 UI 读取的 Bot 属性。

        这是迁移期的兼容层；业务层新增代码应直接读取 config。
        """

        self.TARGET_GUILD_ID = (
            config.bot.target_guild_ids[0] if config.bot.target_guild_ids else None
        )
        self.TARGET_GUILD_IDS = list(config.bot.target_guild_ids)
        self.ADMIN_IDS = set(config.bot.admin_ids)
        self.ALLOWED_CHANNELS = set(config.bot.allowed_channels)
        self.LLM_ALLOW_CHANNELS = set(config.llm.allow_channels)
        track = config.track
        self.EMBED_TITLE = track.embed_title
        self.EMBED_TEXT = track.embed_text
        self.EMBED_ERROR = track.embed_error
        self.UPDATE_TITLE = track.update_title
        self.UPDATE_TEXT = track.update_text
        self.UPDATE_ERROR = track.update_error
        self.DM_PANEL_TITLE = track.dm_panel_title
        self.DM_PANEL_TEXT = track.dm_panel_text
        self.VIEW_UPDATES_TITLE = track.view_updates_title
        self.VIEW_UPDATES_TEXT = track.view_updates_text
        self.MANAGE_SUBS_TITLE = track.manage_subs_title
        self.MANAGE_AUTHORS_TITLE = track.manage_authors_title
        self.TRACK_NEW_THREAD_EMBED_TITLE = track.new_thread_embed_title
        self.TRACK_NEW_THREAD_EMBED_TEXT = track.new_thread_embed_text
        self.UPDATE_MENTION_MAX_NUMBER = track.mention_max
        self.UPDATE_MENTION_DELAY = track.mention_delay_ms
        self.UPDATES_PER_PAGE = track.updates_per_page
        self.TRACK_NEW_THREAD_FROM_ALLOWED_CHANNELS = (
            1 if track.new_thread_from_allowed_channels else 0
        )
        self.LOTTERY_SETUP = 1 if config.lottery.enabled else 0
        self.SUMMARY_SETUP = 1 if config.summary.enabled else 0
        self.LLM_CHAT_SETUP = 1 if config.chat.enabled else 0
        # History 的 Worker/缓存结构参数属于 L3；其余动态限制在此同步。
        self.history.settings = config.scheduler
        self.tools.configure(config)

    def _on_mcp_state(self, server_id: str, state: str) -> None:
        if self._closing:
            return
        self._refresh_mcp_health()

    def _refresh_mcp_health(self) -> None:
        if not self.config.mcp.enabled or self._closing:
            return
        snapshot = self.tools.mcp_snapshot()
        target = (
            ModuleState.RUNNING
            if snapshot
            and all(item.get("state") == "READY" for item in snapshot.values())
            else ModuleState.DEGRADED
        )
        health = self.health.get("mcp")
        try:
            if health.state is ModuleState.STARTING:
                self.health.set_state("mcp", ModuleState.RUNNING)
            if self.health.get("mcp").state is not target:
                self.health.set_state("mcp", target)
            self.health.get("mcp").details["servers"] = snapshot
        except LifecycleError:
            log.debug(
                "MCP 健康状态更新被生命周期拒绝",
                extra={"event": "mcp_health_transition_rejected"},
            )

    async def _remove_cog_if_loaded(self, cog_name: str) -> bool:
        current = self.get_cog(cog_name)
        if current is None:
            return False
        close = getattr(current, "close", None)
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result
        result = self.remove_cog(cog_name)
        if inspect.isawaitable(result):
            await result
        return True

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        self._retiring.add(task)
        task.add_done_callback(self._discard_task)

    def _discard_task(self, task: asyncio.Task[Any]) -> None:
        self._retiring.discard(task)
        self._rollbacks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.error(
                "后台退役任务失败 error=%s",
                type(error).__name__,
                extra={"event": "retire_task_failed"},
                exc_info=error,
            )

    def _track_rollback(self, task: asyncio.Task[Any]) -> None:
        self._rollbacks.add(task)
        self._track_task(task)

    def _has_pending_rollback(self) -> bool:
        return any(not task.done() for task in self._rollbacks)

    def _schedule_retire(self, cog: Any, tools: ToolRuntime | None) -> None:
        if cog is None and tools is None:
            return
        self._track_task(asyncio.create_task(self._retire(cog, tools)))

    async def _retire(self, cog: Any, tools: ToolRuntime | None) -> None:
        try:
            if cog is not None:
                close = getattr(cog, "close", None)
                if close is not None:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
        except Exception:
            log.exception("旧代际 Cog 退役失败", extra={"event": "cog_retire_failed"})
        if tools is not None and tools is not self.tools:
            try:
                await tools.close()
            except Exception:
                log.exception(
                    "旧代际 ToolRuntime 退役失败",
                    extra={"event": "tools_retire_failed"},
                )

    async def _close_candidates(self, candidates: list[Any]) -> None:
        for candidate in candidates:
            close = getattr(candidate, "close", None)
            if close is None:
                continue
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "候选资源关闭失败",
                    extra={"event": "candidate_close_failed"},
                )

    async def _run_cleanup(self, coro: Any) -> None:
        """在取消路径中仍尝试完成清理，并继续传播取消。"""

        task = asyncio.create_task(coro)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            self._track_task(task)
            raise
        except Exception:
            log.exception(
                "清理任务失败", extra={"event": "l2_cleanup_failed"}
            )

    async def _prepare_l2(self, prepared: Any) -> tuple[Any, Any, Any, ToolRuntime]:
        candidate = prepared.candidate
        old_tools = self.tools
        new_tools: ToolRuntime | None = None
        new_chat: Any = None
        new_summary: Any = None
        try:
            if any(key.startswith("mcp.") for key in prepared.diff.l2_keys):
                new_tools = ToolRuntime(
                    candidate.tools,
                    candidate.mcp,
                    discord_tool=old_tools.discord_tool,
                    owns_discord_tool=False,
                    authorization_checker=self._check_tool_authorization,
                    media=self.media,
                    max_image_bytes=candidate.media.max_image_bytes,
                )
                await new_tools.start(self, candidate)
                if new_tools.mcp is not None:
                    ready = await new_tools.mcp.wait_ready(
                        candidate.mcp.connect_timeout
                    )
                    if not ready:
                        raise ConfigError("MCP 新代际未在期限内就绪")
            target_tools = new_tools or old_tools
            if candidate.chat.enabled:
                from src.chat.chat_src import LLM_Chat

                new_chat = LLM_Chat(
                    self, candidate, target_tools, media=self.media
                )
            if candidate.summary.enabled:
                from src.summary.summary_command import summarizerCog

                new_summary = summarizerCog(
                    self, candidate, media=self.media
                )
                if new_summary.llm is None:
                    raise ConfigError("Summary 新代际初始化失败")
            return new_chat, new_summary, old_tools, target_tools
        except BaseException:
            candidates = [
                item
                for item in (new_chat, new_summary, new_tools)
                if item is not None
            ]
            if candidates:
                await self._run_cleanup(self._close_candidates(candidates))
            raise

    async def _apply_l2(self, prepared: Any) -> None:
        if any(not task.done() for task in self._retiring):
            raise ConfigError("上一代服务尚未释放，拒绝新的 L2 切换")
        previous_config = self.config
        new_chat, new_summary, old_tools, target_tools = await self._prepare_l2(
            prepared
        )
        # 在异步摘除前保存旧实例；remove_cog 可能在返回前已经生效。
        old_chat = self.get_cog("LLM_Chat")
        old_summary = self.get_cog("summarizerCog")
        attempted: list[str] = []
        tools_switched = False
        try:
            if old_chat is not None:
                result = self.remove_cog("LLM_Chat")
                if inspect.isawaitable(result):
                    await result
            if old_summary is not None:
                result = self.remove_cog("summarizerCog")
                if inspect.isawaitable(result):
                    await result
            if new_summary is not None:
                # 先记录安装意图；add_cog 可能在注册表已变化后才被
                # 取消，回滚以注册表中的实际实例为准。
                attempted.append("summarizerCog")
                result = self.add_cog(new_summary)
                if inspect.isawaitable(result):
                    await result
            if new_chat is not None:
                attempted.append("LLM_Chat")
                result = self.add_cog(new_chat)
                if inspect.isawaitable(result):
                    await result
            if target_tools is not old_tools:
                old_tools.release_discord_tool()
                target_tools.claim_discord_tool()
                target_tools.on_mcp_state = self._on_mcp_state
                self.tools = target_tools
                tools_switched = True
            # 先应用设置，成功后才发布配置；apply_settings 失败时
            # 已替换的 Cog 与 ToolRuntime 仍可回滚。
            self.apply_settings(prepared.candidate)
            publish(prepared)
            self.config = prepared.candidate
        except BaseException:
            rollback = asyncio.create_task(
                self._rollback_l2(
                    previous_config=previous_config,
                    old_tools=old_tools,
                    target_tools=target_tools,
                    tools_switched=tools_switched,
                    old_chat=old_chat,
                    old_summary=old_summary,
                    new_chat=new_chat,
                    new_summary=new_summary,
                    attempted_install=tuple(attempted),
                )
            )
            try:
                await asyncio.shield(rollback)
            except asyncio.CancelledError:
                # 回滚任务继续在后台完成，当前取消继续传播。
                self._track_rollback(rollback)
                raise
            except Exception:
                log.exception(
                    "L2 回滚任务失败",
                    extra={"event": "config_l2_rollback_failed"},
                )
            raise
        self._schedule_retire(
            old_chat, old_tools if target_tools is not old_tools else None
        )
        self._schedule_retire(old_summary, None)
        self._refresh_mcp_health()

    async def _rollback_l2(
        self,
        *,
        previous_config: AppConfig,
        old_tools: ToolRuntime,
        target_tools: ToolRuntime,
        tools_switched: bool,
        old_chat: Any,
        old_summary: Any,
        new_chat: Any,
        new_summary: Any,
        attempted_install: tuple[str, ...],
    ) -> None:
        """只回滚已经实际完成的状态变更，候选资源只关闭一次。"""

        self.tools = old_tools
        if tools_switched:
            target_tools.release_discord_tool()
            old_tools.claim_discord_tool()
            target_tools.on_mcp_state = None
        try:
            self.apply_settings(previous_config)
        except Exception:
            log.exception(
                "L2 配置回滚失败",
                extra={"event": "config_l2_rollback_failed"},
            )
        # 安装可能已在 add_cog 返回前生效；以注册表中的实例身份为准。
        for name, cog in (("LLM_Chat", new_chat), ("summarizerCog", new_summary)):
            if name not in attempted_install:
                continue
            if self.get_cog(name) is not cog:
                continue
            try:
                result = self.remove_cog(name)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                log.exception(
                    "L2 新 Cog 移除失败",
                    extra={"event": "config_l2_remove_failed", "cog": name},
                )
        for name, cog in (("LLM_Chat", old_chat), ("summarizerCog", old_summary)):
            if cog is None or self.get_cog(name) is not None:
                continue
            try:
                result = self.add_cog(cog)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                log.exception(
                    "L2 旧 Cog 恢复失败",
                    extra={"event": "config_l2_restore_failed", "cog": name},
                )
        closable: list[Any] = []
        for name, cog in (("LLM_Chat", new_chat), ("summarizerCog", new_summary)):
            if cog is None:
                continue
            if self.get_cog(name) is cog:
                # 回滚未能移除仍挂载的新 Cog；关闭它会破坏当前入口。
                log.error(
                    "L2 新 Cog 仍处于挂载状态，跳过关闭",
                    extra={
                        "event": "config_l2_candidate_still_mounted",
                        "cog": name,
                    },
                )
                continue
            closable.append(cog)
        if target_tools is not old_tools:
            closable.append(target_tools)
        await self._close_candidates(closable)
        self._refresh_mcp_health()

    async def sync_llm_related_cogs(self, force_reload: bool = False) -> None:
        config = self.config
        if config.summary.enabled:
            from src.summary.summary_command import summarizerCog

            if force_reload:
                await self._remove_cog_if_loaded("summarizerCog")
            if self.get_cog("summarizerCog") is None:
                result = self.add_cog(
                    summarizerCog(self, media=self.media)
                )
                if inspect.isawaitable(result):
                    await result
                log.info("Summary 功能已加载", extra={"event": "cog_loaded"})
        elif await self._remove_cog_if_loaded("summarizerCog"):
            log.info("Summary 功能已关闭", extra={"event": "cog_unloaded"})

        if config.chat.enabled:
            from src.chat.chat_src import LLM_Chat

            if force_reload:
                await self._remove_cog_if_loaded("LLM_Chat")
            if self.get_cog("LLM_Chat") is None:
                result = self.add_cog(LLM_Chat(self, media=self.media))
                if inspect.isawaitable(result):
                    await result
                log.info("LLM Chat 功能已加载", extra={"event": "cog_loaded"})
        elif await self._remove_cog_if_loaded("LLM_Chat"):
            log.info("LLM Chat 功能已关闭", extra={"event": "cog_unloaded"})

    async def reload_runtime_settings(self) -> dict[str, Any]:
        """读取候选配置并发布快照。

        L1 直接更新；L2 重新创建 LLM/Chat/Summary 服务或 MCP 管理器；
        L3 键由 prepare_reload 直接拒绝。整个流程串行执行，避免两次
        热更新在候选准备、旧代际摘除与发布之间交错。
        """

        async with self._reload_lock:
            if self._has_pending_rollback():
                raise ConfigError("上一次配置回滚尚未完成，拒绝新的配置切换")
            return await self._reload_runtime_settings_locked()

    async def _reload_runtime_settings_locked(self) -> dict[str, Any]:
        current = get_config()
        prepared = prepare_reload(
            current, runtime_file=self.runtime_file, require_secrets=True
        )
        if prepared.diff.l2_keys:
            await self._apply_l2(prepared)
        else:
            await self._apply_l1(prepared)
        level = logging.getLevelName(self.config.logging.level.upper())
        logging.getLogger().setLevel(level if isinstance(level, int) else logging.INFO)
        return {
            "module_statuses": [("config", "ok")],
            "summary_enabled": self.config.summary.enabled,
            "llm_chat_enabled": self.config.chat.enabled,
            "admin_count": len(self.config.bot.admin_ids),
            "log_level": self.config.logging.level,
            "changed_keys": list(prepared.diff.changed_keys),
        }

    async def _apply_l1(self, prepared: Any) -> None:
        """先应用快照与 Cog 配置，全部成功后再发布 get_config()。"""

        previous = self.config
        candidate = prepared.candidate
        try:
            self.apply_settings(candidate)
            for cog_name in ("LLM_Chat", "summarizerCog"):
                cog = self.get_cog(cog_name)
                update = getattr(cog, "update_config", None)
                if update is not None:
                    update(candidate)
            await self.sync_llm_related_cogs()
        except Exception:
            try:
                self.apply_settings(previous)
                for cog_name in ("LLM_Chat", "summarizerCog"):
                    cog = self.get_cog(cog_name)
                    update = getattr(cog, "update_config", None)
                    if update is not None:
                        update(previous)
            except Exception:
                log.exception(
                    "L1 配置回滚失败",
                    extra={"event": "config_l1_rollback_failed"},
                )
            raise
        publish(prepared)
        self.config = candidate

    async def setup_hook(self) -> None:
        config = self.config
        self.lifecycle.begin()
        try:
            self.health.set_state("database", ModuleState.STARTING)
            await self.database.start()
            self.db_pool = self.database.pool
            self.health.set_state("database", ModuleState.RUNNING)
            self.health.record_success("database", self.database.snapshot())

            await setup_database(self.database.require_pool())
            if config.lottery.enabled:
                await setup_lottery_tables(self.database.require_pool())
                self.add_dynamic_items(LotteryJoinButton, LotteryPreviewButton)

            await self.history.start()

            self.health.set_state("tools", ModuleState.STARTING)
            if config.mcp.enabled:
                self.health.set_state("mcp", ModuleState.STARTING)
            else:
                self.health.set_state("mcp", ModuleState.DISABLED)
            await self.tools.start(self)
            self.health.set_state("tools", ModuleState.RUNNING)
            if config.mcp.enabled:
                self.health.set_state("mcp", ModuleState.RUNNING)
                self._refresh_mcp_health()

            await self.sync_llm_related_cogs()

            target_guild_ids = config.bot.target_guild_ids
            if not target_guild_ids:
                raise StartupError("未配置任何目标 Guild", code="no_target_guild")
            for index, guild_id in enumerate(target_guild_ids):
                target_guild = discord.Object(id=guild_id)
                setup_commands(self.tree, target_guild, include_global=(index == 0))
                if config.lottery.enabled:
                    setup_lottery_commands(self.tree, target_guild)

            self.add_view(SubscriptionView())
            self.add_view(TrackNewThreadView())

            try:
                total_synced = 0
                for guild_id in target_guild_ids:
                    synced = await self.tree.sync(guild=discord.Object(id=guild_id))
                    total_synced += len(synced)
                synced_global = await self.tree.sync(guild=None)
                log.info(
                    "指令同步完成 count=%s",
                    total_synced + len(synced_global),
                    extra={"event": "commands_synced"},
                )
            except Exception:
                log.exception(
                    "指令同步失败，保留已注册的本地指令",
                    extra={"event": "commands_sync_failed"},
                )

            self._thread_task = asyncio.create_task(self.thread_processor_task())
            self.health.set_state("thread_notifier", ModuleState.STARTING)
            self.health.set_state("thread_notifier", ModuleState.RUNNING)

            if config.lottery.enabled:
                self.lottery_scheduler = LotteryScheduler(
                    self, self.lottery_service
                )
                self.lottery_scheduler.start()
                self.health.set_state("lottery_scheduler", ModuleState.STARTING)
                self.health.set_state("lottery_scheduler", ModuleState.RUNNING)
            else:
                self.health.set_state("lottery_scheduler", ModuleState.DISABLED)

            self.lifecycle.mark_running()
        except Exception as exc:
            self.lifecycle.fail(type(exc).__name__)
            log.critical(
                "初始化失败，开始逆序清理",
                extra={"event": "startup_failed"},
                exc_info=True,
            )
            await self.close()
            if isinstance(exc, StartupError):
                raise
            raise StartupError("初始化失败", code="startup_failed") from exc

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            if self.lifecycle.state is not ApplicationState.STOPPED:
                self.lifecycle.begin_stop()
        except LifecycleError:
            pass

        task = self._thread_task
        self._thread_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        if self.lottery_scheduler is not None:
            try:
                await self.lottery_scheduler.stop()
            except Exception:
                log.exception(
                    "LotteryScheduler 停止失败",
                    extra={"event": "scheduler_stop_failed"},
                )
            self.lottery_scheduler = None

        for cog_name in list(self.cogs):
            try:
                await self._remove_cog_if_loaded(cog_name)
            except Exception:
                log.exception(
                    "Cog 卸载失败",
                    extra={"event": "cog_unload_failed", "cog": cog_name},
                )

        # 消费者先关闭：Cog 卸载完成后再停止 History，避免已卸载入口
        # 继续向共享 History 服务提交新任务。
        await self.history.stop()

        if self._retiring:
            try:
                await asyncio.wait_for(
                    asyncio.gather(
                        *list(self._retiring), return_exceptions=True
                    ),
                    timeout=10.0,
                )
            except TimeoutError:
                log.warning(
                    "旧代际关闭超时",
                    extra={"event": "generation_close_timeout"},
                )

        await self.tools.close()
        await self.media.close()
        await self.database.close()
        try:
            await super().close()
        finally:
            try:
                self.lifecycle.mark_stopped()
            except LifecycleError:
                pass

    async def _fetch_history_page(
        self, channel_id: int, before: int | None, limit: int
    ):
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except discord.NotFound as exc:
                raise FetchError("频道不存在", retryable=False, status=404) from exc
            except discord.Forbidden as exc:
                raise FetchError("无权限读取频道", retryable=False, status=403) from exc
            except discord.HTTPException as exc:
                raise FetchError(
                    str(exc), retryable=True, status=exc.status
                ) from exc
        history = getattr(channel, "history", None)
        if history is None:
            raise FetchError("频道不支持读取历史", retryable=False)
        before_obj = discord.Object(id=before) if before is not None else None
        try:
            return [
                message
                async for message in history(
                    limit=limit, before=before_obj, oldest_first=False
                )
            ]
        except discord.Forbidden as exc:
            raise FetchError("无权限读取频道历史", retryable=False, status=403) from exc
        except discord.NotFound as exc:
            raise FetchError("频道或消息不存在", retryable=False, status=404) from exc
        except discord.HTTPException as exc:
            retryable = exc.status in (429, 500, 502, 503, 504)
            raise FetchError(
                str(exc), retryable=retryable, status=exc.status
            ) from exc

    async def _check_tool_authorization(
        self, context: ToolContext, policy: ToolPolicy
    ) -> bool:
        """在工具实际执行点复核当前 Discord 身份与权限。"""

        is_admin = context.user_id in self.config.bot.admin_ids
        if policy.requires_admin and not is_admin:
            return False
        if policy.authority is not Authority.CALLER_AUTHORITY:
            return True
        if is_admin:
            return True
        if context.guild_id is None or not policy.required_permissions:
            return False
        guild = self.get_guild(context.guild_id)
        if guild is None:
            return False
        member = guild.get_member(context.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(context.user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return False
        channel = self.get_channel(context.channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(context.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return False
        if not isinstance(channel, (discord.abc.GuildChannel, discord.Thread)):
            return False
        if getattr(channel, "guild", None) is None or channel.guild.id != guild.id:
            return False
        permissions = channel.permissions_for(member)  # type: ignore[arg-type]
        if not permissions.view_channel:
            return False
        if isinstance(channel, discord.Thread):
            parent = channel.parent
            if parent is None or not parent.permissions_for(member).view_channel:  # type: ignore[arg-type]
                return False
            if channel.is_private() and not (
                permissions.administrator
                or permissions.manage_threads
                or await self._is_private_thread_member(channel, member)
            ):
                return False
        return all(
            bool(getattr(permissions, permission, False))
            for permission in policy.required_permissions
        )

    async def _authorize_history(self, request: HistoryRequest) -> None:
        channel = self.get_channel(request.channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(request.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                raise HistoryError("channel_not_found", "目标频道不可访问")
        if request.guild_id == 0:
            if not isinstance(channel, discord.DMChannel):
                raise HistoryError("access_denied", "DM 请求目标不是私信频道")
            if request.requester_id not in self.config.bot.admin_ids:
                raise HistoryError("access_denied", "只有管理员可以使用私信历史")
            return
        if not isinstance(channel, (discord.abc.GuildChannel, discord.Thread)):
            raise HistoryError("access_denied", "目标频道不是服务器频道或帖子")
        guild = getattr(channel, "guild", None)
        if guild is None or guild.id != request.guild_id:
            raise HistoryError("access_denied", "频道不属于请求的服务器")
        me = guild.me
        if me is None:
            raise HistoryError("access_denied", "无法确认 Bot 的服务器成员身份")
        if not self._can_read_history_channel(channel, me):
            raise HistoryError("access_denied", "Bot 缺少读取目标频道的权限")
        if isinstance(channel, discord.Thread) and channel.is_private():
            await self._ensure_private_thread_access(channel, me, "Bot")

        # 调用者必须当前仍是目标 Guild 成员，并拥有目标频道读取权限。
        member = guild.get_member(request.requester_id)
        if member is None:
            try:
                member = await guild.fetch_member(request.requester_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                raise HistoryError("access_denied", "请求者不在目标服务器")
        if not self._can_read_history_channel(channel, member):
            raise HistoryError("access_denied", "请求者缺少读取目标频道的权限")
        if isinstance(channel, discord.Thread) and channel.is_private():
            await self._ensure_private_thread_access(
                channel, member, "请求者"
            )

        allowed = self.config.llm.allow_channels
        parent_id = getattr(channel, "parent_id", None)
        if request.channel_id not in allowed and parent_id not in allowed:
            raise HistoryError("access_denied", "目标频道不在授权列表中")

    @staticmethod
    def _can_read_history_channel(
        channel: discord.abc.GuildChannel | discord.Thread,
        member: discord.abc.User | discord.Member,
    ) -> bool:
        """Thread 继承父频道视图权限，同时保留 Thread 自身历史读取判断。"""
        permissions = channel.permissions_for(member)  # type: ignore[arg-type]
        if not permissions.view_channel or not permissions.read_message_history:
            return False
        if isinstance(channel, discord.Thread):
            parent = channel.parent
            if parent is None:
                return False
            parent_permissions = parent.permissions_for(member)  # type: ignore[arg-type]
            if not parent_permissions.view_channel:
                return False
        return True

    async def _is_private_thread_member(
        self,
        thread: discord.Thread,
        member: discord.abc.User | discord.Member,
    ) -> bool:
        try:
            members = await thread.fetch_members()
        except (discord.Forbidden, discord.HTTPException):
            return False
        return any(item.id == member.id for item in members)

    async def _ensure_private_thread_access(
        self,
        thread: discord.Thread,
        member: discord.abc.User | discord.Member,
        label: str,
    ) -> None:
        permissions = thread.permissions_for(member)  # type: ignore[arg-type]
        if permissions.administrator or permissions.manage_threads:
            return
        if not await self._is_private_thread_member(thread, member):
            raise HistoryError(
                "access_denied", f"{label}不是该私有帖子的成员"
            )

    async def on_ready(self) -> None:
        if self._ready_logged:
            return
        self._ready_logged = True
        log.info(
            "Bot 已登录 user=%s",
            self.user,
            extra={"event": "gateway_ready"},
        )

    async def on_thread_create(self, thread: discord.Thread) -> None:
        config = self.config
        if not config.track.new_thread_from_allowed_channels:
            return
        if thread.parent_id not in config.bot.allowed_channels:
            return
        pool = self.database.require_pool()
        await check_and_create_user(pool, thread.owner_id)
        async with pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT track_new_thread FROM users WHERE user_id = %s",
                    (thread.owner_id,),
                )
                result = await cursor.fetchone()
        if result and result[0] == 0:
            return
        try:
            self.thread_creation_queue.put_nowait(thread)
        except asyncio.QueueFull:
            self.health.record_failure("thread_notifier", "queue_full")
            log.error(
                "新帖通知队列已满，拒绝本次通知 thread_id=%s",
                thread.id,
                extra={"event": "track_queue_full"},
            )

    async def thread_processor_task(self) -> None:
        await self.wait_until_ready()
        queue = self.thread_creation_queue
        while not self.is_closed():
            try:
                thread = await queue.get()
            except asyncio.CancelledError:
                raise
            try:
                await self._send_new_thread_notice(thread)
                self.health.record_success("thread_notifier")
            except asyncio.CancelledError:
                raise
            except Exception:
                self.health.record_failure("thread_notifier", "send_failed")
                log.exception(
                    "新帖通知发送失败 thread_id=%s",
                    thread.id,
                    extra={"event": "track_notice_failed"},
                )
            finally:
                queue.task_done()
            await asyncio.sleep(1)

    async def _send_new_thread_notice(self, thread: discord.Thread) -> None:
        config = self.config
        max_attempts = 3
        attempt_delay = 10
        url = f"https://discord.com/channels/{thread.guild.id}/{thread.id}"
        text = config.track.new_thread_embed_text.replace(
            "{{author}}", f"<@{thread.owner_id}>"
        ).replace("{{thread_url}}", url)
        embed = discord.Embed(
            title=config.track.new_thread_embed_title,
            description=text,
            color=discord.Color.blue(),
        ).set_footer(text=f"✅已发送 | At {get_utc8_now_str()}")
        for attempt in range(max_attempts):
            try:
                await thread.send(embed=embed, view=TrackNewThreadView())
                return
            except Forbidden as exc:
                if exc.code != 40058 or attempt >= max_attempts - 1:
                    raise
                log.info(
                    "帖子尚未就绪，等待重试 thread_id=%s attempt=%s",
                    thread.id,
                    attempt + 1,
                    extra={"event": "track_notice_retry"},
           )
                await asyncio.sleep(attempt_delay)
