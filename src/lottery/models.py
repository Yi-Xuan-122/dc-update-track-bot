"""Lottery 领域模型与纯逻辑。

本模块只包含不可变数据、状态转换规则与可注入随机源的纯函数，
不访问数据库、Discord 或网络。生命周期、开奖结果与交付结果三个
维度彼此独立，禁止用单一状态字段表达全部业务事实。
"""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

from src.config import UTC_PLUS_8


class LotteryConfigError(ValueError):
    """抽奖配置或业务前置条件不合法。"""


class LotteryStateError(LotteryConfigError):
    """非法的抽奖生命周期转换。"""


class LotteryLifecycle(str, Enum):
    PREVIEW = "preview"
    PUBLISHING = "publishing"
    ACTIVE = "active"
    DRAWING = "drawing"
    DRAWN = "drawn"
    DELIVERING = "delivering"
    FINISHED = "finished"
    CANCELLED = "cancelled"
    ERROR = "error"


# 旧代码通过 LotteryStatus 读取状态；保留同名别名，避免两套状态值。
LotteryStatus = LotteryLifecycle


class DrawOutcome(str, Enum):
    PENDING = "pending"
    SUCCESS = "success"
    NO_ELIGIBLE_ENTRIES = "no_eligible_entries"
    FAILED = "failed"
    UNKNOWN = "unknown"


class DeliveryStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    SUCCESS = "success"
    PARTIAL_FAILURE = "partial_failure"
    FAILED = "failed"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class DeliveryType(str, Enum):
    WINNER_DM = "winner_dm"
    CHANNEL_ANNOUNCEMENT = "channel_announcement"
    CREATOR_SUMMARY = "creator_summary"
    # 参与入口发布意图；不计入开奖交付汇总。
    ENTRY_PUBLICATION = "entry_publication"


class DeliveryTaskState(str, Enum):
    PENDING = "pending"
    SENDING = "sending"
    RETRY_WAIT = "retry_wait"
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"
    SKIPPED = "skipped"


class ParticipationMode(str, Enum):
    OPEN = "open"
    QUIZ = "quiz"


class RandomMode(str, Enum):
    TRUE = "true"
    PSEUDO = "pseudo"


class DrawTimeType(str, Enum):
    DURATION = "duration"
    FIXED = "fixed"


class EntryDecision(str, Enum):
    ACCEPTED = "accepted"
    ALREADY_ACCEPTED = "already_accepted"
    ALREADY_REJECTED = "already_rejected"


class LegacyDisposition(str, Enum):
    KEEP = "keep"
    CANCEL = "cancel"
    ISOLATE = "isolate"


DELIVERY_TERMINAL_STATES = frozenset(
    {
        DeliveryTaskState.SENT,
        DeliveryTaskState.FAILED,
        DeliveryTaskState.UNKNOWN,
        DeliveryTaskState.SKIPPED,
    }
)

DELIVERY_ACTIVE_STATES = frozenset(
    {
        DeliveryTaskState.PENDING,
        DeliveryTaskState.SENDING,
        DeliveryTaskState.RETRY_WAIT,
    }
)

# 普通用户可查询的公开抽奖状态。预览、发布中、异常与取消不属于公开结果。
PUBLIC_LOTTERY_STATES = frozenset(
    {
        LotteryLifecycle.ACTIVE,
        LotteryLifecycle.DRAWING,
        LotteryLifecycle.DRAWN,
        LotteryLifecycle.DELIVERING,
        LotteryLifecycle.FINISHED,
    }
)

# 开奖交付任务；ENTRY_PUBLICATION 不参与 DeliveryStatus 聚合。
DRAW_DELIVERY_TYPES = frozenset(
    {
        DeliveryType.WINNER_DM.value,
        DeliveryType.CHANNEL_ANNOUNCEMENT.value,
        DeliveryType.CREATOR_SUMMARY.value,
    }
)


LOTTERY_LIFECYCLE_TRANSITIONS: Mapping[LotteryLifecycle, frozenset[LotteryLifecycle]] = {
    LotteryLifecycle.PREVIEW: frozenset(
        {LotteryLifecycle.PUBLISHING, LotteryLifecycle.CANCELLED}
    ),
    LotteryLifecycle.PUBLISHING: frozenset(
        {LotteryLifecycle.ACTIVE, LotteryLifecycle.PREVIEW, LotteryLifecycle.ERROR}
    ),
    LotteryLifecycle.ACTIVE: frozenset(
        {LotteryLifecycle.DRAWING, LotteryLifecycle.CANCELLED}
    ),
    LotteryLifecycle.DRAWING: frozenset(
        {LotteryLifecycle.DRAWN, LotteryLifecycle.ERROR}
    ),
    LotteryLifecycle.DRAWN: frozenset({LotteryLifecycle.DELIVERING}),
    LotteryLifecycle.DELIVERING: frozenset({LotteryLifecycle.FINISHED}),
    # 只允许恢复失败或结果不确定的交付，不改变已提交的开奖结果。
    LotteryLifecycle.FINISHED: frozenset({LotteryLifecycle.FINISHED}),
    LotteryLifecycle.CANCELLED: frozenset(),
    LotteryLifecycle.ERROR: frozenset(
        {
            LotteryLifecycle.PREVIEW,
            LotteryLifecycle.PUBLISHING,
            LotteryLifecycle.DRAWING,
        }
    ),
}


def can_transition(
    current: LotteryLifecycle | str,
    target: LotteryLifecycle | str,
) -> bool:
    current_state = LotteryLifecycle(current)
    target_state = LotteryLifecycle(target)
    return target_state in LOTTERY_LIFECYCLE_TRANSITIONS[current_state]


def ensure_transition(
    current: LotteryLifecycle | str,
    target: LotteryLifecycle | str,
) -> None:
    if not can_transition(current, target):
        raise LotteryStateError(
            f"不允许从 {LotteryLifecycle(current).value} 切换到 "
            f"{LotteryLifecycle(target).value}"
        )


def _as_utc8(value: datetime.datetime) -> datetime.datetime:
    """旧 DATETIME 为 naive，按旧部署时区 UTC+8 解释。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC_PLUS_8)
    return value.astimezone(UTC_PLUS_8)


def storage_time_to_utc8(
    value: datetime.datetime, legacy: bool
) -> datetime.datetime:
    """把数据库 naive 时间按来源语义解释为 UTC+8 时间。

    native 记录按 UTC 存储，legacy 记录按 UTC+8 存储。该函数只负责
    读取解释，不修改数据库中的既有值。
    """

    if value.tzinfo is None:
        zone = UTC_PLUS_8 if legacy else datetime.timezone.utc
        return value.replace(tzinfo=zone).astimezone(UTC_PLUS_8)
    return value.astimezone(UTC_PLUS_8)


def _storage_time(value: datetime.datetime, legacy: bool) -> datetime.datetime:
    return storage_time_to_utc8(value, legacy)


def _json_value(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _role_id_tuple(value: Any) -> tuple[int, ...]:
    parsed = _json_value(value, [])
    if not isinstance(parsed, (list, tuple)):
        return ()
    result: list[int] = []
    for item in parsed:
        try:
            role_id = int(item)
        except (TypeError, ValueError):
            continue
        if role_id > 0 and role_id not in result:
            result.append(role_id)
    return tuple(result)


@dataclass(frozen=True)
class LotteryConfig:
    title: str | None
    participation_mode: ParticipationMode
    required_role_ids: tuple[int, ...]
    min_join_days: int
    winners_count: int
    allow_repeat: bool
    random_mode: RandomMode
    draw_type: DrawTimeType
    draw_time: datetime.datetime
    draw_duration_minutes: int | None = None


@dataclass(frozen=True)
class Prize:
    prize_id: int
    prize_text: str


@dataclass(frozen=True)
class EntryRecord:
    user_id: int
    answered_correct: bool


@dataclass(frozen=True)
class PrizeAssignment:
    winner_user_id: int
    prize_id: int
    prize_text: str


@dataclass(frozen=True)
class DeliverySpec:
    """待发送的一份交付任务。

    content 在开奖事务内与交付计划一并持久化；交付阶段只读取该正文，
    不重新生成分片，避免重启或规则变化改变已提交的业务内容。
    """

    dedupe_key: str
    delivery_type: DeliveryType
    target_id: int
    part_index: int
    content: str
    winner_id: int | None = None
    prize_id: int | None = None


@dataclass(frozen=True)
class LotteryEvent:
    lottery_id: int
    guild_id: int
    channel_id: int
    creator_id: int
    lifecycle: LotteryLifecycle
    participation_mode: ParticipationMode
    required_role_ids: tuple[int, ...]
    min_join_days: int
    winners_count: int
    allow_repeat: bool
    random_mode: RandomMode
    prize_hosting_enabled: bool
    draw_type: DrawTimeType
    draw_duration_minutes: int | None
    draw_time: datetime.datetime
    preview_expires_at: datetime.datetime
    title: str | None = None
    question_payload: Mapping[str, Any] | None = None
    draw_outcome: DrawOutcome = DrawOutcome.PENDING
    delivery_status: DeliveryStatus = DeliveryStatus.NOT_APPLICABLE
    actual_random_mode: str | None = None
    state_version: int = 0
    config_version: int = 1
    retry_count: int = 0
    draw_attempt: int = 0
    error_code: str | None = None
    error_stage: str | None = None
    data_origin: str = "native"

    @property
    def draw_time_utc8(self) -> datetime.datetime:
        return _as_utc8(self.draw_time)

    @property
    def preview_expires_utc8(self) -> datetime.datetime:
        return _as_utc8(self.preview_expires_at)

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> LotteryEvent:
        raw_question = _json_value(row.get("question_payload"), None)
        question = raw_question if isinstance(raw_question, Mapping) else None
        draw_duration = row.get("draw_duration_minutes")
        origin = str(row.get("data_origin", "native"))
        legacy = origin == "legacy"
        return cls(
            lottery_id=int(row["lottery_id"]),
            guild_id=int(row.get("guild_id", 0) or 0),
            channel_id=int(row.get("channel_id", 0) or 0),
            creator_id=int(row.get("creator_id", 0) or 0),
            lifecycle=LotteryLifecycle(str(row.get("status", "preview")).lower()),
            participation_mode=ParticipationMode(
                str(row.get("participation_mode", "open")).lower()
            ),
            required_role_ids=_role_id_tuple(row.get("required_role_ids")),
            min_join_days=int(row.get("min_join_days", 0) or 0),
            winners_count=int(row.get("winners_count", 1) or 1),
            allow_repeat=bool(row.get("allow_repeat", False)),
            random_mode=RandomMode(str(row.get("random_mode", "true")).lower()),
            prize_hosting_enabled=bool(row.get("prize_hosting_enabled", False)),
            draw_type=DrawTimeType(str(row.get("draw_type", "fixed")).lower()),
            draw_duration_minutes=(
                int(draw_duration) if draw_duration is not None else None
            ),
            draw_time=_storage_time(_require_datetime(row.get("draw_time")), legacy),
            preview_expires_at=_storage_time(
                _require_datetime(row.get("preview_expires_at")), legacy
            ),
            title=row.get("title"),
            question_payload=question,
            draw_outcome=DrawOutcome(
                str(row.get("draw_outcome", DrawOutcome.PENDING.value)).lower()
            ),
            delivery_status=DeliveryStatus(
                str(
                    row.get("delivery_status", DeliveryStatus.NOT_APPLICABLE.value)
                ).lower()
            ),
            actual_random_mode=row.get("actual_random_mode"),
            state_version=int(row.get("state_version", 0) or 0),
            config_version=int(row.get("config_version", 1) or 1),
            retry_count=int(row.get("retry_count", 0) or 0),
            draw_attempt=int(row.get("draw_attempt", 0) or 0),
            error_code=row.get("error_code"),
            error_stage=row.get("error_stage"),
            data_origin=origin,
        )


def _require_datetime(value: Any) -> datetime.datetime:
    if not isinstance(value, datetime.datetime):
        raise LotteryConfigError("抽奖时间字段缺失或类型非法。")
    return value



def parse_role_ids(
    role_text: str | None, default_role_id: int | None
) -> tuple[int, ...]:
    if role_text:
        role_ids = [int(rid) for rid in re.findall(r"\d+", role_text)]
    else:
        role_ids = []
    if not role_ids and default_role_id:
        role_ids = [default_role_id]
    return tuple(dict.fromkeys(role_ids))


def normalize_lottery_time(draw_time: datetime.datetime) -> datetime.datetime:
    return _as_utc8(draw_time)


def format_lottery_draw_time(draw_time: datetime.datetime) -> str:
    return _as_utc8(draw_time).strftime("%Y-%m-%d %H:%M UTC+8")


def build_draw_time_preview_text(
    draw_type: DrawTimeType | str,
    draw_time: datetime.datetime,
    draw_duration_minutes: int | None,
) -> str:
    draw_type_value = (
        draw_type.value if isinstance(draw_type, DrawTimeType) else str(draw_type)
    )
    if draw_type_value == DrawTimeType.DURATION.value:
        if draw_duration_minutes:
            return (
                "以第一次执行 /lottery 开始 的时间为准，"
                f"{draw_duration_minutes} 分钟后开奖"
            )
        return "以第一次执行 /lottery 开始 的时间为准开奖"
    return format_lottery_draw_time(draw_time)


def parse_draw_time(
    draw_after_minutes: int | None,
    draw_at_str: str | None,
    now: datetime.datetime | None = None,
) -> tuple[DrawTimeType, datetime.datetime, int | None]:
    current = _as_utc8(now) if now is not None else datetime.datetime.now(UTC_PLUS_8)
    if draw_after_minutes is not None and draw_at_str is not None:
        raise LotteryConfigError("开奖时间只能选择一种方式。")
    if draw_after_minutes is None and draw_at_str is None:
        raise LotteryConfigError("必须设置开奖时间或开奖时长。")
    if draw_after_minutes is not None:
        if draw_after_minutes < 3 or draw_after_minutes > 7 * 24 * 60:
            raise LotteryConfigError("开奖时长必须在 3 分钟到 7 天之间。")
        return (
            DrawTimeType.DURATION,
            current + datetime.timedelta(minutes=draw_after_minutes),
            draw_after_minutes,
        )
    draw_at_value = draw_at_str or ""
    if not re.fullmatch(r"\d{2}-\d{2}-\d{2}:\d{2}", draw_at_value):
        raise LotteryConfigError(
            "开奖时间格式必须为 MM-DD-HH:MM，例如 02-24-12:00。"
        )
    match = re.fullmatch(r"(\d{2})-(\d{2})-(\d{2}):(\d{2})", draw_at_value)
    if not match:
        raise LotteryConfigError(
            "开奖时间格式必须为 MM-DD-HH:MM，例如 02-24-12:00。"
        )
    month, day, hour, minute = map(int, match.groups())
    try:
        draw_time = datetime.datetime(
            current.year, month, day, hour, minute, tzinfo=UTC_PLUS_8
        )
    except ValueError as exc:
        raise LotteryConfigError("开奖时间无效，请检查日期。") from exc
    if draw_time <= current:
        raise LotteryConfigError("开奖时间必须晚于当前时间。")
    return DrawTimeType.FIXED, draw_time, None


def validate_lottery_config(config_data: LotteryConfig) -> None:
    if config_data.min_join_days < 0:
        raise LotteryConfigError("加入天数不能为负数。")
    if config_data.winners_count <= 0:
        raise LotteryConfigError("中奖人数必须大于 0。")
    if config_data.winners_count > 100:
        raise LotteryConfigError("中奖人数不能超过 100。")
    if config_data.title is not None and len(config_data.title) > 200:
        raise LotteryConfigError("抽奖标题不能超过 200 个字符。")


def validate_prize_text(prize_text: str) -> str:
    if not prize_text or not prize_text.strip():
        raise LotteryConfigError("奖品内容不能为空。")
    cleaned = prize_text.strip()
    if len(cleaned) > 200:
        raise LotteryConfigError("奖品内容不能超过 200 个字符。")
    return cleaned


def is_entry_open(
    lifecycle: LotteryLifecycle | str,
    draw_time: datetime.datetime,
    now: datetime.datetime,
) -> bool:
    """参与截止判定：必须 ACTIVE 且当前时间严格早于开奖时间。"""

    if LotteryLifecycle(lifecycle) is not LotteryLifecycle.ACTIVE:
        return False
    return _as_utc8(now) < _as_utc8(draw_time)


def decide_entry(
    existing: EntryRecord | None,
    is_correct: bool,
) -> EntryDecision:
    """首次写入生效；重复提交读取已记录结果，不覆盖。"""

    del is_correct
    if existing is None:
        return EntryDecision.ACCEPTED
    if existing.answered_correct:
        return EntryDecision.ALREADY_ACCEPTED
    return EntryDecision.ALREADY_REJECTED


def winner_slot_sizes(
    candidate_count: int, winners_count: int, allow_repeat: bool
) -> tuple[int, ...]:
    """每次抽取时的候选池大小，用于预先获取同数量的随机数。"""

    if candidate_count <= 0 or winners_count <= 0:
        return ()
    total = winners_count if allow_repeat else min(winners_count, candidate_count)
    sizes: list[int] = []
    size = candidate_count
    for _ in range(total):
        if size <= 0:
            break
        sizes.append(size)
        if not allow_repeat:
            size -= 1
    return tuple(sizes)


def select_winners(
    candidates: Sequence[int],
    winners_count: int,
    allow_repeat: bool,
    indices: Sequence[int],
) -> list[int]:
    """按奖品数量抽取中奖者。allow_repeat 只允许用户重复，不重复奖品。"""

    unique: list[int] = []
    seen: set[int] = set()
    for user_id in candidates:
        if user_id in seen:
            continue
        seen.add(user_id)
        unique.append(int(user_id))
    sizes = winner_slot_sizes(len(unique), winners_count, allow_repeat)
    if len(indices) < len(sizes):
        raise LotteryConfigError("随机索引数量不足。")
    pool = list(unique)
    winners: list[int] = []
    for position, _ in enumerate(sizes):
        index = int(indices[position])
        if not 0 <= index < len(pool):
            raise LotteryConfigError(
                f"随机索引越界: {index}，候选数量 {len(pool)}"
            )
        winners.append(pool[index])
        if not allow_repeat:
            pool.pop(index)
    return winners


def plan_prize_assignments(
    winners: Sequence[int], prizes: Sequence[Prize]
) -> list[PrizeAssignment]:
    """每个奖品实例最多分配一次；候选不足时保留剩余奖品。"""

    assignments: list[PrizeAssignment] = []
    for index, user_id in enumerate(winners):
        if index >= len(prizes):
            break
        prize = prizes[index]
        assignments.append(
            PrizeAssignment(
                winner_user_id=int(user_id),
                prize_id=int(prize.prize_id),
                prize_text=prize.prize_text,
            )
        )
    return assignments


def aggregate_delivery_status(
    states: Sequence[DeliveryTaskState | str],
) -> DeliveryStatus:
    """按开奖交付任务聚合交付维度，不包含入口发布记录。"""

    if not states:
        return DeliveryStatus.NOT_APPLICABLE
    normalized = [DeliveryTaskState(state) for state in states]
    if any(state in DELIVERY_ACTIVE_STATES for state in normalized):
        return DeliveryStatus.PROCESSING
    sent = sum(1 for state in normalized if state is DeliveryTaskState.SENT)
    failed = sum(1 for state in normalized if state is DeliveryTaskState.FAILED)
    unknown = sum(1 for state in normalized if state is DeliveryTaskState.UNKNOWN)
    if unknown:
        return DeliveryStatus.UNKNOWN
    if failed and sent:
        return DeliveryStatus.PARTIAL_FAILURE
    if failed:
        return DeliveryStatus.FAILED
    return DeliveryStatus.SUCCESS


def compute_retry_delay(attempt: int, initial: float, maximum: float) -> float:
    if initial <= 0:
        raise ValueError("initial 必须为正数")
    if maximum < initial:
        raise ValueError("maximum 不能小于 initial")
    exponent = max(0, int(attempt) - 1)
    return min(initial * (2**exponent), maximum)


def should_retry(attempts: int, max_attempts: int, permanent: bool = False) -> bool:
    return not permanent and attempts < max_attempts


def classify_legacy_event(
    status: str,
    has_winners: bool,
    draw_time_passed: bool,
    preview_expired: bool,
) -> LegacyDisposition:
    """旧库状态映射规则。不可核实的历史事实不推断为成功。"""

    value = str(status).lower()
    if value == LotteryLifecycle.PREVIEW.value:
        return LegacyDisposition.CANCEL if preview_expired else LegacyDisposition.KEEP
    if value == LotteryLifecycle.ACTIVE.value:
        if has_winners or draw_time_passed:
            return LegacyDisposition.ISOLATE
        return LegacyDisposition.KEEP
    if value == LotteryLifecycle.FINISHED.value:
        return LegacyDisposition.KEEP
    if value == LotteryLifecycle.CANCELLED.value:
        return LegacyDisposition.KEEP
    return LegacyDisposition.ISOLATE


def split_lines(lines: Sequence[str], limit: int = 1800) -> list[str]:
    """按行累积分片；单行过长时硬切，保证正向进展。"""

    if limit <= 0:
        raise ValueError("limit 必须为正数")
    chunks: list[str] = []
    current: list[str] = []
    current_length = 0
    for raw in lines:
        line = str(raw)
        remaining = line
        while len(remaining) > limit:
            if current:
                chunks.append("\n".join(current))
                current = []
                current_length = 0
            chunks.append(remaining[:limit])
            remaining = remaining[limit:]
        if not remaining:
            continue
        extra = len(remaining) + (1 if current else 0)
        if current_length + extra > limit:
            chunks.append("\n".join(current))
            current = [remaining]
            current_length = len(remaining)
        else:
            current.append(remaining)
            current_length += extra
    if current:
        chunks.append("\n".join(current))
    return chunks


def delivery_key(
    lottery_id: int,
    delivery_type: DeliveryType | str,
    *,
    winner_id: int | None = None,
    prize_id: int | None = None,
    target_id: int | None = None,
    part_index: int = 0,
) -> str:
    """稳定业务键；重新运行不得改变分片编号或关联对象。"""

    kind = (
        delivery_type.value
        if isinstance(delivery_type, DeliveryType)
        else str(delivery_type)
    )
    owner = f"w{winner_id}p{prize_id}" if winner_id is not None else f"t{target_id}"
    return f"lottery:{lottery_id}:{kind}:{owner}:{part_index}"
