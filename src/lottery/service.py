"""Lottery 业务服务。

服务组合 Repository 与 Discord 发送边界：事务只发生在 Repository，
随机数请求、私信与频道发送都在事务之外。开奖结果一旦提交，交付失败
不得改变中奖者或重新分配奖品。
"""

from __future__ import annotations

import asyncio
import datetime
import html
import json
import logging
import random
import re
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Sequence

import discord
import httpx

from src.config import UTC_PLUS_8, get_config
from src.llm import LLMRequest, LLMService, Message, Role, TextPart
from src.lottery.models import (
    DeliverySpec,
    DeliveryTaskState,
    DeliveryType,
    DrawOutcome,
    DrawTimeType,
    EntryDecision,
    EntryRecord,
    LotteryConfig,
    LotteryConfigError,
    LotteryEvent,
    LotteryLifecycle,
    ParticipationMode,
    Prize,
    PrizeAssignment,
    RandomMode,
    compute_retry_delay,
    delivery_key,
    format_lottery_draw_time,
    is_entry_open,
    normalize_lottery_time,
    plan_prize_assignments,
    select_winners,
    should_retry,
    split_lines,
    validate_lottery_config,
    validate_prize_text,
    winner_slot_sizes,
)
from src.lottery.repository import (
    DeliveryCounts,
    DeliveryTask,
    HistoryRecord,
    LotteryConflict,
    LotteryNotFound,
    LotteryRepository,
    WinnerRecord,
)

log = logging.getLogger(__name__)

RANDOM_API_URL = (
    "https://www.random.org/integers/"
    "?num=1&min={min}&max={max}&col=1&base=10&format=plain&rnd=new"
)

MAX_PRIZES = 100
DELIVERY_CHUNK_LIMIT = 1800

QUIZ_GENERATION_SYSTEM_PROMPT = (
    "你是一个只输出 JSON 的出题助手。"
    "不要输出解释，不要输出代码块，不要输出额外文字。"
)

QUIZ_GENERATION_USER_PROMPT = """
请生成一道随机方向的中文单选题。

返回格式必须是严格 JSON 对象：
{
  "question": "题目",
  "options": ["选项1", "选项2", "选项3", "选项4"],
  "answer": "正确选项内容"
}

要求：
1. options 必须恰好有 4 个字符串。
2. 4 个选项不能重复。
3. answer 必须与 options 中某一项完全一致。
4. 不要输出 Markdown 代码块。
5. 不要输出 JSON 之外的任何内容。
""".strip()


def parse_random_number_response(response_text: str) -> int:
    decoded = html.unescape(response_text or "").strip()
    for line in decoded.splitlines():
        candidate = line.strip()
        if re.fullmatch(r"-?\d+", candidate):
            return int(candidate)
    text_without_tags = re.sub(r"<[^>]+>", "\n", decoded)
    for line in text_without_tags.splitlines():
        candidate = line.strip()
        if re.fullmatch(r"-?\d+", candidate):
            return int(candidate)
    raise RuntimeError("随机数 API 返回无效内容。")


async def fetch_random_number(min_value: int, max_value: int) -> int:
    url = RANDOM_API_URL.format(min=min_value, max=max_value)
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(url)
    if response.status_code != 200:
        raise RuntimeError(f"随机数 API 请求失败: {response.status_code}")
    value = parse_random_number_response(response.text)
    if value < min_value or value > max_value:
        raise RuntimeError("随机数 API 返回越界值。")
    return value


def fetch_pseudo_random(min_value: int, max_value: int) -> int:
    return random.randint(min_value, max_value)


def shuffle_options(options: Sequence[str]) -> list[str]:
    options_copy = list(options)
    random.shuffle(options_copy)
    return options_copy


def has_sufficient_prize_count(prize_count: int, winners_count: int) -> bool:
    return prize_count >= winners_count


def build_quiz_generation_request() -> LLMRequest:
    return LLMRequest(
        messages=(
            Message(
                role=Role.USER,
                parts=(TextPart(QUIZ_GENERATION_USER_PROMPT),),
            ),
        ),
        system=QUIZ_GENERATION_SYSTEM_PROMPT,
    )


def extract_json_object_text(text: str) -> str | None:
    if not text or not text.strip():
        return None
    cleaned = text.strip()
    fenced_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fenced_match:
        cleaned = fenced_match.group(1).strip()
    if cleaned.startswith("{") and cleaned.endswith("}"):
        return cleaned
    brace_match = re.search(r"\{[\s\S]*\}", cleaned)
    if brace_match:
        return brace_match.group(0).strip()
    return None


def normalize_quiz_payload(data: Mapping[str, Any]) -> dict[str, Any]:
    question = str(data.get("question", "")).strip()
    if not question:
        raise LotteryConfigError("LLM 题目内容为空。")
    options_raw = data.get("options")
    if not isinstance(options_raw, list) or len(options_raw) != 4:
        raise LotteryConfigError("LLM 题目选项无效。")
    options: list[str] = []
    for option in options_raw:
        if not isinstance(option, str):
            raise LotteryConfigError("LLM 题目选项无效。")
        cleaned = option.strip()
        if not cleaned:
            raise LotteryConfigError("LLM 题目选项无效。")
        options.append(cleaned)
    if len(set(options)) != 4:
        raise LotteryConfigError("LLM 题目选项存在重复。")
    answer = data.get("answer")
    if not isinstance(answer, str) or answer.strip() not in options:
        raise LotteryConfigError("LLM 题目答案无效。")
    return {"question": question, "options": options, "answer": answer.strip()}


@dataclass(frozen=True)
class PublishResult:
    event: LotteryEvent
    draw_time: datetime.datetime
    entry_index: int
    duplicate: bool


@dataclass(frozen=True)
class EntryResult:
    decision: EntryDecision
    record: EntryRecord | None
    message: str


@dataclass(frozen=True)
class DrawReport:
    lottery_id: int
    outcome: DrawOutcome
    winners: tuple[int, ...]
    assignments: tuple[PrizeAssignment, ...]
    used_pseudo_fallback: bool
    committed: bool


@dataclass(frozen=True)
class LotteryQuery:
    event: LotteryEvent
    prizes: tuple[Prize, ...]
    winners: tuple[WinnerRecord, ...]
    counts: DeliveryCounts
    history: tuple[HistoryRecord, ...]
    entry_count: int
    eligible_count: int


def parse_prize_input(raw_text: str) -> list[str]:
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        raise LotteryConfigError("奖品内容不能为空。")
    result: list[str] = []
    for line in lines:
        if ":::" in line:
            name_part, count_part = line.split(":::", 1)
            name = validate_prize_text(name_part.strip())
            if not count_part.strip().isdigit():
                raise LotteryConfigError("奖品数量必须是正整数。")
            count = int(count_part.strip())
            if count <= 0:
                raise LotteryConfigError("奖品数量必须大于 0。")
            if count > 100:
                raise LotteryConfigError("单条奖品数量不能超过 100。")
            result.extend([name] * count)
        else:
            result.append(validate_prize_text(line))
    if len(result) > MAX_PRIZES:
        raise LotteryConfigError("单次抽奖奖品总数不能超过 100。")
    return result


def select_prize_ids_by_text(
    prizes: Sequence[Prize], raw_text: str
) -> list[int]:
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        raise LotteryConfigError("请输入要删除的奖品名称。")
    prize_map: dict[str, list[int]] = {}
    for prize in prizes:
        prize_map.setdefault(prize.prize_text, []).append(prize.prize_id)
    delete_ids: list[int] = []
    for line in lines:
        if ":::" in line:
            name_part, count_part = line.split(":::", 1)
            name = validate_prize_text(name_part.strip())
            if not count_part.strip().isdigit():
                raise LotteryConfigError("删除数量必须为正整数。")
            count = int(count_part.strip())
            if count <= 0:
                raise LotteryConfigError("删除数量必须大于 0。")
            delete_ids.extend(prize_map.get(name, [])[:count])
        else:
            name = validate_prize_text(line)
            delete_ids.extend(prize_map.get(name, []))
    unique_ids = list(dict.fromkeys(delete_ids))
    if not unique_ids:
        raise LotteryConfigError("未找到可删除的奖品。")
    return unique_ids


def check_member_eligibility(
    member: discord.Member,
    required_role_ids: Sequence[int],
    min_join_days: int,
    now: datetime.datetime,
) -> str | None:
    if required_role_ids:
        role_ids = {role.id for role in member.roles}
        if not any(role_id in role_ids for role_id in required_role_ids):
            return "没有符合要求的身份组，无法参与抽奖。"
    if min_join_days > 0:
        if not member.joined_at:
            return "无法获取加入时间，无法参与抽奖。"
        join_time = member.joined_at.astimezone(UTC_PLUS_8)
        if (now.astimezone(UTC_PLUS_8) - join_time).days < min_join_days:
            return f"加入服务器时间不足 {min_join_days} 天，无法参与抽奖。"
    return None


def build_winner_lines(
    event: LotteryEvent,
    winners: Sequence[WinnerRecord],
) -> list[str]:
    lines: list[str] = []
    if not winners:
        lines.append("⚠️ 抽奖到期，但没有符合条件的参与者。")
        return lines
    for winner in winners:
        prize_text = (
            "托管奖品（已通过私信发放）"
            if event.prize_hosting_enabled
            else winner.prize_text
        )
        lines.append(f"<@{winner.user_id}> -> {prize_text}")
    return lines


def build_delivery_specs(
    event: LotteryEvent,
    winners: Sequence[WinnerRecord],
    prizes: Sequence[Prize],
) -> list[DeliverySpec]:
    """生成确定性交付计划；不修改中奖者与奖品分配。"""

    specs: list[DeliverySpec] = []
    title = event.title or "抽奖活动"
    winner_lines = build_winner_lines(event, winners)
    announcement_lines = [f"抽奖结果 - {title}"] + winner_lines
    if event.prize_hosting_enabled:
        announcement_lines.append("托管奖品内容不会在频道中公开显示。")
    for part_index, chunk in enumerate(
        split_lines(announcement_lines, DELIVERY_CHUNK_LIMIT)
    ):
        specs.append(
            DeliverySpec(
                dedupe_key=delivery_key(
                    event.lottery_id,
                    DeliveryType.CHANNEL_ANNOUNCEMENT,
                    target_id=event.channel_id,
                    part_index=part_index,
                ),
                delivery_type=DeliveryType.CHANNEL_ANNOUNCEMENT,
                target_id=event.channel_id,
                part_index=part_index,
                content=chunk,
            )
        )
    creator_mention = f"<@{event.creator_id}>"
    for winner in winners:
        if event.prize_hosting_enabled:
            content = (
                f"🎉 你在抽奖『{title}』中获奖！\n奖品：{winner.prize_text}"
            )
        else:
            content = (
                f"🎉 你在抽奖『{title}』中获奖！\n"
                f"奖品：{winner.prize_text}\n兑奖请私聊发起者：{creator_mention}"
            )
        specs.append(
            DeliverySpec(
                dedupe_key=delivery_key(
                    event.lottery_id,
                    DeliveryType.WINNER_DM,
                    winner_id=winner.user_id,
                    prize_id=winner.prize_id,
                ),
                delivery_type=DeliveryType.WINNER_DM,
                target_id=winner.user_id,
                part_index=0,
                content=content,
                winner_id=winner.user_id,
                prize_id=winner.prize_id,
            )
        )
    summary_lines = [f"你的抽奖『{title}』已结束。"]
    if winners:
        for winner in winners:
            summary_lines.append(
                f"你的抽奖中，{winner.prize_text}中奖者：<@{winner.user_id}>。"
            )
    else:
        summary_lines.append("你的抽奖中，本次没有中奖者。")
    assigned = {winner.prize_id for winner in winners}
    unsent = [
        prize.prize_text
        for prize in prizes
        if prize.prize_id not in assigned
    ]
    if unsent:
        summary_lines.append(f"部分奖品因参与人数不够未能送出：{'、'.join(unsent)}")
    for part_index, chunk in enumerate(
        split_lines(summary_lines, DELIVERY_CHUNK_LIMIT)
    ):
        specs.append(
            DeliverySpec(
                dedupe_key=delivery_key(
                    event.lottery_id,
                    DeliveryType.CREATOR_SUMMARY,
                    target_id=event.creator_id,
                    part_index=part_index,
                ),
                delivery_type=DeliveryType.CREATOR_SUMMARY,
                target_id=event.creator_id,
                part_index=part_index,
                content=chunk,
            )
        )
    return specs




class LotteryService:
    def __init__(
        self,
        repository: LotteryRepository,
        settings_provider: Callable[[], Any],
        *,
        clock: Callable[[], datetime.datetime] | None = None,
        random_source: Callable[[int, int], Awaitable[int]] | None = None,
        llm_service_factory: Callable[[], LLMService] | None = None,
    ) -> None:
        self.repository = repository
        self._settings_provider = settings_provider
        self._clock = clock or (lambda: datetime.datetime.now(UTC_PLUS_8))
        self._random_source = random_source or fetch_random_number
        self._llm_service_factory = llm_service_factory or (
            lambda: LLMService(get_config().llm)
        )

    @property
    def settings(self) -> Any:
        return self._settings_provider()

    def now(self) -> datetime.datetime:
        value = self._clock()
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC_PLUS_8)
        return value.astimezone(UTC_PLUS_8)

    async def generate_quiz_question(self) -> dict[str, Any]:
        llm = self._llm_service_factory()
        request = build_quiz_generation_request()
        last_error: Exception | None = None
        try:
            for attempt in range(3):
                try:
                    result = await llm.complete(request)
                    json_text = extract_json_object_text(result.text)
                    if not json_text:
                        raise LotteryConfigError("LLM 返回格式错误，无法解析题目。")
                    data = json.loads(json_text)
                    if not isinstance(data, dict):
                        raise LotteryConfigError("LLM 返回的不是 JSON 对象。")
                    return normalize_quiz_payload(data)
                except Exception as exc:
                    last_error = exc
                    log.warning(
                        "生成抽奖题目失败 attempt=%s",
                        attempt + 1,
                        extra={"event": "lottery_quiz_generation_failed"},
                    )
        finally:
            await llm.close()
        raise LotteryConfigError("生成题目失败，请稍后重试。") from last_error

    async def create_preview(
        self,
        *,
        lottery_id: int,
        guild_id: int,
        channel_id: int,
        creator_id: int,
        title: str | None,
        participation_mode: ParticipationMode,
        required_role_ids: Sequence[int],
        min_join_days: int,
        winners_count: int,
        allow_repeat: bool,
        random_mode: RandomMode,
        prize_hosting_enabled: bool,
        draw_type: DrawTimeType,
        draw_time: datetime.datetime,
        draw_duration_minutes: int | None,
    ) -> LotteryEvent:
        settings = self.settings
        if await self.repository.count_preview_queue() >= int(settings.preview_limit):
            raise LotteryConflict("当前创建队列已满，请稍后再试。")
        if await self.repository.get_preview_by_creator(creator_id):
            raise LotteryConflict("你已有一个抽奖预览在配置中。")
        config_data = LotteryConfig(
            title=title,
            participation_mode=participation_mode,
            required_role_ids=tuple(required_role_ids),
            min_join_days=min_join_days,
            winners_count=winners_count,
            allow_repeat=allow_repeat,
            random_mode=random_mode,
            draw_type=draw_type,
            draw_time=normalize_lottery_time(draw_time),
            draw_duration_minutes=draw_duration_minutes,
        )
        validate_lottery_config(config_data)
        question_payload: Mapping[str, Any] | None = None
        if participation_mode is ParticipationMode.QUIZ:
            question_payload = await self.generate_quiz_question()
        now = self.now()
        preview_expires_at = now + datetime.timedelta(
            seconds=float(settings.preview_ttl)
        )
        event = LotteryEvent(
            lottery_id=lottery_id,
            guild_id=guild_id,
            channel_id=channel_id,
            creator_id=creator_id,
            lifecycle=LotteryLifecycle.PREVIEW,
            participation_mode=participation_mode,
            required_role_ids=tuple(required_role_ids),
            min_join_days=min_join_days,
            winners_count=winners_count,
            allow_repeat=allow_repeat,
            random_mode=random_mode,
            prize_hosting_enabled=prize_hosting_enabled,
            draw_type=draw_type,
            draw_duration_minutes=draw_duration_minutes,
            draw_time=config_data.draw_time,
            preview_expires_at=preview_expires_at,
            title=title,
            question_payload=question_payload,
            state_version=1,
        )
        await self.repository.create_lottery(event, [], creator_id)
        return event

    async def update_preview(
        self,
        lottery_id: int,
        creator_id: int,
        config: LotteryConfig,
        prize_hosting_enabled: bool,
    ) -> None:
        validate_lottery_config(config)
        await self.repository.update_preview_config(
            lottery_id, creator_id, config, prize_hosting_enabled
        )

    async def add_prizes(
        self, lottery_id: int, creator_id: int, raw_text: str
    ) -> int:
        prize_texts = parse_prize_input(raw_text)
        return await self.repository.add_prizes(
            lottery_id, creator_id, prize_texts
        )

    async def delete_prizes(
        self, lottery_id: int, creator_id: int, raw_text: str
    ) -> int:
        prizes = await self.repository.list_prizes(lottery_id)
        prize_ids = select_prize_ids_by_text(prizes, raw_text)
        return await self.repository.delete_prizes(
            lottery_id, creator_id, prize_ids
        )

    async def delete_prize(
        self, lottery_id: int, creator_id: int, prize_id: int
    ) -> int:
        return await self.repository.delete_prizes(
            lottery_id, creator_id, [prize_id]
        )

    async def cancel_preview(
        self, lottery_id: int, creator_id: int, reason: str = "创建者关闭抽奖"
    ) -> None:
        await self.repository.cancel_preview(lottery_id, creator_id, reason)

    async def publish(
        self,
        lottery_id: int,
        creator_id: int,
        sender: Callable[[LotteryEvent, datetime.datetime], Awaitable[int]],
    ) -> PublishResult:
        event = await self._require_event(lottery_id)
        if event.creator_id != creator_id:
            raise LotteryConflict("只有创建者可以发布抽奖。")
        if event.lifecycle not in {
            LotteryLifecycle.PREVIEW,
            LotteryLifecycle.ACTIVE,
        }:
            raise LotteryConflict("当前抽奖无法发布参与入口。")
        prizes = await self.repository.list_prizes(lottery_id)
        if not prizes:
            raise LotteryConflict("请先添加至少一个奖品。")
        if not has_sufficient_prize_count(len(prizes), event.winners_count):
            raise LotteryConflict("奖品数量必须大于或等于中奖人数。")
        now = self.now()
        draw_time = event.draw_time
        if event.lifecycle is LotteryLifecycle.PREVIEW:
            if event.draw_type is DrawTimeType.DURATION:
                if not event.draw_duration_minutes:
                    raise LotteryConflict("相对开奖时长配置缺失。")
                draw_time = now + datetime.timedelta(
                    minutes=int(event.draw_duration_minutes)
                )
            elif draw_time <= now:
                raise LotteryConflict("固定开奖时间已早于当前时间。")
        intent = await self.repository.begin_publish(
            lottery_id, creator_id, draw_time, now
        )
        try:
            message_id = await asyncio.wait_for(
                sender(event, intent.draw_time),
                timeout=float(self.settings.delivery_send_timeout),
            )
        except Exception as exc:
            permanent = isinstance(
                exc, (discord.NotFound, discord.Forbidden, ValueError)
            )
            await self.repository.abort_publish(
                lottery_id,
                intent.dedupe_key,
                "publish_failed",
                not permanent,
                f"发布入口失败: {type(exc).__name__}",
            )
            raise LotteryConfigError("发布抽奖参与入口失败，请稍后再试。") from exc
        try:
            await self.repository.confirm_publish(
                lottery_id, intent.dedupe_key, message_id, self.now()
            )
        except Exception as exc:
            await self.repository.abort_publish(
                lottery_id,
                intent.dedupe_key,
                "publish_confirm_failed",
                True,
                f"确认发布结果失败: {type(exc).__name__}",
            )
            raise LotteryConfigError(
                "发布结果不确定，请先检查频道后再使用 /lottery 查询。"
            ) from exc
        updated = await self._require_event(lottery_id)
        return PublishResult(
            event=updated,
            draw_time=intent.draw_time,
            entry_index=intent.entry_index,
            duplicate=intent.previous is LotteryLifecycle.ACTIVE,
        )

    async def enter(
        self,
        lottery_id: int,
        user_id: int,
        *,
        guild: discord.Guild | None,
        member: discord.Member | None,
        channel_id: int,
        answer: str | None = None,
    ) -> EntryResult:
        event = await self._require_event(lottery_id)
        now = self.now()
        if not is_entry_open(event.lifecycle, event.draw_time, now):
            raise LotteryConflict("抽奖未在进行中或已截止。")
        if guild is None or guild.id != event.guild_id:
            raise LotteryConflict("无法确认抽奖所在服务器。")
        if channel_id != event.channel_id:
            raise LotteryConflict("请在抽奖入口所在频道参与。")
        if member is None:
            raise LotteryConflict("无法获取成员信息。")
        reason = check_member_eligibility(
            member, event.required_role_ids, event.min_join_days, now
        )
        if reason:
            raise LotteryConflict(reason)
        is_correct = True
        if event.participation_mode is ParticipationMode.QUIZ:
            payload = event.question_payload or {}
            expected = payload.get("answer")
            is_correct = bool(answer) and answer == expected
        decision, record = await self.repository.try_enter(
            lottery_id,
            user_id,
            is_correct,
            now,
            guild.id,
            channel_id,
        )
        if decision is EntryDecision.ACCEPTED:
            message = (
                "✅ 答题完成，已记录参与。"
                if is_correct
                else "❌ 回答错误，无法参与抽奖。"
            )
        elif decision is EntryDecision.ALREADY_ACCEPTED:
            message = "⚠️ 你已经参与过该抽奖。"
        else:
            message = "⚠️ 你已经答题但未通过，无法再次参与。"
        return EntryResult(decision=decision, record=record, message=message)

    async def _require_event(self, lottery_id: int) -> LotteryEvent:
        event = await self.repository.get_event(lottery_id)
        if event is None:
            raise LotteryNotFound("抽奖不存在。")
        return event


    # ------------------------------------------------------------------
    # 开奖
    # ------------------------------------------------------------------
    async def draw_once(self, lottery_id: int) -> DrawReport | None:
        settings = self.settings
        now = self.now()
        token = uuid.uuid4().hex
        claimed = await self.repository.claim_draw(lottery_id, now, token)
        if not claimed:
            return None
        event = await self._require_event(lottery_id)
        try:
            inputs = await self.repository.load_draw_inputs(lottery_id)
            if not inputs.prizes:
                raise LotteryConfigError("抽奖未配置奖品。")
            if len(inputs.prizes) < inputs.event.winners_count:
                raise LotteryConfigError("奖品数量必须大于或等于中奖人数。")
            candidates = [
                entry.user_id
                for entry in inputs.entries
                if entry.answered_correct
            ]
            if not candidates:
                committed = await self.repository.commit_draw(
                    lottery_id,
                    token,
                    (),
                    DrawOutcome.NO_ELIGIBLE_ENTRIES,
                    "none",
                    self.now(),
                )
                return DrawReport(
                    lottery_id=lottery_id,
                    outcome=DrawOutcome.NO_ELIGIBLE_ENTRIES,
                    winners=(),
                    assignments=(),
                    used_pseudo_fallback=False,
                    committed=committed,
                )
            sizes = winner_slot_sizes(
                len(set(candidates)),
                inputs.event.winners_count,
                inputs.event.allow_repeat,
            )
            indices, fallback = await self._draw_indices(
                sizes, inputs.event.random_mode
            )
            winners = select_winners(
                candidates,
                inputs.event.winners_count,
                inputs.event.allow_repeat,
                indices,
            )
            assignments = plan_prize_assignments(winners, inputs.prizes)
            committed = await self.repository.commit_draw(
                lottery_id,
                token,
                assignments,
                DrawOutcome.SUCCESS,
                "pseudo" if fallback else inputs.event.random_mode.value,
                self.now(),
            )
            return DrawReport(
                lottery_id=lottery_id,
                outcome=DrawOutcome.SUCCESS,
                winners=tuple(item.winner_user_id for item in assignments),
                assignments=tuple(assignments),
                used_pseudo_fallback=fallback,
                committed=committed,
            )
        except asyncio.CancelledError:
            raise
        except LotteryConflict:
            raise
        except Exception as exc:
            permanent = isinstance(exc, LotteryConfigError)
            attempts = event.retry_count + 1
            delay = compute_retry_delay(
                attempts,
                float(settings.retry_initial),
                float(settings.retry_max),
            )
            try:
                await self.repository.fail_draw(
                    lottery_id,
                    token,
                    "draw_failed",
                    "draw",
                    str(exc) or type(exc).__name__,
                    permanent,
                    self.now(),
                    int(settings.draw_attempts),
                    delay,
                )
            except Exception:
                log.exception(
                    "记录开奖失败状态时发生异常 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_draw_failure_record_failed"},
                )
            raise

    async def _draw_indices(
        self, sizes: Sequence[int], mode: RandomMode
    ) -> tuple[list[int], bool]:
        indices: list[int] = []
        fallback = False
        for size in sizes:
            if size <= 1:
                indices.append(0)
                continue
            if mode is RandomMode.TRUE:
                value = await self._true_random_index(size)
                if value is None:
                    fallback = True
                    value = random.randrange(size)
            else:
                value = random.randrange(size)
            indices.append(value)
        return indices, fallback

    async def _true_random_index(self, size: int) -> int | None:
        for _ in range(5):
            try:
                value = await self._random_source(1, size) - 1
                if 0 <= value < size:
                    return value
                log.warning(
                    "真随机返回越界值 size=%s",
                    size,
                    extra={"event": "lottery_random_out_of_range"},
                )
            except Exception:
                log.warning(
                    "真随机失败 size=%s",
                    size,
                    extra={"event": "lottery_random_request_failed"},
                )
        log.warning(
            "真随机连续失败，改用本地伪随机",
            extra={"event": "lottery_random_fallback"},
        )
        return None

    # ------------------------------------------------------------------
    # 交付
    # ------------------------------------------------------------------
    async def start_delivery(self, lottery_id: int) -> bool:
        event = await self._require_event(lottery_id)
        if event.lifecycle not in {
            LotteryLifecycle.DRAWN,
            LotteryLifecycle.DELIVERING,
        }:
            return False
        winners = await self.repository.list_winners(lottery_id)
        prizes = await self.repository.list_prizes(lottery_id)
        specs = build_delivery_specs(event, winners, prizes)
        return await self.repository.begin_delivery(lottery_id, specs)

    async def deliver_batch(self, bot: Any, limit: int) -> int:
        tasks = await self.repository.claim_deliveries(self.now(), limit)
        if not tasks:
            return 0
        semaphore = asyncio.Semaphore(int(self.settings.delivery_concurrency))
        results = await asyncio.gather(
            *(self._deliver_one(bot, task, semaphore) for task in tasks),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                log.error(
                    "交付任务未处理异常 type=%s",
                    type(result).__name__,
                    extra={"event": "lottery_delivery_task_error"},
                    exc_info=result,
                )
        for lottery_id in sorted({task.lottery_id for task in tasks}):
            try:
                await self.repository.refresh_delivery_status(
                    lottery_id, self.now()
                )
            except Exception:
                log.exception(
                    "刷新交付聚合状态失败 lottery=%s",
                    lottery_id,
                    extra={"event": "lottery_delivery_refresh_failed"},
                )
        return len(tasks)

    async def _deliver_one(
        self, bot: Any, task: DeliveryTask, semaphore: asyncio.Semaphore
    ) -> None:
        settings = self.settings
        async with semaphore:
            try:
                content = await self._render_delivery(task)
                message_id = await asyncio.wait_for(
                    self._send(bot, task, content),
                    timeout=float(settings.delivery_send_timeout),
                )
                await self.repository.finish_delivery(
                    task.delivery_id,
                    DeliveryTaskState.SENT,
                    message_id=message_id,
                    claim_token=task.claim_token,
                    now=self.now(),
                )
            except asyncio.CancelledError:
                raise
            except _PermanentDeliveryError as exc:
                await self.repository.finish_delivery(
                    task.delivery_id,
                    DeliveryTaskState.FAILED,
                    error_code=exc.code,
                    error_message=str(exc),
                    claim_token=task.claim_token,
                    now=self.now(),
                )
            except Exception as exc:
                if should_retry(
                    task.attempts, int(settings.delivery_attempts)
                ):
                    delay = compute_retry_delay(
                        task.attempts,
                        float(settings.retry_initial),
                        float(settings.retry_max),
                    )
                    await self.repository.finish_delivery(
                        task.delivery_id,
                        DeliveryTaskState.RETRY_WAIT,
                        error_code="send_failed",
                        error_message=type(exc).__name__,
                        next_retry_at=self.now()
                        + datetime.timedelta(seconds=delay),
                        claim_token=task.claim_token,
                        now=self.now(),
                    )
                else:
                    await self.repository.finish_delivery(
                        task.delivery_id,
                        DeliveryTaskState.FAILED,
                        error_code="retry_exhausted",
                        error_message=type(exc).__name__,
                        claim_token=task.claim_token,
                        now=self.now(),
                    )

    async def _render_delivery(self, task: DeliveryTask) -> str:
        event = await self._require_event(task.lottery_id)
        winners = await self.repository.list_winners(task.lottery_id)
        prizes = await self.repository.list_prizes(task.lottery_id)
        for spec in build_delivery_specs(event, winners, prizes):
            if spec.dedupe_key == task.dedupe_key:
                return spec.content
        raise _PermanentDeliveryError(
            "delivery_spec_missing", "交付内容与已提交结果不一致"
        )

    async def _send(self, bot: Any, task: DeliveryTask, content: str) -> int:
        try:
            if task.delivery_type in {
                DeliveryType.WINNER_DM,
                DeliveryType.CREATOR_SUMMARY,
            }:
                user = bot.get_user(task.target_id)
                if user is None:
                    user = await bot.fetch_user(task.target_id)
                message = await user.send(content)
                return int(message.id)
            if task.delivery_type is DeliveryType.CHANNEL_ANNOUNCEMENT:
                channel = bot.get_channel(task.target_id)
                if channel is None:
                    channel = await bot.fetch_channel(task.target_id)
                message = await channel.send(content)
                return int(message.id)
        except discord.NotFound as exc:
            raise _PermanentDeliveryError("not_found", "发送目标不存在") from exc
        except discord.Forbidden as exc:
            raise _PermanentDeliveryError("forbidden", "无权向目标发送") from exc
        except discord.HTTPException as exc:
            if exc.status in {400, 401, 403, 404}:
                raise _PermanentDeliveryError(
                    "http_error", f"HTTP {exc.status}"
                ) from exc
            raise
        raise _PermanentDeliveryError("unknown_type", "未知交付类型")



    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    async def query(
        self, lottery_id: int, requester_id: int, is_admin: bool
    ) -> LotteryQuery:
        del requester_id, is_admin
        event = await self._require_event(lottery_id)
        prizes = await self.repository.list_prizes(lottery_id)
        winners = await self.repository.list_winners(lottery_id)
        counts = await self.repository.delivery_counts(lottery_id)
        history = await self.repository.list_history(lottery_id, 10)
        entry_count = await self.repository.count_entries(lottery_id)
        eligible_count = await self.repository.count_eligible_entries(lottery_id)
        return LotteryQuery(
            event=event,
            prizes=tuple(prizes),
            winners=tuple(winners),
            counts=counts,
            history=tuple(history),
            entry_count=entry_count,
            eligible_count=eligible_count,
        )

    @staticmethod
    def visible_winners(
        query: LotteryQuery, requester_id: int, is_admin: bool
    ) -> tuple[WinnerRecord, ...]:
        if is_admin or query.event.creator_id == requester_id:
            return query.winners
        if not query.event.prize_hosting_enabled:
            return query.winners
        visible: list[WinnerRecord] = []
        for winner in query.winners:
            if winner.user_id == requester_id:
                visible.append(winner)
            else:
                visible.append(
                    WinnerRecord(
                        user_id=winner.user_id,
                        prize_id=winner.prize_id,
                        prize_text="托管奖品",
                    )
                )
        return tuple(visible)

    async def list_lotteries(
        self,
        statuses: Sequence[LotteryLifecycle],
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[LotteryEvent, ...]:
        events = await self.repository.list_lotteries(
            statuses, max(1, min(limit, 50)), max(0, offset)
        )
        return tuple(events)

    @staticmethod
    def format_draw_time(value: datetime.datetime) -> str:
        return format_lottery_draw_time(value)

    async def get_event(self, lottery_id: int) -> LotteryEvent:
        return await self._require_event(lottery_id)

    async def get_preview_for_creator(
        self, creator_id: int
    ) -> Mapping[str, Any] | None:
        return await self.repository.get_preview_by_creator(creator_id)


    async def recover_error(
        self, lottery_id: int, target: LotteryLifecycle, actor_id: int
    ) -> LotteryLifecycle:
        event = await self._require_event(lottery_id)
        if event.lifecycle is not LotteryLifecycle.ERROR:
            raise LotteryConflict("只有 ERROR 状态可以恢复。")
        if target not in {
            LotteryLifecycle.PREVIEW,
            LotteryLifecycle.DRAWING,
        }:
            raise LotteryConflict("只允许恢复到预览或开奖阶段。")
        if await self.repository.count_winners(lottery_id):
            raise LotteryConflict("已提交中奖结果不能恢复开奖阶段。")
        await self.repository.recover_error(
            lottery_id,
            target,
            actor_id,
            self.now(),
            "管理员显式恢复",
        )
        return target



class _PermanentDeliveryError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

