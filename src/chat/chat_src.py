import asyncio
import logging
import time

import discord
from discord.ext import commands

from src.agent.models import AgentRequest, AgentState
from src.agent.service import AgentService
from src.chat.chat_aux import ChatHistoryTemplate, chat_prompt_callback
from src.config import AppConfig, ChatSettings, get_config, read_text
from src.core.diagnostics import exception_chain_types
from src.core.thinking import extract_reply_body
from src.discord_output import smart_split_message
from src.llm import LLMService, MediaService, Message, Role, TextPart
from src.scheduler.models import HistoryRequest
from src.tools.models import ToolContext, ToolDefinition
from src.tools.runtime import ToolRuntime


def load_chat_prompts(
    chat: ChatSettings, mode: str
) -> tuple[str, str, str]:
    """按实际工具模式读取提示词。

    Native 与 Disabled 模式不使用两个 Prefix Prompt；缺少对应文件不能成为
    这两类合法配置的初始化依赖。Custom 模式下第二个返回值是 Assistant
    Prefix Prompt，第三个返回值是 Tool Retry Prefix Prompt。
    """

    system_prompt = read_text(chat.prompt_file)
    if mode != "custom":
        return system_prompt, "", ""
    return (
        system_prompt,
        read_text(chat.prefix_prompt_file),
        read_text(chat.tool_retry_prefix_prompt_file),
    )


def _merge_trigger_message(
    messages: list[discord.Message],
    trigger_message: discord.Message,
    limit: int,
) -> list[discord.Message]:
    """确保触发 Chat 的消息存在于上下文中。

    输入与输出均为 Newest -> Oldest，保持 ChatHistoryTemplate 的
    既有契约。补偿时按消息 ID 去重，按雪花 ID 降序排列，并保留
    最新的 limit 条。
    """

    if limit <= 0:
        return []
    if any(item.id == trigger_message.id for item in messages):
        return messages[:limit]
    merged = [item for item in messages if item.id != trigger_message.id]
    merged.append(trigger_message)
    merged.sort(key=lambda item: item.id, reverse=True)
    return merged[:limit]


def compose_display_text(text: str, mode: str) -> str:
    """把模型输出转换为对外显示的正文。

    Custom 模式先按 ``<||reply_end||>`` 截断控制字符之后的续写内容，
    再按思考结束标记取正文。两项处理都只作用于展示文本，不修改
    Agent 内部上下文。
    """

    raw = text
    if mode == "custom" and "<||reply_end||>" in raw:
        raw = raw.split("<||reply_end||>")[0]
    return extract_reply_body(raw)


class LLM_Chat(commands.Cog):
    def __init__(
        self,
        bot,
        config: AppConfig | None = None,
        tools: ToolRuntime | None = None,
        media: MediaService | None = None,
    ):
        self.bot = bot
        cfg = config or get_config()
        self.config = cfg
        self.tools = tools or bot.tools
        self._media = media
        self.llm = LLMService(
            cfg.llm,
            media=media or MediaService(cfg.media),
            owns_media=media is None,
        )
        self.agent = AgentService(self.llm, self.tools, cfg.agent)
        (
            self.system_prompt,
            self.prefix_prompt,
            self.tool_retry_prefix_prompt,
        ) = load_chat_prompts(cfg.chat, cfg.llm.tool_call_mode)
        self.log = logging.getLogger("LLM_Chat")

    def update_config(self, config: AppConfig) -> None:
        """L1 快照更新：保留服务代际，只刷新提示词与业务参数。"""

        self.config = config
        self.agent.settings = config.agent
        (
            self.system_prompt,
            self.prefix_prompt,
            self.tool_retry_prefix_prompt,
        ) = load_chat_prompts(config.chat, config.llm.tool_call_mode)

    async def close(self):
        await self.agent.wait_idle(30.0)
        await self.llm.close()

    def is_channel_allowed(self, channel):
        allow_channels = self.config.llm.allow_channels
        if channel.id in allow_channels:
            return True
        if hasattr(channel, "parent_id") and channel.parent_id in allow_channels:
            return True
        return False

    def is_triggered(self, message: discord.Message) -> bool:
        if isinstance(message.channel, discord.DMChannel):
            return True
        if self.bot.user in message.mentions:
            return True
        if message.reference and message.reference.cached_message:
            if message.reference.cached_message.author.id == self.bot.user.id:
                return True
        return False

    async def _fetch_anchored_history(
        self, trigger_message: discord.Message, limit: int | None = None
    ) -> list[discord.Message]:
        history_limit = (
            self.config.chat.history_limit if limit is None else limit
        )
        request = HistoryRequest(
            guild_id=trigger_message.guild.id if trigger_message.guild else 0,
            channel_id=trigger_message.channel.id,
            requester_id=trigger_message.author.id,
            requested_count=history_limit,
            before_message_id=trigger_message.id + 1,
            context="chat",
            timeout=self.config.chat.history_timeout,
        )
        messages = await self.bot.history.fetch(request)
        # HistoryService 返回 Oldest -> Newest；ChatHistoryTemplate 的
        # 既有输入契约是 Newest -> Oldest。
        ordered = list(reversed(messages))
        return _merge_trigger_message(ordered, trigger_message, history_limit)

    def _build_system_prompt(
        self,
        seed: int,
        mode: str,
        context: ToolContext,
        visible: tuple[ToolDefinition, ...],
    ) -> str:
        suffix = f"\n[System Seed : {seed}]。"
        if mode == "custom":
            suffix += (
                "当需要调用工具时，输出 <custom_tool_call> 标签；"
                "准备回答用户时，以 <||reply_end||> 结尾。"
            )
        elif mode == "native":
            suffix += "按原生工具协议正常结束，不要输出 Custom 工具标签。"
        else:
            suffix += "直接回复用户，不要输出任何工具标签。"
        system = self.system_prompt + suffix
        if mode == "custom":
            custom_prompt = self.tools.custom_tools_prompt(
                context,
                self.config.agent.max_visible_tools,
                visible,
            )
            if custom_prompt:
                system += "\n" + custom_prompt
        return system

    async def _send_reply(
        self,
        message: discord.Message,
        text: str,
        input_tokens: int | None,
        output_tokens: int | None,
        latency_s: float,
    ) -> None:
        chunks = smart_split_message(text)
        total = len(chunks)
        for index, chunk in enumerate(chunks):
            footer = [
                f"Chunk:{index}/{total - 1}" if total > 1 else None,
                f"Time:{latency_s}s",
                f"In:{input_tokens if input_tokens is not None else '?'}t",
                f"Out:{output_tokens if output_tokens is not None else '?'}t",
            ]
            footer_str = " | ".join(filter(None, footer))
            message_text = f"{chunk}\n\n-# {footer_str}"
            if index == 0:
                await message.reply(
                    message_text, mention_author=False, suppress_embeds=True
                )
            else:
                await asyncio.sleep(1)
                await message.channel.send(message_text, suppress_embeds=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        if self.bot.tools.is_user_blacklisted(message.author.id):
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        if is_dm:
            if message.author.id not in self.config.bot.admin_ids:
                return
        else:
            if not self.is_channel_allowed(message.channel):
                return
            if not self.is_triggered(message):
                return

        cfg = self.config
        permissions = getattr(message.author, "guild_permissions", None)
        guild_permissions = (
            frozenset(
                name for name, value in permissions if value
            )
            if permissions is not None and message.guild is not None
            else frozenset()
        )
        context = ToolContext(
            agent_id="",
            user_id=message.author.id,
            guild_id=message.guild.id if message.guild else None,
            channel_id=message.channel.id,
            trigger_message_id=message.id,
            is_admin=message.author.id in cfg.bot.admin_ids,
            guild_permissions=guild_permissions,
        )
        try:
            async with message.channel.typing():
                history = await self._fetch_anchored_history(message)
                processor = ChatHistoryTemplate(
                    bot_user=self.bot.user,
                    admin_ids=set(cfg.bot.admin_ids),
                    # 触发消息 ID 用于区分当前输入与历史上下文、
                    # 系统生成的描述和媒体失败占位。
                    trigger_message_id=message.id,
                )
                messages = await processor.parse_messages(
                    history, chat_prompt_callback
                )
                messages = await processor.finalize_prompt(
                    messages, chat_prompt_callback
                )
                mode = cfg.llm.tool_call_mode
                visible = (
                    self.tools.visible(
                        context, cfg.agent.max_visible_tools
                    )
                    if mode != "disabled"
                    else ()
                )
                system = self._build_system_prompt(
                    processor.seed, mode, context, visible
                )
                if mode == "custom":
                    messages.append(
                        Message(
                            role=Role.ASSISTANT,
                            parts=(TextPart(self.prefix_prompt),),
                        )
                    )
                request = AgentRequest(
                    messages=tuple(messages),
                    system=system,
                    tool_mode=mode,
                    prefix_prompt=self.prefix_prompt,
                    tool_retry_prefix_prompt=self.tool_retry_prefix_prompt,
                    max_rounds=cfg.chat.max_tool_rounds,
                    max_calls=cfg.agent.max_tool_calls,
                    stop_sequences=(
                        ("<||tool_end||>", "<||reply_end||>")
                        if mode == "custom"
                        else ()
                    ),
                    stream=cfg.llm.stream,
                    # 聊天上下文中的图片是可选媒体；单张失败不应中断整轮回复。
                    optional_images=True,
                    # 当前触发消息的真实业务输入位置；历史文字、
                    # 时间、成员列表与失败占位都不参与该判断。
                    input_source=processor.input_source,
                    tool_definitions=visible,
                )
                started = time.time()
                result = await self.agent.run(request, context)
                latency = round(time.time() - started, 3)
                if result.state is not AgentState.COMPLETED:
                    if not result.text:
                        if result.error_code == "empty_input":
                            reply = (
                                "当前消息没有有效内容，"
                                "请补充文字或重新发送图片。"
                            )
                        else:
                            reply = (
                                "处理失败: "
                                f"{result.error_code or result.state.value}"
                            )
                        await message.reply(reply, mention_author=False)
                        return
                display = compose_display_text(result.text, mode)
                if not display:
                    display = "*(Thinking... or Empty Response)*"
                await self._send_reply(
                    message,
                    display,
                    result.usage.input_tokens,
                    result.usage.output_tokens,
                    latency,
                )
        except Exception as exc:
            self.log.error(
                "Chat 处理失败 type=%s chain=%s",
                type(exc).__name__,
                exception_chain_types(exc),
                extra={
                    "event": "chat_processing_failed",
                    "exception_type": type(exc).__name__,
                    "exception_chain": exception_chain_types(exc),
                },
            )
            try:
                await message.add_reaction("❌")
            except Exception:
                pass
