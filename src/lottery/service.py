"""Lottery 业务服务。

服务组合 Repository 与 Discord 发送边界：事务只发生在 Repository，
随机数请求、私信与频道发送都在事务之外。开奖结果一旦提交，交付失败
不得改变中奖者或重新分配奖品。
"""

from __future__ import annotations

import asyncio
import datetime
import html
import inspect
import json
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Sequence

import discord
import httpx

from src.config import UTC_PLUS_8, get_config
from src.core.diagnostics import bounded_summary, exception_chain_types
from src.llm import (
    FinishReason,
    LLMRequest,
    LLMService,
    Message,
    Role,
    TextPart,
)
from src.llm.types import (
    LLMAuthError,
    LLMConfigError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from src.lottery.models import (
    PUBLIC_LOTTERY_STATES,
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
# Discord SelectOption 的 label/value 上限为 100；Embed field 上限为 1024。
QUIZ_OPTION_MAX_LENGTH = 100
QUIZ_QUESTION_MAX_LENGTH = 1000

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
        raise LotteryConfigError("LLM 题目内容为空。", reason="question_empty")
    if len(question) > QUIZ_QUESTION_MAX_LENGTH:
        raise LotteryConfigError(
            "LLM 题目内容超出 Discord 显示限制。", reason="question_too_long"
        )
    options_raw = data.get("options")
    if not isinstance(options_raw, list):
        raise LotteryConfigError("LLM 题目选项无效。", reason="options_type")
    if len(options_raw) != 4:
        raise LotteryConfigError("LLM 题目选项无效。", reason="options_count")
    options: list[str] = []
    for option in options_raw:
        if not isinstance(option, str):
            raise LotteryConfigError(
                "LLM 题目选项无效。", reason="options_type"
            )
        cleaned = option.strip()
        if not cleaned:
            raise LotteryConfigError(
                "LLM 题目选项无效。", reason="options_empty"
            )
        if len(cleaned) > QUIZ_OPTION_MAX_LENGTH:
            raise LotteryConfigError(
                "LLM 题目选项超出 Discord 组件限制。",
                reason="options_too_long",
            )
        options.append(cleaned)
    if len(set(options)) != 4:
        raise LotteryConfigError(
            "LLM 题目选项存在重复。", reason="options_duplicate"
        )
    answer = data.get("answer")
    if not isinstance(answer, str) or answer.strip() not in options:
        raise LotteryConfigError(
            "LLM 题目答案无效。", reason="answer_not_in_options"
        )
    return {"question": question, "options": options, "answer": answer.strip()}


_QUIZ_PAYLOAD_REASONS = frozenset(
    {
        "question_empty",
        "question_too_long",
        "options_count",
        "options_type",
        "options_empty",
        "options_duplicate",
        "options_too_long",
        "answer_not_in_options",
        "not_object",
    }
)


def _quiz_stage_for_exception(exc: BaseException) -> str:
    if isinstance(exc, LotteryConfigError):
        reason = getattr(exc, "reason", "")
        if reason == "finish_reason":
            return "finish_reason"
        if reason in {"empty_body", "json_extract"}:
            return "json_extract"
        if reason in _QUIZ_PAYLOAD_REASONS:
            return "payload_validation"
        return "payload_validation"
    if isinstance(exc, json.JSONDecodeError):
        return "json_decode"
    if isinstance(exc, LLMConfigError):
        return "request_build"
    if isinstance(exc, LLMTimeoutError):
        return "request_transport"
    if isinstance(exc, (LLMAuthError, LLMRateLimitError)):
        return "upstream_response"
    if isinstance(exc, LLMError):
        message = getattr(exc, "message", "")
        if exc.category == "config" or message == "请求体超过上限":
            return "request_build"
        if exc.category == "timeout":
            return "request_transport"
        if message.startswith(("LLM 网络错误", "LLM 流式网络错误")):
            return "request_transport"
        if exc.status is not None:
            return "upstream_response"
        if exc.category == "protocol":
            return "response_protocol"
        return "upstream_response"
    if isinstance(exc, (httpx.HTTPError, TimeoutError, OSError)):
        return "request_transport"
    if isinstance(exc, ValueError):
        return "request_build"
    return "unexpected"


def _find_json_error(exc: BaseException) -> json.JSONDecodeError | None:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None:
        marker = id(current)
        if marker in seen:
            return None
        seen.add(marker)
        if isinstance(current, json.JSONDecodeError):
            return current
        nested = current.__cause__ or current.__context__
        current = nested if isinstance(nested, BaseException) else None
    return None


def _quiz_provider_model(llm: Any) -> tuple[str | None, str | None]:
    provider = getattr(llm, "provider", None)
    settings = getattr(llm, "settings", None)
    provider_name = getattr(provider, "format_name", None) or getattr(
        settings, "format", None
    )
    model = getattr(provider, "model", None) or getattr(settings, "model", None)
    return (
        str(provider_name)[:64] if provider_name else None,
        str(model)[:128] if model else None,
    )


def _log_quiz_failure(
    *,
    attempt: int,
    stage: str,
    exc: BaseException,
    started: float,
    llm: Any = None,
    result: Any = None,
) -> None:
    provider, model = _quiz_provider_model(llm)
    json_error = _find_json_error(exc)
    error_summary = (
        bounded_summary(str(exc))
        if isinstance(exc, (LotteryConfigError, LLMConfigError))
        else None
    )
    category = getattr(exc, "category", None)
    status = getattr(exc, "status", None)
    retryable = getattr(exc, "retryable", None)
    finish_reason = getattr(result, "finish_reason", None)
    finish_value = (
        finish_reason.value if isinstance(finish_reason, FinishReason) else None
    )
    response_text_length = (
        len(getattr(result, "text", "") or "") if result is not None else None
    )
    fields: dict[str, Any] = {
        "event": "lottery_quiz_generation_failed",
        "attempt": attempt,
        "stage": stage,
        "provider": provider,
        "model": model,
        "http_status": status,
        "error_code": category or "quiz",
        "reason": getattr(exc, "reason", None)
        or ("json_decode" if json_error is not None else None),
        "retryable": retryable,
        "exception_type": type(exc).__name__,
        "exception_chain": exception_chain_types(exc),
        "error_summary": error_summary,
        "field": getattr(exc, "field", None),
        "finish_reason": finish_value,
        "response_text_length": response_text_length,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    if json_error is not None:
        fields["json_line"] = json_error.lineno
        fields["json_column"] = json_error.colno
        fields["json_position"] = json_error.pos
    log.warning(
        "Lottery 题目生成失败 attempt=%s stage=%s provider=%s model=%s "
        "status=%s type=%s",
        attempt,
        stage,
        provider,
        model,
        status,
        type(exc).__name__,
        extra=fields,
    )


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
        started = time.monotonic()
        try:
            llm = self._llm_service_factory()
        except Exception as exc:
            _log_quiz_failure(
                attempt=0,
                stage="llm_service_init",
                exc=exc,
                started=started,
            )
            raise
        try:
            request = build_quiz_generation_request()
        except Exception as exc:
            _log_quiz_failure(
                attempt=0,
                stage="request_build",
                exc=exc,
                started=started,
                llm=llm,
            )
            # 请求构建失败也要释放已创建的 LLMService。
            try:
                await llm.close()
            except asyncio.CancelledError:
                raise
            except MemoryError:
                raise
            except Exception as close_exc:
                _log_quiz_failure(
                    attempt=0,
                    stage="service_close",
                    exc=close_exc,
                    started=started,
                    llm=llm,
                )
            raise
        last_error: Exception | None = None
        attempt = 0
        succeeded = False
        try:
            for attempt in range(1, 4):
                result = None
                try:
                    result = await llm.complete(request)
                    if result.finish_reason not in {
                        FinishReason.COMPLETED,
                        FinishReason.STOP_SEQUENCE,
                    }:
                        raise LotteryConfigError(
                            "LLM 未正常结束，拒绝使用不完整题目。",
                            reason="finish_reason",
                        )
                    json_text = extract_json_object_text(result.text)
                    if not json_text:
                        reason = (
                            "empty_body"
                            if not (result.text or "").strip()
                            else "json_extract"
                        )
                        raise LotteryConfigError(
                            "LLM 返回格式错误，无法解析题目。",
                            reason=reason,
                        )
                    data = json.loads(json_text)
                    if not isinstance(data, dict):
                        raise LotteryConfigError(
                            "LLM 返回的不是 JSON 对象。", reason="not_object"
                        )
                    payload = normalize_quiz_payload(data)
                    succeeded = True
                    return payload
                except (asyncio.CancelledError, MemoryError):
                    # 取消与内存不足不是普通生成失败，不得进入重试与包装。
                    raise
                except Exception as exc:
                    last_error = exc
                    _log_quiz_failure(
                        attempt=attempt,
                        stage=_quiz_stage_for_exception(exc),
                        exc=exc,
                        started=started,
                        llm=llm,
                        result=result,
                    )
                    # 确定性本地配置错误不会因重新构建请求而恢复。
                    if isinstance(exc, LLMConfigError):
                        raise LotteryConfigError(
                            "抽奖题目生成的 LLM 配置无效，请检查服务配置。",
                            reason="llm_config",
                        ) from exc
            raise LotteryConfigError("生成题目失败，请稍后重试。") from last_error
        finally:
            try:
                await llm.close()
            except (asyncio.CancelledError, MemoryError):
                raise
            except Exception as exc:
                _log_quiz_failure(
                    attempt=attempt,
                    stage="service_close",
                    exc=exc,
                    started=started,
                    llm=llm,
                )
                # 生成已成功时，清理失败必须明确报错；业务失败优先。
                if succeeded:
                    raise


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
        expected_config_version: int | None = None,
    ) -> None:
        validate_lottery_config(config)
        await self.repository.update_preview_config(
            lottery_id,
            creator_id,
            config,
            prize_hosting_enabled,
            now=self.now(),
            clock=self.now,
            expected_config_version=expected_config_version,
        )

    async def add_prizes(
        self, lottery_id: int, creator_id: int, raw_text: str
    ) -> int:
        prize_texts = parse_prize_input(raw_text)
        return await self.repository.add_prizes(
            lottery_id, creator_id, prize_texts, now=self.now(), clock=self.now
        )

    async def delete_prizes(
        self, lottery_id: int, creator_id: int, raw_text: str
    ) -> int:
        prizes = await self.repository.list_prizes(lottery_id)
        prize_ids = select_prize_ids_by_text(prizes, raw_text)
        return await self.repository.delete_prizes(
            lottery_id, creator_id, prize_ids, now=self.now(), clock=self.now
        )

    async def delete_prize(
        self, lottery_id: int, creator_id: int, prize_id: int
    ) -> int:
        return await self.repository.delete_prizes(
            lottery_id, creator_id, [prize_id], now=self.now(), clock=self.now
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
        now = self.now()
        # 奖品数量、配置版本、预览有效期与开奖时间由 begin_publish
        # 在同一事务内重新校验，事务外只做快速失败。
        intent = await self.repository.begin_publish(
            lottery_id,
            creator_id,
            event.config_version,
            now,
            clock=self.now,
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
            clock=self.now,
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
        """执行一次有界开奖尝试。

        draw_timeout 是单次开奖尝试的总预算，覆盖取得执行权后的数据读取、
        真随机等待与提交前检查，并为本地伪随机回退和提交预留固定时间。
        最终提交不中途取消；Database.transaction 只负责连接获取、提交与
        回滚，不提供任意 SQL 语句的执行时长上限。提交异常时先查询已持久化
        事实，避免把已提交结果误判为失败后重新开奖。
        """

        settings = self.settings
        now = self.now()
        token = uuid.uuid4().hex
        claimed = await self.repository.claim_draw(
            lottery_id,
            now,
            token,
            max_attempts=int(getattr(settings, "draw_attempts", 5)),
        )
        if not claimed:
            return None
        event: LotteryEvent | None = None
        loop = asyncio.get_running_loop()
        timeout = float(getattr(settings, "draw_timeout", 120.0))
        deadline = loop.time() + timeout
        # 为本地伪随机回退、交付正文生成与提交准备预留时间。
        reserve = min(5.0, max(0.05, timeout * 0.2))
        reserve = min(reserve, timeout * 0.5)
        random_deadline = deadline - reserve
        try:
            event = await self._await_draw_step(
                self._require_event(lottery_id), deadline, "event"
            )
            inputs = await self._await_draw_step(
                self.repository.load_draw_inputs(lottery_id), deadline, "inputs"
            )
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
                specs = build_delivery_specs(inputs.event, (), inputs.prizes)
                self._require_draw_budget(deadline, "commit")
                committed = await self.repository.commit_draw(
                    lottery_id,
                    token,
                    (),
                    DrawOutcome.NO_ELIGIBLE_ENTRIES,
                    "none",
                    specs,
                    self.now(),
                )
                if not committed:
                    report = await self._committed_facts_report(lottery_id)
                    if report is not None:
                        return report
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
                sizes, inputs.event.random_mode, random_deadline
            )
            winners = select_winners(
                candidates,
                inputs.event.winners_count,
                inputs.event.allow_repeat,
                indices,
            )
            assignments = plan_prize_assignments(winners, inputs.prizes)
            winner_records = tuple(
                WinnerRecord(
                    user_id=item.winner_user_id,
                    prize_id=item.prize_id,
                    prize_text=item.prize_text,
                )
                for item in assignments
            )
            specs = build_delivery_specs(
                inputs.event, winner_records, inputs.prizes
            )
            self._require_draw_budget(deadline, "commit")
            committed = await self.repository.commit_draw(
                lottery_id,
                token,
                assignments,
                DrawOutcome.SUCCESS,
                "pseudo" if fallback else inputs.event.random_mode.value,
                specs,
                self.now(),
            )
            if not committed:
                report = await self._committed_facts_report(lottery_id)
                if report is not None:
                    return report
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
        except Exception as exc:
            report = await self._committed_facts_report(lottery_id)
            if report is not None:
                return report
            await self._record_draw_failure(
                lottery_id,
                token,
                event,
                exc,
                settings,
                permanent=isinstance(exc, LotteryConfigError),
            )
            raise

    async def _committed_facts_report(
        self, lottery_id: int
    ) -> DrawReport | None:
        """提交结果不确定时，以持久化事实决定是否仍需记录失败。"""

        try:
            facts = await self.repository.load_draw_facts(lottery_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "读取开奖持久化事实失败 lottery=%s",
                lottery_id,
                extra={"event": "lottery_draw_facts_failed"},
            )
            return None
        if not facts.committed:
            return None
        log.warning(
            "开奖已由持久化事实确认 lottery=%s outcome=%s winners=%s",
            lottery_id,
            facts.outcome.value,
            len(facts.winners),
            extra={"event": "lottery_draw_committed_confirmed"},
        )
        return DrawReport(
            lottery_id=lottery_id,
            outcome=facts.outcome,
            winners=facts.winners,
            assignments=(),
            used_pseudo_fallback=False,
            committed=True,
        )

    @staticmethod
    def _require_draw_budget(deadline: float, stage: str) -> None:
        if deadline - asyncio.get_running_loop().time() <= 0:
            raise _DrawDeadlineExceeded(f"开奖阶段 {stage} 超出执行预算。")

    async def _await_draw_step(
        self, awaitable: Awaitable[Any], deadline: float, stage: str
    ) -> Any:
        """只对无副作用的读取阶段施加剩余预算，提交阶段不中途取消。"""

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            raise _DrawDeadlineExceeded(f"开奖阶段 {stage} 超出执行预算。")
        try:
            return await asyncio.wait_for(awaitable, timeout=remaining)
        except TimeoutError as exc:
            raise _DrawDeadlineExceeded(
                f"开奖阶段 {stage} 等待超出执行预算。"
            ) from exc

    async def _record_draw_failure(
        self,
        lottery_id: int,
        token: str,
        event: LotteryEvent | None,
        exc: BaseException,
        settings: Any,
        *,
        permanent: bool,
    ) -> None:
        attempts = (
            max(event.draw_attempt, event.retry_count + 1)
            if event is not None
            else 1
        )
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

    async def _draw_indices(
        self,
        sizes: Sequence[int],
        mode: RandomMode,
        deadline: float,
    ) -> tuple[list[int], bool]:
        indices: list[int] = []
        fallback = False
        for size in sizes:
            if size <= 1:
                indices.append(0)
                continue
            if mode is RandomMode.TRUE:
                value = await self._true_random_index(size, deadline)
                if value is None:
                    fallback = True
                    value = random.randrange(size)
            else:
                value = random.randrange(size)
            indices.append(value)
        return indices, fallback

    async def _true_random_index(
        self, size: int, deadline: float
    ) -> int | None:
        loop = asyncio.get_running_loop()
        for _ in range(5):
            remaining = deadline - loop.time()
            if remaining <= 0:
                log.warning(
                    "真随机请求超出本次开奖预算，改用本地伪随机",
                    extra={"event": "lottery_random_deadline_exceeded"},
                )
                return None
            try:
                value = await asyncio.wait_for(
                    self._random_source(1, size),
                    timeout=min(10.0, remaining),
                )
                value -= 1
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
        # 交付计划已在开奖事务中提交；这里只切换状态，不重建任何记录。
        return await self.repository.begin_delivery(lottery_id)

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
        """执行一次交付，严格区分未发送、已发送和结果不确定。"""

        settings = self.settings
        async with semaphore:
            try:
                content = await self._render_delivery(task)
            except asyncio.CancelledError:
                raise
            except _PermanentDeliveryError as exc:
                await self._persist_delivery(
                    task,
                    DeliveryTaskState.FAILED,
                    error_code=exc.code,
                    error_message=str(exc),
                )
                return
            except Exception as exc:
                # 渲染阶段没有外部副作用，可以安全重试。
                await self._schedule_delivery_retry(task, exc, settings)
                return
            try:
                message_id = await asyncio.wait_for(
                    self._send(bot, task, content),
                    timeout=float(settings.delivery_send_timeout),
                )
            except asyncio.CancelledError:
                raise
            except _PermanentDeliveryError as exc:
                await self._persist_delivery(
                    task,
                    DeliveryTaskState.FAILED,
                    error_code=exc.code,
                    error_message=str(exc),
                )
                return
            except _NotSentDeliveryError as exc:
                # 明确在发送前失败，才允许自动重试。
                await self._schedule_delivery_retry(task, exc, settings)
                return
            except (TimeoutError, _UnknownDeliveryOutcome) as exc:
                await self._persist_delivery(
                    task,
                    DeliveryTaskState.UNKNOWN,
                    error_code="send_outcome_unknown",
                    error_message=str(exc) or type(exc).__name__,
                )
                return
            except Exception as exc:
                # 未知发送异常可能已经产生外部副作用，不得自动重发。
                await self._persist_delivery(
                    task,
                    DeliveryTaskState.UNKNOWN,
                    error_code="send_outcome_unknown",
                    error_message=type(exc).__name__,
                )
                return
            persisted = await self._persist_delivery(
                task,
                DeliveryTaskState.SENT,
                message_id=message_id,
            )
            if not persisted:
                log.error(
                    "交付已发送但数据库确认失败，保留 SENDING 等待恢复 lottery=%s delivery=%s",
                    task.lottery_id,
                    task.delivery_id,
                    extra={"event": "lottery_delivery_confirm_failed"},
                )

    async def _schedule_delivery_retry(
        self,
        task: DeliveryTask,
        exc: BaseException,
        settings: Any,
    ) -> None:
        if should_retry(task.attempts, int(settings.delivery_attempts)):
            delay = compute_retry_delay(
                task.attempts,
                float(settings.retry_initial),
                float(settings.retry_max),
            )
            await self._persist_delivery(
                task,
                DeliveryTaskState.RETRY_WAIT,
                error_code="send_failed",
                error_message=type(exc).__name__,
                next_retry_at=self.now()
                + datetime.timedelta(seconds=delay),
            )
            return
        await self._persist_delivery(
            task,
            DeliveryTaskState.FAILED,
            error_code="retry_exhausted",
            error_message=type(exc).__name__,
        )

    async def _persist_delivery(
        self,
        task: DeliveryTask,
        state: DeliveryTaskState,
        **kwargs: Any,
    ) -> bool:
        """有界补写交付状态；失败时保留 SENDING，交由恢复流程隔离。"""

        for attempt in range(2):
            try:
                return await self.repository.finish_delivery(
                    task.delivery_id,
                    state,
                    claim_token=task.claim_token,
                    now=self.now(),
                    **kwargs,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "写入交付状态失败 delivery=%s state=%s attempt=%s",
                    task.delivery_id,
                    state.value,
                    attempt + 1,
                    extra={"event": "lottery_delivery_state_write_failed"},
                )
                if attempt == 0:
                    await asyncio.sleep(0.1)
        return False

    async def _render_delivery(self, task: DeliveryTask) -> str:
        """只读取开奖事务中持久化的正文，不重新生成分片。"""

        if task.content:
            return task.content
        log.error(
            "交付任务缺少已提交正文 lottery=%s delivery=%s",
            task.lottery_id,
            task.delivery_id,
            extra={"event": "lottery_delivery_content_missing"},
        )
        raise _PermanentDeliveryError(
            "delivery_content_missing", "交付正文缺失，需人工核实后处理"
        )

    async def _send(self, bot: Any, task: DeliveryTask, content: str) -> int:
        try:
            target: Any
            if task.delivery_type in {
                DeliveryType.WINNER_DM,
                DeliveryType.CREATOR_SUMMARY,
            }:
                target = bot.get_user(task.target_id)
                if target is None:
                    target = await bot.fetch_user(task.target_id)
            elif task.delivery_type is DeliveryType.CHANNEL_ANNOUNCEMENT:
                target = bot.get_channel(task.target_id)
                if target is None:
                    target = await bot.fetch_channel(task.target_id)
            else:
                raise _PermanentDeliveryError("unknown_type", "未知交付类型")
        except _PermanentDeliveryError:
            raise
        except discord.NotFound as exc:
            raise _PermanentDeliveryError("not_found", "发送目标不存在") from exc
        except discord.Forbidden as exc:
            raise _PermanentDeliveryError("forbidden", "无权向目标发送") from exc
        except discord.HTTPException as exc:
            if exc.status in {400, 401, 403, 404}:
                raise _PermanentDeliveryError(
                    "http_error", f"HTTP {exc.status}"
                ) from exc
            raise _NotSentDeliveryError(
                "target_lookup_failed", f"HTTP {exc.status}"
            ) from exc
        except Exception as exc:
            # 目标解析失败发生在发送之前，没有外部副作用。
            raise _NotSentDeliveryError(
                "target_lookup_failed", type(exc).__name__
            ) from exc
        try:
            message = await target.send(content)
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
            raise _UnknownDeliveryOutcome(
                "send_outcome_unknown", f"HTTP {exc.status}"
            ) from exc
        except Exception as exc:
            raise _UnknownDeliveryOutcome(
                "send_outcome_unknown", type(exc).__name__
            ) from exc




    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    async def query(
        self,
        lottery_id: int,
        requester_id: int,
        is_admin: bool,
        *,
        guild_id: int | None,
        can_access_channel: Callable[[int], Awaitable[bool] | bool] | None = None,
    ) -> LotteryQuery:
        """读取抽奖详情，先验证请求者的查询范围与频道访问边界。"""

        event = await self._require_event(lottery_id)
        if not await self._can_access_event(
            event, requester_id, is_admin, guild_id, can_access_channel
        ):
            raise LotteryNotFound("抽奖不存在或无权查询。")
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
    async def _channel_allowed(
        checker: Callable[[int], Awaitable[bool] | bool] | None,
        channel_id: int,
    ) -> bool:
        if checker is None:
            return True
        result = checker(channel_id)
        if inspect.isawaitable(result):
            result = await result
        return bool(result)

    async def _can_access_event(
        self,
        event: LotteryEvent,
        requester_id: int,
        is_admin: bool,
        guild_id: int | None,
        checker: Callable[[int], Awaitable[bool] | bool] | None,
    ) -> bool:
        if not self.can_view_event(event, requester_id, is_admin, guild_id):
            return False
        if is_admin or event.creator_id == requester_id:
            return True
        return await self._channel_allowed(checker, event.channel_id)

    @staticmethod
    def can_view_event(
        event: LotteryEvent,
        requester_id: int,
        is_admin: bool,
        guild_id: int | None,
    ) -> bool:
        """创建者、授权管理员与同服务器公开抽奖可查询。"""

        if is_admin:
            return True
        if guild_id is None or event.guild_id != guild_id:
            return False
        if event.creator_id == requester_id:
            return True
        return event.lifecycle in PUBLIC_LOTTERY_STATES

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
        requester_id: int,
        is_admin: bool,
        *,
        guild_id: int | None,
        limit: int = 20,
        offset: int = 0,
        can_access_channel: Callable[[int], Awaitable[bool] | bool] | None = None,
    ) -> tuple[LotteryEvent, ...]:
        """分页读取抽奖；普通用户只能看到自己可访问频道中的记录。"""

        if guild_id is None and not is_admin:
            return ()
        page_size = max(1, min(limit, 50))
        page_offset = max(0, offset)
        creator_id = None if is_admin else requester_id
        public_statuses: Sequence[LotteryLifecycle] | None = (
            None if is_admin else tuple(PUBLIC_LOTTERY_STATES)
        )
        # 分页偏移直接下推给仓储，单次只读取当前页大小的有界窗口。
        # 该窗口约束单次扫描工作量，不限制用户通过后续分页访问的数据总量。
        batch = await self.repository.list_lotteries(
            statuses,
            page_size,
            page_offset,
            guild_id=guild_id,
            creator_id=creator_id,
            public_statuses=public_statuses,
        )
        accepted: list[LotteryEvent] = []
        for event in batch:
            if await self._can_access_event(
                event, requester_id, is_admin, guild_id, can_access_channel
            ):
                accepted.append(event)
        return tuple(accepted)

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
        self,
        lottery_id: int,
        target: LotteryLifecycle,
        actor_id: int,
        *,
        confirmed: bool = False,
    ) -> LotteryLifecycle:
        event = await self._require_event(lottery_id)
        if event.lifecycle is not LotteryLifecycle.ERROR:
            raise LotteryConflict("只有 ERROR 状态可以恢复。")
        if target not in {
            LotteryLifecycle.PREVIEW,
            LotteryLifecycle.DRAWING,
        }:
            raise LotteryConflict("只允许恢复到预览或开奖阶段。")
        await self.repository.recover_error(
            lottery_id,
            target,
            actor_id,
            self.now(),
            "管理员显式恢复",
            float(self.settings.preview_ttl),
            confirmed,
        )
        return target


class _DrawDeadlineExceeded(RuntimeError):
    """开奖尝试的读取或随机阶段超出执行预算。"""


class _PermanentDeliveryError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _NotSentDeliveryError(RuntimeError):
    """可以确认外部副作用尚未发生的临时错误。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _UnknownDeliveryOutcome(RuntimeError):
    """请求可能已经到达 Discord，结果必须按 UNKNOWN 处理。"""

