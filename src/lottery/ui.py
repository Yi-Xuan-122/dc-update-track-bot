"""Lottery Discord 组件。

顶层参与与预览按钮使用 DynamicItem，把 lottery_id 编码进 custom_id，
进程重启后仍可响应旧消息；模态与临时选择器只在当前交互内有效。
"""

from __future__ import annotations

import datetime
import logging
import re
from collections import Counter
from typing import Any, Sequence

import discord
from discord import ui

from src.lottery.models import (
    DrawTimeType,
    LotteryConfig,
    LotteryConfigError,
    LotteryEvent,
    LotteryLifecycle,
    ParticipationMode,
    RandomMode,
    format_lottery_draw_time,
    parse_draw_time,
    parse_role_ids,
    validate_lottery_config,
)
from src.lottery.service import (
    QUIZ_OPTION_MAX_LENGTH,
    QUIZ_QUESTION_MAX_LENGTH,
    LotteryService,
    shuffle_options,
)

log = logging.getLogger(__name__)

PRIZE_HOSTING_DISCLAIMER = (
    "若您的奖品为：steam兑换码、discord nitro链接等等性质的奖品，因为抽奖流程原因，"
    "将会被存储在该bot的数据库中，在发放时将自动私聊中奖者奖品内容。"
    "开发者承诺：不以任何形式干涉数据库中的奖品内容，仅提供托管服务，"
    "有任何奖品上的问题，请询问抽奖发起者。"
    "有关bot如何使用，请看:"
    "https://discord.com/channels/1134557553011998840/1441705166708412578/"
    "1441705166708412578"
)


def get_service(bot: Any) -> LotteryService:
    service = getattr(bot, "lottery_service", None)
    if not isinstance(service, LotteryService):
        raise LotteryConfigError("抽奖服务尚未就绪。")
    return service


def _log_response_failure(event: str, exc: BaseException) -> None:
    log.warning(
        "Lottery 交互最终响应失败 event=%s type=%s",
        event,
        type(exc).__name__,
        extra={
            "event": "lottery_interaction_response_failed",
            "stage": event,
            "exception_type": type(exc).__name__,
        },
    )


async def _safe_edit_original(
    interaction: discord.Interaction, *, event: str, **kwargs: Any
) -> None:
    """业务已经结束后更新原响应；失败只记录，不回滚业务。"""

    try:
        await interaction.edit_original_response(**kwargs)
    except Exception as exc:
        _log_response_failure(event, exc)


async def _safe_followup(
    interaction: discord.Interaction, *, event: str, **kwargs: Any
) -> None:
    """业务已经结束后发送后续消息；失败只记录，不回滚业务。"""

    try:
        await interaction.followup.send(**kwargs)
    except Exception as exc:
        _log_response_failure(event, exc)


def build_prize_hosting_text(prize_hosting_enabled: bool, creator_id: int) -> str:
    if prize_hosting_enabled:
        return "已启用。开奖时将自动私聊中奖者奖品内容。"
    return f"未启用。开奖私聊将自动拼接：兑奖请私聊发起者：<@{creator_id}>"


def append_prize_hosting_fields(
    embed: discord.Embed, prize_hosting_enabled: bool, creator_id: int
) -> discord.Embed:
    embed.add_field(
        name="奖品托管",
        value=build_prize_hosting_text(prize_hosting_enabled, creator_id),
        inline=False,
    )
    embed.add_field(name="免责声明", value=PRIZE_HOSTING_DISCLAIMER, inline=False)
    return embed


def build_role_text(required_role_ids: Sequence[int]) -> str:
    if not required_role_ids:
        return "无"
    return " ".join(f"<@&{role_id}>" for role_id in required_role_ids)


def build_join_requirement_text(min_join_days: int) -> str:
    if min_join_days <= 0:
        return "无"
    return f"加入服务器满 {min_join_days} 天"


def build_draw_time_input_default(event: LotteryEvent) -> str:
    if event.draw_type is DrawTimeType.DURATION:
        if event.draw_duration_minutes is not None:
            return str(event.draw_duration_minutes)
    return event.draw_time_utc8.strftime("%m-%d-%H:%M")


def build_preview_embed(
    event: LotteryEvent, creator_id: int
) -> discord.Embed:
    embed = discord.Embed(
        title=event.title or "抽奖预览",
        description=(
            "抽奖预览有效期至 "
            f"{event.preview_expires_utc8.strftime('%Y-%m-%d %H:%M UTC+8')}，"
            "请确认配置。"
        ),
        color=discord.Color.blue(),
    )
    embed.add_field(
        name="参与方式", value=event.participation_mode.value, inline=True
    )
    embed.add_field(
        name="加入门槛",
        value=build_join_requirement_text(event.min_join_days),
        inline=True,
    )
    embed.add_field(
        name="身份组限制",
        value=build_role_text(event.required_role_ids),
        inline=False,
    )
    embed.add_field(
        name="随机模式",
        value="真随机" if event.random_mode is RandomMode.TRUE else "伪随机",
        inline=True,
    )
    embed.add_field(name="抽奖ID", value=str(event.lottery_id), inline=False)
    embed.add_field(name="中奖人数", value=str(event.winners_count), inline=True)
    embed.add_field(
        name="重复中奖", value="允许" if event.allow_repeat else "不允许", inline=True
    )
    if event.draw_type is DrawTimeType.DURATION:
        draw_time_text = (
            f"以第一次执行 /lottery 开始 的时间为准，"
            f"{event.draw_duration_minutes} 分钟后开奖"
        )
    else:
        draw_time_text = format_lottery_draw_time(event.draw_time)
    embed.add_field(name="开奖时间", value=draw_time_text, inline=False)
    append_prize_hosting_fields(
        embed, event.prize_hosting_enabled, creator_id
    )
    payload = event.question_payload or {}
    if event.participation_mode is ParticipationMode.QUIZ:
        embed.add_field(
            name="答题门槛", value=str(payload.get("question", "")), inline=False
        )
        answer_text = str(payload.get("answer", ""))
        if answer_text:
            embed.add_field(name="正确答案", value=answer_text, inline=False)
    return embed


def build_entry_embed(
    event: LotteryEvent, draw_time: datetime.datetime | None = None
) -> discord.Embed:
    embed = discord.Embed(
        title=event.title or "抽奖活动",
        description="点击参与按钮参与抽奖。",
        color=discord.Color.green(),
    )
    embed.add_field(
        name="开奖时间",
        value=format_lottery_draw_time(draw_time or event.draw_time),
        inline=False,
    )
    embed.add_field(
        name="加入门槛",
        value=build_join_requirement_text(event.min_join_days),
        inline=True,
    )
    embed.add_field(
        name="身份组限制",
        value=build_role_text(event.required_role_ids),
        inline=False,
    )
    embed.add_field(name="中奖人数", value=str(event.winners_count), inline=True)
    embed.add_field(
        name="重复中奖", value="允许" if event.allow_repeat else "不允许", inline=True
    )
    payload = event.question_payload or {}
    if event.participation_mode is ParticipationMode.QUIZ:
        embed.add_field(
            name="答题门槛", value=str(payload.get("question", "")), inline=False
        )
    return embed


def build_entry_view(event: LotteryEvent) -> ui.View:
    view = ui.View(timeout=None)
    view.add_item(LotteryJoinButton(event.lottery_id))
    return view


async def resolve_interaction_member(
    interaction: discord.Interaction,
) -> discord.Member | None:
    if isinstance(interaction.user, discord.Member):
        return interaction.user
    guild = interaction.guild
    if not guild:
        return None
    member = guild.get_member(interaction.user.id)
    if member:
        return member
    try:
        return await guild.fetch_member(interaction.user.id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


class LotteryJoinButton(
    ui.DynamicItem[ui.Button], template=r"lottery:join:(?P<lottery_id>\d+)"
):
    def __init__(self, lottery_id: int) -> None:
        super().__init__(
            ui.Button(
                label="参与抽奖",
                style=discord.ButtonStyle.success,
                custom_id=f"lottery:join:{lottery_id}",
            )
        )
        self.lottery_id = lottery_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Button,
        match: re.Match[str],
        /,
    ) -> LotteryJoinButton:
        del interaction, item
        return cls(int(match["lottery_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            service = get_service(interaction.client)
            event = await service.get_event(self.lottery_id)
            if not interaction.channel_id:
                raise LotteryConfigError("无法确认参与频道。")
            if event.participation_mode is ParticipationMode.QUIZ:
                payload = event.question_payload or {}
                question = payload.get("question")
                options = payload.get("options")
                if not isinstance(question, str) or not isinstance(options, list):
                    raise LotteryConfigError("题目配置缺失，请联系抽奖发起者。")
                if len(question) > QUIZ_QUESTION_MAX_LENGTH:
                    raise LotteryConfigError("题目内容超出显示限制，请联系抽奖发起者。")
                view = QuizAnswerView(
                    self.lottery_id, question, [str(item) for item in options]
                )
                await _safe_followup(
                    interaction,
                    event="lottery_quiz_prompt",
                    content=question,
                    view=view,
                    ephemeral=True,
                )
                return
            result = await service.enter(
                self.lottery_id,
                interaction.user.id,
                guild=interaction.guild,
                member=await resolve_interaction_member(interaction),
                channel_id=interaction.channel_id,
            )
        except LotteryConfigError as exc:
            await _safe_followup(
                interaction,
                event="lottery_join_rejected",
                content=f"❌ {exc}",
                ephemeral=True,
            )
            return
        except Exception:
            log.exception(
                "处理抽奖参与按钮失败 lottery=%s",
                self.lottery_id,
                extra={"event": "lottery_join_failed"},
            )
            await _safe_followup(
                interaction,
                event="lottery_join_failed",
                content="❌ 参与失败，请稍后再试。",
                ephemeral=True,
            )
            return
        # 参与结果已经提交，后续响应失败不得改写业务事实。
        await _safe_followup(
            interaction,
            event="lottery_join_done",
            content=result.message,
            ephemeral=True,
        )


def preview_button_spec(action: str) -> tuple[str, discord.ButtonStyle]:
    mapping = {
        "manage_prizes": ("管理奖品", discord.ButtonStyle.primary),
        "activate": ("启动抽奖", discord.ButtonStyle.success),
        "edit": ("修改配置", discord.ButtonStyle.secondary),
        "cancel": ("关闭抽奖", discord.ButtonStyle.danger),
    }
    return mapping[action]


class LotteryPreviewButton(
    ui.DynamicItem[ui.Button],
    template=(
        r"lottery:preview:(?P<action>manage_prizes|activate|edit|cancel)"
        r":(?P<lottery_id>\d+)"
    ),
):
    def __init__(self, action: str, lottery_id: int) -> None:
        label, style = preview_button_spec(action)
        super().__init__(
            ui.Button(
                label=label,
                style=style,
                custom_id=f"lottery:preview:{action}:{lottery_id}",
            )
        )
        self.action = action
        self.lottery_id = lottery_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Button,
        match: re.Match[str],
        /,
    ) -> LotteryPreviewButton:
        del interaction, item
        return cls(str(match["action"]), int(match["lottery_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.action == "edit":
            # 读取配置后才能打开 Modal；先 defer，再用一个只负责打开
            # Modal 的后续按钮完成交互，避免 Modal 之前发生数据库等待。
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await self._handle_edit(interaction)
            except LotteryConfigError as exc:
                await _safe_edit_original(
                    interaction,
                    event="lottery_edit_action_rejected",
                    content=f"❌ {exc}",
                )
            except Exception:
                log.exception(
                    "处理抽奖预览按钮失败 action=%s",
                    self.action,
                    extra={"event": "lottery_preview_action_failed"},
                )
                await _safe_edit_original(
                    interaction,
                    event="lottery_edit_action_failed",
                    content="❌ 操作失败，请稍后再试。",
                )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if self.action == "manage_prizes":
                await self._handle_manage_prizes(interaction)
            elif self.action == "activate":
                await self._handle_activate(interaction)
            elif self.action == "cancel":
                await self._handle_cancel(interaction)
        except LotteryConfigError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        except Exception:
            log.exception(
                "处理抽奖预览按钮失败 action=%s",
                self.action,
                extra={"event": "lottery_preview_action_failed"},
            )
            await interaction.followup.send("❌ 操作失败，请稍后再试。", ephemeral=True)

    async def _handle_manage_prizes(self, interaction: discord.Interaction) -> None:
        service = get_service(interaction.client)
        event = await service.get_event(self.lottery_id)
        if event.creator_id != interaction.user.id:
            raise LotteryConfigError("只有创建者可以管理奖品。")
        prizes = await service.repository.list_prizes(self.lottery_id)
        embed = build_prize_manage_embed(
            prizes, event.prize_hosting_enabled, event.creator_id
        )
        await interaction.followup.send(
            embed=embed, view=PrizeManageView(self.lottery_id), ephemeral=True
        )

    async def _handle_activate(self, interaction: discord.Interaction) -> None:
        service = get_service(interaction.client)
        event = await service.get_event(self.lottery_id)
        if event.creator_id != interaction.user.id:
            raise LotteryConfigError("只有创建者可以启动抽奖。")
        if event.lifecycle is not LotteryLifecycle.PREVIEW:
            raise LotteryConfigError("当前抽奖无法启动。")
        prizes = await service.repository.list_prizes(self.lottery_id)
        if not prizes:
            raise LotteryConfigError("请先添加至少一个奖品。")
        if len(prizes) < event.winners_count:
            raise LotteryConfigError("奖品数量必须大于或等于中奖人数。")
        if event.draw_type is DrawTimeType.DURATION:
            notice = (
                "相对开奖时长将以第一次执行 /lottery 开始 "
                f"lottery_id:{self.lottery_id} 的时间为准。"
            )
        else:
            notice = (
                f"请在 {format_lottery_draw_time(event.draw_time)} 前执行 "
                f"/lottery 开始 lottery_id:{self.lottery_id}。"
            )
        await interaction.followup.send(
            "✅ 配置检查通过。请执行 "
            f"/lottery 开始 lottery_id:{self.lottery_id} 发布抽奖参与入口。{notice}",
            ephemeral=True,
        )

    async def _handle_edit(self, interaction: discord.Interaction) -> None:
        service = get_service(interaction.client)
        event = await service.get_event(self.lottery_id)
        if event.creator_id != interaction.user.id:
            raise LotteryConfigError("只有创建者可以修改。")
        if event.lifecycle is not LotteryLifecycle.PREVIEW:
            raise LotteryConfigError("只有预览状态可修改。")
        await _safe_edit_original(
            interaction,
            event="lottery_edit_open",
            content="请点击下方按钮打开修改窗口。",
            view=LotteryEditOpenView(event),
        )

    async def _handle_cancel(self, interaction: discord.Interaction) -> None:
        service = get_service(interaction.client)
        await service.cancel_preview(self.lottery_id, interaction.user.id)
        await _safe_followup(
            interaction,
            event="lottery_cancel_done",
            content="✅ 抽奖已关闭。",
            ephemeral=True,
        )


class LotteryPreviewView(ui.View):
    def __init__(self, lottery_id: int) -> None:
        super().__init__(timeout=3600)
        for action in ("manage_prizes", "activate", "edit", "cancel"):
            self.add_item(LotteryPreviewButton(action, lottery_id))



def build_prize_summary(prizes: Sequence[Any]) -> str:
    if not prizes:
        return "(暂无奖品)"
    counter = Counter(str(prize.prize_text) for prize in prizes)
    lines = [
        f"{name} : {count}份"
        for name, count in sorted(counter.items(), key=lambda item: item[0])
    ]
    return "\n".join(lines)


def build_prize_manage_embed(
    prizes: Sequence[Any], prize_hosting_enabled: bool, creator_id: int
) -> discord.Embed:
    embed = discord.Embed(title="奖品管理", color=discord.Color.blue())
    embed.add_field(name="总数", value=str(len(prizes)), inline=False)
    embed.add_field(name="明细", value=build_prize_summary(prizes), inline=False)
    append_prize_hosting_fields(embed, prize_hosting_enabled, creator_id)
    return embed


class PrizeModal(ui.Modal):
    def __init__(self, lottery_id: int, title: str = "新增奖品") -> None:
        super().__init__(title=title, timeout=300)
        self.lottery_id = lottery_id
        self.prize_input = ui.TextInput(
            label="奖品内容（<=200字符）",
            style=discord.TextStyle.paragraph,
            max_length=2000,
            required=True,
        )
        self.add_item(self.prize_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # Modal 提交同样受 3 秒首次响应约束，先 defer 再执行数据库写入。
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            service = get_service(interaction.client)
            count = await service.add_prizes(
                self.lottery_id, interaction.user.id, self.prize_input.value
            )
        except LotteryConfigError as exc:
            await _safe_edit_original(
                interaction, event="prize_add_rejected", content=f"❌ {exc}"
            )
            return
        except Exception:
            log.exception(
                "添加奖品失败 lottery=%s",
                self.lottery_id,
                extra={"event": "lottery_prize_add_failed"},
            )
            await _safe_edit_original(
                interaction,
                event="prize_add_failed",
                content="❌ 添加失败，请稍后再试。",
            )
            return
        await _safe_edit_original(
            interaction,
            event="prize_add_done",
            content=f"✅ 已添加 {count} 个奖品。",
        )


class PrizeBulkDeleteModal(ui.Modal):
    def __init__(self, lottery_id: int) -> None:
        super().__init__(title="批量删除奖品", timeout=300)
        self.lottery_id = lottery_id
        self.prize_input = ui.TextInput(
            label="奖品名(可用 :::数量)，每行一个",
            style=discord.TextStyle.paragraph,
            required=True,
        )
        self.add_item(self.prize_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            service = get_service(interaction.client)
            count = await service.delete_prizes(
                self.lottery_id, interaction.user.id, self.prize_input.value
            )
        except LotteryConfigError as exc:
            await _safe_edit_original(
                interaction, event="prize_bulk_delete_rejected", content=f"❌ {exc}"
            )
            return
        except Exception:
            log.exception(
                "批量删除奖品失败 lottery=%s",
                self.lottery_id,
                extra={"event": "lottery_prize_delete_failed"},
            )
            await _safe_edit_original(
                interaction,
                event="prize_bulk_delete_failed",
                content="❌ 删除失败，请稍后再试。",
            )
            return
        await _safe_edit_original(
            interaction,
            event="prize_bulk_delete_done",
            content=f"✅ 已删除 {count} 个奖品。",
        )


class PrizeDeleteSelect(ui.Select):
    def __init__(
        self, lottery_id: int, prizes: Sequence[Any], page: int, per_page: int
    ) -> None:
        start = page * per_page
        end = start + per_page
        options = [
            discord.SelectOption(label=str(prize.prize_text)[:100], value=str(prize.prize_id))
            for prize in prizes[start:end]
        ]
        super().__init__(
            placeholder="选择要删除的奖品",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.lottery_id = lottery_id

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            prize_id = int(self.values[0])
            service = get_service(interaction.client)
            await service.delete_prize(
                self.lottery_id, interaction.user.id, prize_id
            )
        except Exception:
            log.exception(
                "删除单个奖品失败 lottery=%s",
                self.lottery_id,
                extra={"event": "lottery_prize_delete_one_failed"},
            )
            await _safe_followup(
                interaction,
                event="prize_delete_one_failed",
                content="❌ 删除失败，请稍后再试。",
                ephemeral=True,
            )
            return
        await _safe_followup(
            interaction,
            event="prize_delete_one_done",
            content="✅ 奖品已删除。",
            ephemeral=True,
        )


class PrizePageButton(ui.Button):
    def __init__(self, label: str, direction: int, disabled: bool) -> None:
        super().__init__(
            label=label,
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
        )
        self.direction = direction

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, PrizeDeleteView):
            await interaction.response.defer()
            return
        new_page = max(0, min(view.max_page, view.page + self.direction))
        if new_page == view.page:
            await interaction.response.defer()
            return
        view.page = new_page
        view._build()
        await interaction.response.edit_message(view=view)


class PrizeDeleteView(ui.View):
    def __init__(
        self, lottery_id: int, prizes: Sequence[Any], page: int = 0
    ) -> None:
        super().__init__(timeout=120)
        self.lottery_id = lottery_id
        self.prizes = list(prizes)
        self.page = page
        self.per_page = 25
        self.max_page = max(0, (len(self.prizes) - 1) // self.per_page)
        self._build()

    def _build(self) -> None:
        self.clear_items()
        self.add_item(
            PrizeDeleteSelect(self.lottery_id, self.prizes, self.page, self.per_page)
        )
        self.add_item(PrizePageButton("上一页", -1, self.page <= 0))
        self.add_item(PrizePageButton("下一页", 1, self.page >= self.max_page))


class PrizeManageView(ui.View):
    def __init__(self, lottery_id: int) -> None:
        super().__init__(timeout=300)
        self.lottery_id = lottery_id

    @ui.button(label="新增奖品", style=discord.ButtonStyle.success)
    async def add_prize(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        del button
        await interaction.response.send_modal(PrizeModal(self.lottery_id))

    @ui.button(label="批量删除", style=discord.ButtonStyle.secondary)
    async def bulk_delete_prize(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        del button
        # Modal 必须是首次响应；奖品存在性由提交阶段的服务校验。
        await interaction.response.send_modal(
            PrizeBulkDeleteModal(self.lottery_id)
        )

    @ui.button(label="删除奖品", style=discord.ButtonStyle.danger)
    async def delete_prize(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        del button
        # 列表查询可能触发数据库等待，先 defer 为私有响应。
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            service = get_service(interaction.client)
            prizes = await service.repository.list_prizes(self.lottery_id)
        except Exception:
            log.exception(
                "读取奖品列表失败 lottery=%s",
                self.lottery_id,
                extra={"event": "lottery_prize_list_failed"},
            )
            await _safe_edit_original(
                interaction,
                event="prize_delete_list_failed",
                content="❌ 删除失败，请稍后再试。",
            )
            return
        if not prizes:
            await _safe_edit_original(
                interaction,
                event="prize_delete_empty",
                content="⚠️ 当前没有奖品可删除。",
            )
            return
        view = PrizeDeleteView(self.lottery_id, prizes)
        await _safe_edit_original(
            interaction,
            event="prize_delete_select",
            content="选择要删除的奖品：",
            view=view,
        )

    @ui.button(label="刷新", style=discord.ButtonStyle.primary)
    async def refresh_prizes(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        del button
        # 组件先 defer 为原消息更新，再读取最新奖品。
        await interaction.response.defer()
        try:
            service = get_service(interaction.client)
            event = await service.get_event(self.lottery_id)
            prizes = await service.repository.list_prizes(self.lottery_id)
        except Exception:
            log.exception(
                "刷新奖品列表失败 lottery=%s",
                self.lottery_id,
                extra={"event": "lottery_prize_refresh_failed"},
            )
            await interaction.followup.send(
                "❌ 刷新失败，请稍后再试。", ephemeral=True
            )
            return
        embed = build_prize_manage_embed(
            prizes, event.prize_hosting_enabled, event.creator_id
        )
        await _safe_edit_original(
            interaction,
            event="prize_refresh_done",
            embed=embed,
            view=self,
        )




class LotteryEditOpenButton(ui.Button):
    """只负责打开修改 Modal 的后续按钮。

    该交互不访问数据库，因此 Modal 始终是它的首次响应；
    权限与生命周期在按钮回调中同步复核，并在 Modal 提交时再次校验。
    """

    def __init__(self, event: LotteryEvent) -> None:
        super().__init__(
            label="打开修改窗口",
            style=discord.ButtonStyle.primary,
        )
        self.event = event

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.event.creator_id:
            await interaction.response.send_message(
                "❌ 只有创建者可以修改。", ephemeral=True
            )
            return
        if self.event.lifecycle is not LotteryLifecycle.PREVIEW:
            await interaction.response.send_message(
                "⚠️ 只有预览状态可修改。", ephemeral=True
            )
            return
        await interaction.response.send_modal(LotteryEditModal(self.event))


class LotteryEditOpenView(ui.View):
    def __init__(self, event: LotteryEvent) -> None:
        super().__init__(timeout=300)
        self.event = event
        self.add_item(LotteryEditOpenButton(event))


class LotteryEditModal(ui.Modal):
    def __init__(self, event: LotteryEvent) -> None:
        super().__init__(title="修改抽奖配置", timeout=300)
        self.event = event
        self.roles_input = ui.TextInput(
            label="身份组ID(逗号分隔)",
            required=False,
            default=",".join(str(role_id) for role_id in event.required_role_ids),
        )
        self.join_days_input = ui.TextInput(
            label="加入服务器至少多少天",
            required=True,
            default=str(event.min_join_days),
        )
        self.winners_input = ui.TextInput(
            label="中奖人数",
            required=True,
            default=str(event.winners_count),
        )
        self.repeat_input = ui.TextInput(
            label="是否允许重复中奖(是/否)",
            required=True,
            default="是" if event.allow_repeat else "否",
        )
        self.draw_time_input = ui.TextInput(
            label="开奖时间(分钟后或MM-DD-HH:MM)",
            required=True,
            default=build_draw_time_input_default(event),
        )
        self.add_item(self.roles_input)
        self.add_item(self.join_days_input)
        self.add_item(self.winners_input)
        self.add_item(self.repeat_input)
        self.add_item(self.draw_time_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # 配置校验与更新都发生在首次响应之后；最终结果写入原响应。
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            service = get_service(interaction.client)
            min_join_days = int(self.join_days_input.value)
            winners_count = int(self.winners_input.value)
            allow_repeat = self.repeat_input.value.strip() in {
                "是",
                "yes",
                "YES",
                "y",
                "Y",
            }
            role_ids = parse_role_ids(self.roles_input.value, None)
            raw_draw_time = self.draw_time_input.value.strip()
            draw_after_minutes = (
                int(raw_draw_time) if raw_draw_time.isdigit() else None
            )
            draw_at = None if draw_after_minutes is not None else raw_draw_time
            draw_type, draw_time, duration = parse_draw_time(
                draw_after_minutes, draw_at
            )
            config_data = LotteryConfig(
                title=self.event.title,
                participation_mode=self.event.participation_mode,
                required_role_ids=role_ids,
                min_join_days=min_join_days,
                winners_count=winners_count,
                allow_repeat=allow_repeat,
                random_mode=self.event.random_mode,
                draw_type=draw_type,
                draw_time=draw_time,
                draw_duration_minutes=duration,
            )
            validate_lottery_config(config_data)
            await service.update_preview(
                self.event.lottery_id,
                interaction.user.id,
                config_data,
                self.event.prize_hosting_enabled,
                expected_config_version=self.event.config_version,
            )
        except LotteryConfigError as exc:
            await _safe_edit_original(
                interaction, event="lottery_edit_rejected", content=f"❌ {exc}"
            )
            return
        except ValueError as exc:
            await _safe_edit_original(
                interaction,
                event="lottery_edit_invalid",
                content=f"❌ 配置格式无效: {exc}",
            )
            return
        except Exception:
            log.exception(
                "修改抽奖配置失败 lottery=%s",
                self.event.lottery_id,
                extra={"event": "lottery_config_update_failed"},
            )
            await _safe_edit_original(
                interaction,
                event="lottery_edit_failed",
                content="❌ 修改失败，请稍后再试。",
            )
            return
        await _safe_edit_original(
            interaction,
            event="lottery_edit_done",
            content="✅ 抽奖配置已更新。",
        )


class QuizAnswerSelect(ui.Select):
    def __init__(self, lottery_id: int, options: Sequence[str]) -> None:
        shuffled = shuffle_options(options)
        if any(len(option) > QUIZ_OPTION_MAX_LENGTH for option in shuffled):
            raise LotteryConfigError("题目选项超出组件限制，请联系抽奖发起者。")
        super().__init__(
            placeholder="选择你的答案",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label=option, value=option)
                for option in shuffled
            ],
        )
        self.lottery_id = lottery_id

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            service = get_service(interaction.client)
            if not interaction.channel_id:
                raise LotteryConfigError("无法确认参与频道。")
            result = await service.enter(
                self.lottery_id,
                interaction.user.id,
                guild=interaction.guild,
                member=await resolve_interaction_member(interaction),
                channel_id=interaction.channel_id,
                answer=self.values[0],
            )
        except LotteryConfigError as exc:
            await _safe_followup(
                interaction,
                event="lottery_quiz_answer_rejected",
                content=f"❌ {exc}",
                ephemeral=True,
            )
            return
        except Exception:
            log.exception(
                "提交抽奖答案失败 lottery=%s",
                self.lottery_id,
                extra={"event": "lottery_quiz_answer_failed"},
            )
            await _safe_followup(
                interaction,
                event="lottery_quiz_answer_failed",
                content="❌ 提交失败，请稍后再试。",
                ephemeral=True,
            )
            return
        await _safe_followup(
            interaction,
            event="lottery_quiz_answer_done",
            content=result.message,
            ephemeral=True,
        )


class QuizAnswerView(ui.View):
    def __init__(
        self, lottery_id: int, question: str, options: Sequence[str]
    ) -> None:
        super().__init__(timeout=300)
        self.question = question
        self.add_item(QuizAnswerSelect(lottery_id, options))
