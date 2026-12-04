from __future__ import annotations
import discord
from discord import app_commands ,Interaction
from discord.ext import commands
import datetime
import os
import psutil
import asyncio 
from src.config import get_config, get_utc8_now_str
from src.track.track_ui import SubscriptionView, UserPanel , PermissionManageView
from src.track.db import check_and_create_user
from src.track.rules import (
    TrackError,
    chunk_recipients,
    error_text,
    normalize_mention_batch,
    normalize_mention_delay_seconds,
    safe_sql_error,
)
from src.track.service import (
    count_update_notifications,
    ensure_feed,
    fetch_feed_state,
    grant_update,
    set_track_new_thread,
)
from typing import Any
import logging
log = logging.getLogger(__name__)
# --- 指令注册函数 ---
def setup_commands(tree: app_commands.CommandTree, guild: discord.Object, include_global: bool = True):
    """将所有指令添加到指令树中"""
    if guild:
        tree.add_command(CommandGroup_bot(name="bot", description="机器人指令"), guild=guild)
        tree.add_command(reload_bot_settings, guild=guild)
        tree.add_command(create_update_feed, guild=guild)
        tree.add_command(update_feed, guild=guild)
        tree.add_command(review_subscription, guild=guild)
        tree.add_command(manage_permission, guild=guild)
    if include_global:
        tree.add_command(manage_subscription_panel)

async def is_admin_user(interaction: Interaction) -> bool:
    bot = interaction.client
    if interaction.user.id in getattr(bot, "ADMIN_IDS", get_config().bot.admin_ids):
        return True

    if isinstance(bot, commands.Bot):
        try:
            return await bot.is_owner(interaction.user)
        except Exception as e:
            log.warning(f"检查 Bot owner 身份失败: {e}")

    return False

async def _safe_edit_original(
    interaction: Interaction, *, event: str, **kwargs: Any
) -> None:
    """业务完成后更新原响应；失败只记录，不重复执行业务。"""

    try:
        await interaction.edit_original_response(**kwargs)
    except Exception as exc:
        log.warning(
            "Track 交互最终响应失败 event=%s type=%s",
            event,
            type(exc).__name__,
            extra={
                "event": "track_interaction_response_failed",
                "stage": event,
                "exception_type": type(exc).__name__,
            },
        )


async def _safe_followup(
    interaction: Interaction, *, event: str, **kwargs: Any
) -> None:
    """业务完成后发送后续消息；失败只记录，不重复执行业务。"""

    try:
        await interaction.followup.send(**kwargs)
    except Exception as exc:
        log.warning(
            "Track 交互最终响应失败 event=%s type=%s",
            event,
            type(exc).__name__,
            extra={
                "event": "track_interaction_response_failed",
                "stage": event,
                "exception_type": type(exc).__name__,
            },
        )


async def send_admin_denied_message(interaction: Interaction):
    denied_text = "❌ 权限不足：只有 Bot 主人或配置在 ADMIN_IDS 中的用户可以使用此命令。"
    if interaction.response.is_done():
        try:
            await interaction.edit_original_response(content=denied_text)
        except Exception:
            await interaction.followup.send(denied_text, ephemeral=True)
    else:
        await interaction.response.send_message(denied_text, ephemeral=True)
def _notification_failure_embed(bot: Any, update_text: str, processed: int, total: int, reason: str) -> discord.Embed:
    """更新已提交但通知失败时的稳定展示。"""
    description = f"{update_text}\n\n⚠️ 更新已提交，通知失败（{processed}/{total}）：{reason}"
    embed = discord.Embed(
        title=bot.UPDATE_TITLE,
        description=description,
        color=discord.Color.red(),
    )
    embed.set_footer(text=f"运行状态：⚠️ 更新已提交，通知失败 | {get_utc8_now_str()}")
    return embed



@app_commands.guild_only()
class CommandGroup_bot(app_commands.Group): #查询BOT运行状态command    
    @app_commands.command(name="运行状态", description="查询目前Bot的运行状态，仅 Bot 主人/管理员可用")
    async def hello(self, interaction: discord.Interaction):
        # is_owner 与 psutil 采样都可能阻塞，先完成首次响应。
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await is_admin_user(interaction):
            await send_admin_denied_message(interaction)
            return
        bot: Any = interaction.client
        mem = psutil.virtual_memory()   
        mem_total = mem.total / (1024*1024)
        mem_available = mem.available / (1024*1024)
        mem_available_usage = (mem_available/ mem_total)*100   # 整个物理内存使用率
        process = psutil.Process(os.getpid())
        # 采样必须放到线程中，避免阻塞事件循环影响其他交互的首次响应。
        cpu_usage = await asyncio.to_thread(process.cpu_percent, 1)

        memory_info = process.memory_info()
        memory_mb = memory_info.rss / (1024 * 1024)  # 转换为MB

        latency = bot.latency * 1000

        uptime_delta = datetime.datetime.now(datetime.timezone.utc) - bot.start_time
        guild_count = len(bot.guilds)

        embed = discord.Embed(title="Bot 运行状态", color=discord.Color.blue())
        embed.add_field(name="CPU 使用率", value=f"{cpu_usage:.2f}%", inline=True)
        embed.add_field(name="内存使用量", value=f"{memory_mb:.2f} MB", inline=True)
        embed.add_field(name="内存总量/可使用:",value=f"{mem_total:.2f}/{mem_available:.2f}MB（可用:    {mem_available_usage:.2f}%）", inline=True)
        embed.add_field(name="PING延迟", value=f"{latency:.2f} ms", inline=True)
        embed.add_field(name="服务中服务器", value=f"`{guild_count} 个`", inline=True)
        days = uptime_delta.days
        hours, remainder = divmod(uptime_delta.seconds, 3600)
        minutes, _ = divmod(remainder, 60)
        uptime_str = f"{days}天 {hours}小时 {minutes}分钟"
        embed.add_field(name="运行时长", value=uptime_str, inline=False)
        utc_plus_8 = datetime.timezone(datetime.timedelta(hours=8))
        start_time_utc8 = bot.start_time.astimezone(utc_plus_8)
        start_time_str = start_time_utc8.strftime("%Y-%m-%d %H:%M:%S")
        embed.set_footer(text=f"机器人启动于: {start_time_str}")    
        await _safe_edit_original(interaction, event="status_done", embed=embed)

@app_commands.command(name="重载bot设置", description="热重载 .env 与 LLM 提示词，仅 Bot 主人/管理员可用")
@app_commands.guild_only()
async def reload_bot_settings(interaction: discord.Interaction):
    bot: Any = interaction.client
    # 权限检查可能触发 application_info 请求；先确认交互再检查。
    await interaction.response.defer(ephemeral=True)
    if not await is_admin_user(interaction):
        await send_admin_denied_message(interaction)
        return

    try:
        reload_report = await bot.reload_runtime_settings()
        module_lines = []
        for module_name, status in reload_report["module_statuses"]:
            display_name = module_name.replace("src.", "")
            if status == "ok":
                module_lines.append(f"✅ {display_name}")
            else:
                module_lines.append(f"⏭️ {display_name}")

        embed = discord.Embed(
            title="Bot 设置重载完成",
            description="已重新加载 .env、LLM 相关提示词与运行时配置。",
            color=discord.Color.green()
        )
        embed.add_field(name="Summary 功能", value="开启" if reload_report["summary_enabled"] else "关闭", inline=True)
        embed.add_field(name="LLM Chat 功能", value="开启" if reload_report["llm_chat_enabled"] else "关闭", inline=True)
        embed.add_field(name="管理员数量", value=str(reload_report["admin_count"]), inline=True)
        embed.add_field(name="日志级别", value=reload_report["log_level"], inline=True)
        embed.add_field(name="重载模块", value="\n".join(module_lines), inline=False)
        embed.set_footer(text=f"完成时间: {get_utc8_now_str()}")
    except Exception as e:
        log.error(f"重载 Bot 设置失败: {e}", exc_info=True)
        await _safe_edit_original(
            interaction,
            event="reload_failed",
            content=(
                f"❌ 重载失败：{e}\n请检查 .env、提示词文件或日志输出。"
            ),
        )
        return
    # 配置已经发布，最终响应失败不得被误报为业务失败。
    await _safe_edit_original(interaction, event="reload_done", embed=embed)

@app_commands.command(name="创建更新推流", description="为一个帖子开启更新订阅功能")
async def create_update_feed(interaction: discord.Interaction):
    bot: Any = interaction.client
    if not isinstance(interaction.channel, discord.Thread) or interaction.channel.parent_id not in bot.ALLOWED_CHANNELS:
        await interaction.response.send_message("❌ 此指令只能在指定的论坛频道的帖子中使用。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=False) 
    thread_channel: discord.Thread = interaction.channel
    if not thread_channel.owner_id:
        await interaction.followup.send("❌ 严重错误：无法获取帖子的 `owner_id`。", ephemeral=True)
        return

    #check
    if interaction.user.id != thread_channel.owner_id:
        await interaction.followup.send("❌ 只有帖子作者可以创建更新推流。", ephemeral=True)
        return
    guild = interaction.guild or thread_channel.guild
    if guild is None:
        await interaction.followup.send("❌ 无法获取服务器信息。", ephemeral=True)
        return

    try:
        feed = await ensure_feed(
            bot.db_pool, thread_channel.id, guild.id, thread_channel.owner_id
        )
    except TrackError as err:
        await interaction.followup.send(f"❌ {error_text(err.code)}", ephemeral=True)
        return
    except Exception as err:
        log.error(
            "创建更新推流失败 thread_id=%s error=%s",
            thread_channel.id,
            safe_sql_error(err),
        )
        await interaction.followup.send(
            f"❌ {bot.EMBED_ERROR}\n错误编号: {safe_sql_error(err)}",
            ephemeral=True,
        )
        return

    # 数据库事务已提交，以下全部是外部操作。
    if not feed.created:
        embed = discord.Embed(title=bot.EMBED_TITLE, description=f"ℹ️ 这个帖子已经开启了更新推流功能。\n\n{bot.EMBED_TEXT}", color=discord.Color.blue())
        await interaction.followup.send(embed=embed, view=SubscriptionView(), ephemeral=True)
        return

    try:
        await set_track_new_thread(bot.db_pool, thread_channel.owner_id, True)
    except Exception as err:
        log.error(
            "新帖提醒状态更新失败 user_id=%s error=%s",
            thread_channel.owner_id,
            safe_sql_error(err),
        )
        await _safe_followup(
            interaction,
            event="feed_create_notice_failed",
            content=(
                "⚠️ 已创建更新推流，但新帖自动提醒状态更新失败"
                f"（{safe_sql_error(err)}）。"
            ),
            ephemeral=True,
        )

    embed = discord.Embed(title=bot.EMBED_TITLE, description=bot.EMBED_TEXT, color=discord.Color.blue())
    await _safe_followup(
        interaction,
        event="feed_create_done",
        embed=embed,
        view=SubscriptionView(),
    )


@app_commands.command(name="查看订阅入口",description="查看当前帖子的订阅入口")
async def review_subscription(interaction: discord.Interaction):
    bot: Any = interaction.client
    if not isinstance(interaction.channel, discord.Thread) or interaction.channel.parent_id not in bot.ALLOWED_CHANNELS:
        await interaction.response.send_message("❌ 此指令只能在指定的论坛频道的帖子中使用。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True) 
    if not interaction.channel.id:
        await interaction.followup.send("❌ 严重错误：无法获取帖子的id。", ephemeral=True)
        return
    channel = interaction.channel
    try:
        await check_and_create_user(bot.db_pool, interaction.user.id)
        state = await fetch_feed_state(bot.db_pool, channel.id)
    except Exception as err:
        log.error("查看订阅入口失败 thread_id=%s error=%s", channel.id, safe_sql_error(err))
        await interaction.followup.send(
            f"❌ {error_text('database')}\n错误编号: {safe_sql_error(err)}",
            ephemeral=True,
        )
        return

    if state is None:
        await interaction.followup.send("❌ Error : 该帖子未启用更新推流，请联系帖主",ephemeral=True)
        return

    last_update_url = state["last_update_url"]
    if not last_update_url:
        guild_id = interaction.guild_id or getattr(channel, "guild_id", 0) or 0
        url = f"https://discord.com/channels/{guild_id}/{channel.id}/0"
        text = f"目前帖子还没有最新的订阅\n你可以在这里看到首楼->{url}"
        embed = discord.Embed(title=bot.EMBED_TITLE,description=text,color=discord.Color.blue())
        await interaction.followup.send(embed=embed,view=SubscriptionView(),ephemeral=True)
        return

    text = (
        f"最近一次的更新->{last_update_url}\n"
        f"更新类型->{state['last_update_type']}\n\n"
        f"作者的话:{state['last_update_message']}"
    )
    embed = discord.Embed(title=bot.EMBED_TITLE,description=text,color=discord.Color.blue())
    embed.set_footer(text=f"最后一次更新在:{state['last_update_at']} |在下方更改你的订阅状态")
    await interaction.followup.send(embed=embed,view=SubscriptionView(),ephemeral=True)




@app_commands.command(name="控制面板",description="在Bot的私信以及公屏均可调用~")
async def manage_subscription_panel(interaction: discord.Interaction):
    bot: Any = interaction.client
    user = interaction.user
    # 计数查询必须先经过首次响应，避免数据库等待占满 3 秒窗口。
    await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        await check_and_create_user(bot.db_pool, user.id)
        thread_update_count, author_update_count = await count_update_notifications(
            bot.db_pool, user.id
        )
    except Exception as err:
        log.error("控制面板查询失败 user_id=%s error=%s", user.id, safe_sql_error(err))
        await _safe_edit_original(
            interaction,
            event="panel_failed",
            content=(
                f"❌ {error_text('database')}\n错误编号: {safe_sql_error(err)}"
            ),
        )
        return
    
    description_text = bot.DM_PANEL_TEXT.replace(
        "{{user}}", user.mention
    ).replace(
        "{{thread_update_number}}", str(thread_update_count)
    ).replace(
        "{{author_update_number}}", str(author_update_count)
    )

    embed = discord.Embed(
        title=bot.DM_PANEL_TITLE,
        description=description_text,
        color=discord.Color.blurple()
    ).set_footer(text=f"将在5分钟后消失... |At {get_utc8_now_str()}")
    view = UserPanel()

    await _safe_edit_original(
        interaction, event="panel_done", embed=embed, view=view
    )

@app_commands.command(name="更新推流", description="为一个帖子发送更新推流") #更新推流command
@app_commands.describe(
    update_type="此次更新的类型",
    url="这次更新的链接URL",
    message="这次更新的简要描述(400字以内)"
)
@app_commands.choices(
    update_type=[
        app_commands.Choice(name="发行版(Release)", value="release"),
        app_commands.Choice(name="测试版(Test)", value="test"),
    ]
)
async def update_feed(interaction: discord.Interaction, update_type: app_commands.Choice[str], url: str, message: str="无"):
    bot: Any = interaction.client
    user = interaction.user
    thread = interaction.channel

    if not isinstance(thread, discord.Thread) or thread.parent_id not in bot.ALLOWED_CHANNELS:
        await interaction.response.send_message("❌ 此指令只能在指定的论坛频道的帖子中使用。", ephemeral=True)
        return

    guild = interaction.guild or thread.guild
    if guild is None:
        await interaction.response.send_message("❌ 无法获取服务器信息。", ephemeral=True)
        return
    guild_id = guild.id
    valid_url = f"https://discord.com/channels/{guild_id}/"

    if not url.startswith(valid_url):
        await interaction.response.send_message(
            f"❌ 提供的URL无效。链接必须是本服务器内的消息链接。\n"
            f"它应该以 `{valid_url}` 开头。"
            f"而您提供的URL为`{url}`",
            ephemeral=True
        )
        return

    await interaction.response.defer()
    status_embed = discord.Embed(
        title=bot.UPDATE_TITLE,
        description="正在收集必要的数据中...",
        color=discord.Color.blue(),
    ).set_footer(text=f"运行状态：准备中...|{discord.utils.format_dt(datetime.datetime.now(), 'T')}")
    await interaction.followup.send(embed=status_embed)
    response_message = await interaction.original_response()

    try:
        commit = await grant_update(
            bot.db_pool,
            thread.id,
            guild_id,
            user.id,
            update_type.value,
            url,
            message,
        )
    except TrackError as err:
        await response_message.edit(content=f"❌ {error_text(err.code)}")
        return
    except Exception as err:
        log.error(
            "更新推流写入失败 thread_id=%s error=%s",
            thread.id,
            safe_sql_error(err),
        )
        await response_message.edit(
            content=f"❌ {bot.UPDATE_ERROR}\n错误编号: {safe_sql_error(err)}"
        )
        return

    # --- 业务事实已提交，以下为 Discord 通知，失败不回滚更新事实 ---
    update_text_template = bot.UPDATE_TEXT.replace("{{author}}", user.mention).replace("{{text}}", message).replace("{{url}}", url)
    recipients = commit.recipients
    total_users = len(recipients)

    if total_users == 0:
        final_embed = discord.Embed(title=bot.UPDATE_TITLE, description=update_text_template, color=discord.Color.blue())
        final_embed.set_footer(text=f"运行状态：✅没有需要通知的用户|{get_utc8_now_str()}")
        await response_message.edit(embed=final_embed)
        return

    batch_size = normalize_mention_batch(bot.UPDATE_MENTION_MAX_NUMBER)
    mention_delay = normalize_mention_delay_seconds(bot.UPDATE_MENTION_DELAY)
    update_embed = discord.Embed(title=bot.UPDATE_TITLE, description=update_text_template, color=discord.Color.green())
    processed_users = 0

    for batch in chunk_recipients(recipients, batch_size):
        mention_string = " ".join(f"<@{uid}>" for uid in batch)
        try:
            ghosted_message = await thread.send(mention_string)
            await ghosted_message.delete()
        except Exception as err:
            log.error(
                "提及通知发送失败 thread_id=%s processed=%s total=%s error=%s",
                thread.id,
                processed_users,
                total_users,
                type(err).__name__,
            )
            try:
                await response_message.edit(
                    embed=_notification_failure_embed(
                        bot, update_text_template, processed_users, total_users,
                        "无法发送提及通知，请检查机器人权限。",
                    )
                )
            except Exception as display_err:
                log.warning(
                    "通知失败展示更新失败 thread_id=%s processed=%s total=%s error=%s",
                    thread.id,
                    processed_users,
                    total_users,
                    type(display_err).__name__,
                )
            return

        processed_users += len(batch)
        update_embed.set_footer(text=f"运行状态：正在通知 {processed_users}/{total_users}|{get_utc8_now_str()}")
        try:
            await response_message.edit(embed=update_embed)
        except Exception as err:
            log.warning(
                "进度展示更新失败 thread_id=%s processed=%s total=%s error=%s",
                thread.id,
                processed_users,
                total_users,
                type(err).__name__,
            )

        if mention_delay > 0:
            await asyncio.sleep(mention_delay)

    final_embed = discord.Embed(title=bot.UPDATE_TITLE, description=update_text_template, color=discord.Color.green())
    final_embed.set_footer(text=f"运行状态：✅已通知 {processed_users}/{total_users} | {get_utc8_now_str()}")
    try:
        await response_message.edit(embed=final_embed)
    except Exception as err:
        log.warning(
            "最终通知展示更新失败 thread_id=%s processed=%s total=%s error=%s",
            thread.id,
            processed_users,
            total_users,
            type(err).__name__,
        )



@app_commands.command(name="管理当前帖子权限组",description="管理当前帖子可用更新推流的权限组")
async def manage_permission(interaction: discord.Interaction):
    bot: Any = interaction.client
    if not isinstance(interaction.channel, discord.Thread) or interaction.channel.parent_id not in bot.ALLOWED_CHANNELS:
        await interaction.response.send_message("❌ 此指令只能在指定的论坛频道的帖子中使用。", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True) 
    thread_channel: discord.Thread = interaction.channel
    if not thread_channel.owner_id:
        await interaction.followup.send("❌ 严重错误：无法获取帖子的 `owner_id`。", ephemeral=True)
        return
    if interaction.user.id != thread_channel.owner_id:
        await interaction.followup.send("❌ 只有帖子作者可以管理权限组。", ephemeral=True)
        return
    
    try:
        state = await fetch_feed_state(bot.db_pool, thread_channel.id)
    except Exception as err:
        log.error(
            "读取帖子权限组失败 thread_id=%s error=%s",
            thread_channel.id,
            safe_sql_error(err),
        )
        await interaction.followup.send(
            f"❌ {error_text('database')}\n错误编号: {safe_sql_error(err)}",
            ephemeral=True,
        )
        return

    if state is None:
        await interaction.followup.send("❌ 错误：此帖子尚未开启推流更新，该功能不可用", ephemeral=True)
        return

    view = PermissionManageView(
        bot=bot,
        thread_id=thread_channel.id,
        guild_id=int(
            state["guild_id"]
            or interaction.guild_id
            or getattr(thread_channel, "guild_id", 0)
            or 0
        ),
        author_id=state["author_id"],
        initial_permissions=[
            state["thread_permission_group_1"],
            state["thread_permission_group_2"],
            state["thread_permission_group_3"],
            state["thread_permission_group_4"],
        ],
    )
    embed = view.create_embed()
    await interaction.followup.send(embed=embed, view=view, ephemeral=True)