"""Lottery 指令入口。

所有指令只调用 LotteryService，不直接写业务状态；发布入口的 Discord
发送通过回调交给本模块，避免在数据库事务内等待网络。
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Optional

import discord
from discord import app_commands

from src.config import get_config
from src.lottery.access import build_channel_access_checker
from src.lottery.models import (
    DrawOutcome,
    LotteryConfigError,
    LotteryEvent,
    LotteryLifecycle,
    ParticipationMode,
    RandomMode,
    parse_draw_time,
    parse_role_ids,
    split_lines,
)
from src.lottery.service import LotteryService
from src.lottery.ui import (
    LotteryPreviewView,
    build_entry_embed,
    build_entry_view,
    build_preview_embed,
    get_service,
)

log = logging.getLogger(__name__)

STATUS_CHOICES = [
    app_commands.Choice(name="全部", value="all"),
    app_commands.Choice(name="预览", value=LotteryLifecycle.PREVIEW.value),
    app_commands.Choice(name="发布中", value=LotteryLifecycle.PUBLISHING.value),
    app_commands.Choice(name="进行中", value=LotteryLifecycle.ACTIVE.value),
    app_commands.Choice(name="开奖中", value=LotteryLifecycle.DRAWING.value),
    app_commands.Choice(name="已开奖", value=LotteryLifecycle.DRAWN.value),
    app_commands.Choice(name="交付中", value=LotteryLifecycle.DELIVERING.value),
    app_commands.Choice(name="已完成", value=LotteryLifecycle.FINISHED.value),
    app_commands.Choice(name="已取消", value=LotteryLifecycle.CANCELLED.value),
    app_commands.Choice(name="异常", value=LotteryLifecycle.ERROR.value),
]


def setup_lottery_commands(
    tree: app_commands.CommandTree, guild: discord.Object
) -> None:
    tree.add_command(lottery_group, guild=guild)


lottery_group = app_commands.Group(name="lottery", description="抽奖相关指令")


def build_role_text(required_role_ids: tuple[int, ...]) -> str:
    if not required_role_ids:
        return "无"
    return " ".join(f"<@&{role_id}>" for role_id in required_role_ids)


def build_join_requirement_text(min_join_days: int) -> str:
    if min_join_days <= 0:
        return "无"
    return f"加入服务器满 {min_join_days} 天"


def _format_time(value: datetime.datetime | None) -> str:
    if value is None:
        return "未知"
    return value.strftime("%Y-%m-%d %H:%M")


def _is_admin(interaction: discord.Interaction) -> bool:
    bot: Any = interaction.client
    config = getattr(bot, "config", None)
    if config is None:
        return False
    return interaction.user.id in config.bot.admin_ids


MAX_EMBED_TEXT_LENGTH = 5200
# Discord 单条消息内全部 Embed 的合计文本上限。
MAX_MESSAGE_EMBED_TEXT_LENGTH = 6000
MAX_EMBEDS_PER_MESSAGE = 10


def _embed_text_length(embed: discord.Embed) -> int:
    total = len(embed.title or "") + len(embed.description or "")
    if embed.footer and embed.footer.text:
        total += len(embed.footer.text)
    if embed.author and embed.author.name:
        total += len(embed.author.name)
    for field in embed.fields:
        total += len(field.name or "") + len(field.value or "")
    return total


def group_embeds_by_message(
    embeds: list[discord.Embed],
) -> list[list[discord.Embed]]:
    """按单条消息的 Embed 数量与合计文本容量分组。"""

    groups: list[list[discord.Embed]] = []
    current: list[discord.Embed] = []
    current_length = 0
    for embed in embeds:
        length = _embed_text_length(embed)
        if current and (
            len(current) >= MAX_EMBEDS_PER_MESSAGE
            or current_length + length > MAX_MESSAGE_EMBED_TEXT_LENGTH
        ):
            groups.append(current)
            current = []
            current_length = 0
        current.append(embed)
        current_length += length
    if current:
        groups.append(current)
    return groups


async def send_query_embeds(
    interaction: Any,
    embeds: list[discord.Embed],
) -> None:
    """分段发送查询结果；每一段都显式保持私密。"""

    for group in group_embeds_by_message(embeds):
        await interaction.followup.send(embeds=group, ephemeral=True)


async def _safe_followup(
    interaction: Any, *, event: str, **kwargs: Any
) -> None:
    """业务完成后发送结果；失败只记录，不重复执行已提交的操作。"""

    try:
        await interaction.followup.send(**kwargs)
    except Exception as exc:
        log.warning(
            "Lottery 指令最终响应失败 event=%s type=%s",
            event,
            type(exc).__name__,
            extra={
                "event": "lottery_interaction_response_failed",
                "stage": event,
                "exception_type": type(exc).__name__,
            },
        )


def _build_query_base_embed(
    service: LotteryService,
    query: Any,
    requester_id: int,
    is_admin: bool,
) -> discord.Embed:
    event: LotteryEvent = query.event
    embed = discord.Embed(
        title=f"抽奖查询 - {event.title or '抽奖活动'}",
        color=discord.Color.blue(),
    )
    embed.add_field(name="抽奖ID", value=str(event.lottery_id), inline=True)
    embed.add_field(name="生命周期", value=event.lifecycle.value, inline=True)
    embed.add_field(name="开奖结果", value=event.draw_outcome.value, inline=True)
    embed.add_field(
        name="交付状态", value=event.delivery_status.value, inline=True
    )
    embed.add_field(name="参与人数", value=str(query.entry_count), inline=True)
    embed.add_field(name="有效人数", value=str(query.eligible_count), inline=True)
    embed.add_field(
        name="开奖时间", value=_format_time(event.draw_time), inline=False
    )
    embed.add_field(
        name="随机模式",
        value=event.actual_random_mode or event.random_mode.value,
        inline=True,
    )
    embed.add_field(
        name="交付计数",
        value=(
            f"成功 {query.counts.sent} / 失败 {query.counts.failed} / "
            f"未知 {query.counts.unknown} / 进行中 {query.counts.active}"
        ),
        inline=False,
    )
    if event.error_code or event.error_stage:
        embed.add_field(
            name="错误信息",
            value=(
                f"code={event.error_code or '-'} "
                f"stage={event.error_stage or '-'} "
                f"retry={event.retry_count}"
            ),
            inline=False,
        )
    visible = service.visible_winners(query, requester_id, is_admin)
    if not visible and event.draw_outcome is DrawOutcome.NO_ELIGIBLE_ENTRIES:
        embed.add_field(
            name="中奖结果", value="没有符合条件的参与者。", inline=False
        )
    if query.history:
        lines = [
            f"{item.event_type}: {item.previous_state or '-'} -> "
            f"{item.current_state or '-'}"
            for item in query.history[:5]
        ]
        embed.add_field(name="最近状态历史", value="\n".join(lines), inline=False)
    return embed


def build_query_embeds(
    service: LotteryService,
    query: Any,
    requester_id: int,
    is_admin: bool,
) -> list[discord.Embed]:
    """按 Discord Embed 实际容量分片展示全部可见中奖结果。"""

    event: LotteryEvent = query.event
    title = event.title or "抽奖活动"
    embeds = [
        _build_query_base_embed(service, query, requester_id, is_admin)
    ]
    visible = service.visible_winners(query, requester_id, is_admin)
    if not visible:
        return embeds
    lines = [
        f"<@{winner.user_id}> -> {winner.prize_text}" for winner in visible
    ]
    chunks = split_lines(lines, 1000)
    current = embeds[0]
    current_length = _embed_text_length(current)
    for index, chunk in enumerate(chunks, start=1):
        name = (
            "中奖结果"
            if len(chunks) == 1
            else f"中奖结果 ({index}/{len(chunks)})"
        )
        if current_length + len(name) + len(chunk) > MAX_EMBED_TEXT_LENGTH:
            current = discord.Embed(
                title=f"抽奖查询 - {title} (续 {len(embeds) + 1})",
                color=discord.Color.blue(),
            )
            embeds.append(current)
            current_length = len(current.title or "")
        current.add_field(name=name, value=chunk, inline=False)
        current_length += len(name) + len(chunk)
    return embeds



@lottery_group.command(name="创建", description="创建一个抽奖活动")
@app_commands.describe(
    title="抽奖标题(可选)",
    participation_mode="参与方式: open/quiz",
    required_roles="允许参与的身份组ID(逗号分隔，可选)",
    min_join_days="加入服务器至少多少天",
    winners_count="中奖人数",
    allow_repeat="是否允许重复中奖",
    draw_after_minutes="多少分钟后开奖(3~10080)",
    draw_at="固定时间点开奖，格式 MM-DD-HH:MM",
    prize_hosting_enabled="是否启用奖品托管",
    random_mode="随机模式: true/pseudo",
)
async def create_lottery(
    interaction: discord.Interaction,
    title: Optional[str] = None,
    participation_mode: str = "open",
    required_roles: Optional[str] = None,
    prize_hosting_enabled: bool = False,
    min_join_days: int = 0,
    winners_count: int = 1,
    allow_repeat: bool = False,
    draw_after_minutes: Optional[int] = None,
    draw_at: Optional[str] = None,
    random_mode: str = "true",
) -> None:
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None or interaction.channel_id is None:
        await interaction.followup.send(
            "❌ 抽奖只能在服务器频道创建。", ephemeral=True
        )
        return
    try:
        service = get_service(interaction.client)
        role_ids = parse_role_ids(
            required_roles, get_config().lottery.default_role_id
        )
        draw_type, draw_time, draw_duration_minutes = parse_draw_time(
            draw_after_minutes, draw_at
        )
        mode = (
            ParticipationMode.QUIZ
            if participation_mode.lower() == "quiz"
            else ParticipationMode.OPEN
        )
        mode_value = (
            RandomMode.TRUE if random_mode.lower() == "true" else RandomMode.PSEUDO
        )
        event = await service.create_preview(
            lottery_id=interaction.id,
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            creator_id=interaction.user.id,
            title=title,
            participation_mode=mode,
            required_role_ids=role_ids,
            min_join_days=min_join_days,
            winners_count=winners_count,
            allow_repeat=allow_repeat,
            random_mode=mode_value,
            prize_hosting_enabled=prize_hosting_enabled,
            draw_type=draw_type,
            draw_time=draw_time,
            draw_duration_minutes=draw_duration_minutes,
        )
    except LotteryConfigError as exc:
        await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        return
    except Exception:
        log.exception(
            "创建抽奖失败",
            extra={"event": "lottery_create_failed"},
        )
        await interaction.followup.send("❌ 创建抽奖失败，请稍后再试。", ephemeral=True)
        return
    embed = build_preview_embed(event, interaction.user.id)
    await _safe_followup(
        interaction,
        event="lottery_create_done",
        embed=embed,
        view=LotteryPreviewView(event.lottery_id),
        ephemeral=True,
    )


@lottery_group.command(name="开始", description="发布抽奖参与入口")
@app_commands.describe(lottery_id="抽奖ID(创建时的交互ID)")
async def publish_lottery(
    interaction: discord.Interaction, lottery_id: str
) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        lottery_id_int = int(lottery_id)
    except ValueError:
        await interaction.followup.send("❌ 抽奖ID无效。", ephemeral=True)
        return
    try:
        service = get_service(interaction.client)
        bot: Any = interaction.client

        async def sender(event: LotteryEvent, draw_time: datetime.datetime) -> int:
            channel = bot.get_channel(event.channel_id)
            if channel is None:
                channel = await bot.fetch_channel(event.channel_id)
            message = await channel.send(
                embed=build_entry_embed(event, draw_time),
                view=build_entry_view(event),
            )
            return int(message.id)

        result = await service.publish(
            lottery_id_int, interaction.user.id, sender
        )
    except LotteryConfigError as exc:
        await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        return
    except Exception:
        log.exception(
            "发布抽奖失败 lottery=%s",
            lottery_id_int,
            extra={"event": "lottery_publish_failed"},
        )
        await interaction.followup.send("❌ 发布失败，请稍后再试。", ephemeral=True)
        return
    suffix = (
        "（已新增一个参与入口，原配置与开奖时间不变）" if result.duplicate else ""
    )
    await _safe_followup(
        interaction,
        event="lottery_publish_done",
        content=(
            f"✅ 已发布抽奖参与入口。当前开奖时间："
            f"{_format_time(result.draw_time)} {suffix}"
        ),
        ephemeral=True,
    )


@lottery_group.command(name="管理", description="查看并管理当前抽奖预览")
async def manage_lottery(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        service = get_service(interaction.client)
        preview = await service.get_preview_for_creator(interaction.user.id)
        if not preview:
            await interaction.followup.send(
                "⚠️ 你当前没有在配置中的抽奖。", ephemeral=True
            )
            return
        event = await service.get_event(int(preview["lottery_id"]))
    except LotteryConfigError as exc:
        await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        return
    except Exception:
        log.exception(
            "读取抽奖预览失败",
            extra={"event": "lottery_manage_failed"},
        )
        await interaction.followup.send("❌ 读取失败，请稍后再试。", ephemeral=True)
        return
    await interaction.followup.send(
        embed=build_preview_embed(event, interaction.user.id),
        view=LotteryPreviewView(event.lottery_id),
        ephemeral=True,
    )


@lottery_group.command(name="查询", description="查询指定抽奖的详细状态")
@app_commands.describe(lottery_id="抽奖ID")
async def query_lottery(
    interaction: discord.Interaction, lottery_id: str
) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        lottery_id_int = int(lottery_id)
    except ValueError:
        await interaction.followup.send("❌ 抽奖ID无效。", ephemeral=True)
        return
    try:
        service = get_service(interaction.client)
        is_admin = _is_admin(interaction)
        checker = build_channel_access_checker(interaction)
        query = await service.query(
            lottery_id_int,
            interaction.user.id,
            is_admin,
            guild_id=interaction.guild_id,
            can_access_channel=checker,
        )
    except LotteryConfigError as exc:
        await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        return
    except Exception:
        log.exception(
            "查询抽奖失败 lottery=%s",
            lottery_id_int,
            extra={"event": "lottery_query_failed"},
        )
        await interaction.followup.send("❌ 查询失败，请稍后再试。", ephemeral=True)
        return
    embeds = build_query_embeds(
        service, query, interaction.user.id, is_admin
    )
    await send_query_embeds(interaction, embeds)


@lottery_group.command(name="列表", description="分页查看抽奖列表")
@app_commands.describe(status="状态筛选", page="页码，从 1 开始")
@app_commands.choices(status=STATUS_CHOICES)
async def list_lottery(
    interaction: discord.Interaction,
    status: str = "all",
    page: int = 1,
) -> None:
    await interaction.response.defer(ephemeral=True)
    page = max(1, page)
    limit = 10
    offset = (page - 1) * limit
    if status == "all":
        statuses = list(LotteryLifecycle)
    else:
        try:
            statuses = [LotteryLifecycle(status)]
        except ValueError:
            await interaction.followup.send("❌ 状态筛选无效。", ephemeral=True)
            return
    try:
        service = get_service(interaction.client)
        events = await service.list_lotteries(
            statuses,
            interaction.user.id,
            _is_admin(interaction),
            guild_id=interaction.guild_id,
            limit=limit,
            offset=offset,
            can_access_channel=build_channel_access_checker(interaction),
        )
    except Exception:
        log.exception(
            "查询抽奖列表失败",
            extra={"event": "lottery_list_failed"},
        )
        await interaction.followup.send("❌ 查询失败，请稍后再试。", ephemeral=True)
        return
    if not events:
        await interaction.followup.send("⚠️ 没有匹配的抽奖。", ephemeral=True)
        return
    lines = [
        f"`{event.lottery_id}` | {event.title or '抽奖活动'} | "
        f"{event.lifecycle.value} | {_format_time(event.draw_time)} | "
        f"<@{event.creator_id}>"
        for event in events
    ]
    embed = discord.Embed(title="抽奖列表", description="\n".join(lines))
    embed.set_footer(text=f"第 {page} 页 | 每页 {limit} 条")
    await interaction.followup.send(embed=embed, ephemeral=True)



RECOVERY_CHOICES = [
    app_commands.Choice(name="预览", value=LotteryLifecycle.PREVIEW.value),
    app_commands.Choice(name="开奖", value=LotteryLifecycle.DRAWING.value),
]


@lottery_group.command(name="恢复", description="管理员恢复 ERROR 状态的抽奖")
@app_commands.describe(
    lottery_id="抽奖ID",
    target="恢复到预览或开奖阶段",
    confirmed="确认已完成外部核实（发布结果不确定时必须勾选）",
)
@app_commands.choices(target=RECOVERY_CHOICES)
async def recover_lottery(
    interaction: discord.Interaction,
    lottery_id: str,
    target: str = LotteryLifecycle.PREVIEW.value,
    confirmed: bool = False,
) -> None:
    await interaction.response.defer(ephemeral=True)
    if not _is_admin(interaction):
        await interaction.followup.send("❌ 只有管理员可以恢复异常抽奖。", ephemeral=True)
        return
    try:
        lottery_id_int = int(lottery_id)
    except ValueError:
        await interaction.followup.send("❌ 抽奖ID无效。", ephemeral=True)
        return
    try:
        stage = LotteryLifecycle(target)
    except ValueError:
        await interaction.followup.send("❌ 恢复阶段无效。", ephemeral=True)
        return
    try:
        service = get_service(interaction.client)
        recovered = await service.recover_error(
            lottery_id_int,
            stage,
            interaction.user.id,
            confirmed=confirmed,
        )
    except LotteryConfigError as exc:
        await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        return
    except Exception:
        log.exception(
            "恢复异常抽奖失败 lottery=%s",
            lottery_id_int,
            extra={"event": "lottery_recovery_failed"},
        )
        await interaction.followup.send("❌ 恢复失败，请稍后再试。", ephemeral=True)
        return
    await _safe_followup(
        interaction,
        event="lottery_recover_done",
        content=f"✅ 抽奖 {lottery_id_int} 已恢复到 {recovered.value} 阶段。",
        ephemeral=True,
    )

