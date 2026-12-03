"""Lottery 业务 Repository。

业务 SQL 的唯一入口。事务显式 begin/commit/rollback，事务内不等待
Discord、LLM 或随机数服务；所有状态转换都通过统一的条件更新完成。
"""

from __future__ import annotations

import datetime
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

import aiomysql

from src.config import UTC_PLUS_8
from src.database import Database
from src.lottery.models import (
    DeliverySpec,
    DeliveryStatus,
    DeliveryTaskState,
    DeliveryType,
    DrawOutcome,
    EntryDecision,
    EntryRecord,
    LotteryConfig,
    LotteryConfigError,
    LotteryEvent,
    LotteryLifecycle,
    Prize,
    PrizeAssignment,
    aggregate_delivery_status,
    can_transition,
    decide_entry,
    delivery_key,
    is_entry_open,
       storage_time_to_utc8,
)

log = logging.getLogger(__name__)

DRAW_DELIVERY_TYPES = (
    DeliveryType.WINNER_DM.value,
    DeliveryType.CHANNEL_ANNOUNCEMENT.value,
    DeliveryType.CREATOR_SUMMARY.value,
)

MAX_DRAW_ENTRIES = 100_000

_EVENT_COLUMNS = (
    # 事务读取与 DTO 共用的字段集合。任何事务依赖的字段都必须在此列出，
    # 否则 DictCursor 只能取得默认值或 None。
    "lottery_id, guild_id, channel_id, creator_id, title, status, "
    "participation_mode, required_role_ids, min_join_days, winners_count, "
    "allow_repeat, random_mode, prize_hosting_enabled, draw_type, "
    "draw_duration_minutes, draw_time, preview_expires_at, question_payload, "
    "draw_outcome, delivery_status, actual_random_mode, state_version, "
    "config_version, retry_count, draw_attempt, next_retry_at, error_code, "
    "error_stage, error_message, published_at, draw_started_at, "
    "draw_committed_at, finished_at, claim_token, claim_version, data_origin"
)

LEGACY_ORIGIN = "legacy"


def row_is_legacy(row: Mapping[str, Any]) -> bool:
    return str(row.get("data_origin") or "native") == LEGACY_ORIGIN


def persist_event_time(
    value: datetime.datetime | None, legacy: bool
) -> datetime.datetime | None:
    """按记录来源写入 event 时间列。

    native 与调度时间统一写 UTC naive；legacy 记录仍写 UTC+8 naive，
    直到真实旧库时区完成人工审计。读取时由 storage_time_to_utc8 解释。
    """

    if value is None:
        return None
    if not legacy:
        return persist_time(value)
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC_PLUS_8).replace(tzinfo=None)


def stored_event_time(
    row: Mapping[str, Any], column: str
) -> datetime.datetime | None:
    value = row.get(column)
    if not isinstance(value, datetime.datetime):
        return None
    return storage_time_to_utc8(value, row_is_legacy(row))


def schedule_time_sql(column: str) -> str:
    """生成统一到 UTC 的调度比较表达式。"""

    return (
        f"(CASE WHEN data_origin = '{LEGACY_ORIGIN}' THEN "
        f"DATE_SUB({column}, INTERVAL 8 HOUR) ELSE {column} END)"
    )


class LotteryConflict(LotteryConfigError):
    """并发操作冲突或业务前置条件已被其他事务改变。"""


class LotteryNotFound(LotteryConfigError):
    """抽奖记录不存在。"""


@dataclass(frozen=True)
class PublishIntent:
    lottery_id: int
    previous: LotteryLifecycle
    draw_time: datetime.datetime
    config_version: int
    dedupe_key: str
    entry_index: int


@dataclass(frozen=True)
class DrawInputs:
    event: LotteryEvent
    prizes: tuple[Prize, ...]
    entries: tuple[EntryRecord, ...]


@dataclass(frozen=True)
class DrawFacts:
    """开奖结果在数据库中的事实，用于区分可重试失败与已提交结果。"""

    lifecycle: LotteryLifecycle
    outcome: DrawOutcome
    winners: tuple[int, ...]
    delivery_count: int

    @property
    def committed(self) -> bool:
        return self.lifecycle in {
            LotteryLifecycle.DRAWN,
            LotteryLifecycle.DELIVERING,
            LotteryLifecycle.FINISHED,
        }


@dataclass(frozen=True)
class DeliveryTask:
    delivery_id: int
    lottery_id: int
    delivery_type: DeliveryType
    dedupe_key: str
    target_id: int
    part_index: int
    winner_id: int | None
    prize_id: int | None
    attempts: int
    claim_token: str = ""
    content: str | None = None


@dataclass(frozen=True)
class DeliveryCounts:
    total: int = 0
    sent: int = 0
    failed: int = 0
    unknown: int = 0
    skipped: int = 0
    active: int = 0

    @property
    def states(self) -> tuple[DeliveryTaskState, ...]:
        values: list[DeliveryTaskState] = []
        values.extend([DeliveryTaskState.SENT] * self.sent)
        values.extend([DeliveryTaskState.FAILED] * self.failed)
        values.extend([DeliveryTaskState.UNKNOWN] * self.unknown)
        values.extend([DeliveryTaskState.SKIPPED] * self.skipped)
        values.extend([DeliveryTaskState.PENDING] * self.active)
        return tuple(values)


@dataclass(frozen=True)
class WinnerRecord:
    user_id: int
    prize_id: int
    prize_text: str


@dataclass(frozen=True)
class HistoryRecord:
    event_type: str
    previous_state: str | None
    current_state: str | None
    reason: str | None
    actor_type: str
    created_at: datetime.datetime | None


def persist_time(value: datetime.datetime | None) -> datetime.datetime | None:
    """统一以 UTC naive 写入 DATETIME。"""

    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(datetime.timezone.utc).replace(tzinfo=None)


def locked_time(
    now: datetime.datetime, clock: Callable[[], datetime.datetime] | None
) -> datetime.datetime:
    """取得行锁后重新取时；未注入时钟时保留调用方时间。"""

    value = clock() if clock is not None else now
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC_PLUS_8)
    return value.astimezone(UTC_PLUS_8)


class LotteryRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    # ------------------------------------------------------------------
    # 基础读写
    # ------------------------------------------------------------------
    async def get_event(self, lottery_id: int) -> LotteryEvent | None:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._event_row(cursor, lottery_id)
        return LotteryEvent.from_row(row) if row else None

    async def list_prizes(self, lottery_id: int) -> list[Prize]:
        async with self.database.transaction(dict_cursor=True) as cursor:
            await cursor.execute(
                "SELECT prize_id, prize_text FROM lottery_prizes "
                "WHERE lottery_id = %s ORDER BY prize_id",
                (lottery_id,),
            )
            rows = await cursor.fetchall()
        return [Prize(int(row["prize_id"]), str(row["prize_text"])) for row in rows]

    async def count_prizes(self, lottery_id: int) -> int:
        async with self.database.transaction() as cursor:
            await cursor.execute(
                "SELECT COUNT(*) FROM lottery_prizes WHERE lottery_id = %s",
                (lottery_id,),
            )
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def count_preview_queue(self) -> int:
        async with self.database.transaction() as cursor:
            await cursor.execute("SELECT COUNT(*) FROM lottery_preview_queue")
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def get_preview_by_creator(
        self, creator_id: int
    ) -> Mapping[str, Any] | None:
        async with self.database.transaction(dict_cursor=True) as cursor:
            await cursor.execute(
                "SELECT * FROM lottery_preview_queue WHERE creator_id = %s",
                (creator_id,),
            )
            return await cursor.fetchone()

    async def get_entry(self, lottery_id: int, user_id: int) -> EntryRecord | None:
        async with self.database.transaction(dict_cursor=True) as cursor:
            await cursor.execute(
                "SELECT user_id, answered_correct FROM lottery_entries "
                "WHERE lottery_id = %s AND user_id = %s",
                (lottery_id, user_id),
            )
            row = await cursor.fetchone()
        return self._entry(row) if row else None

    async def count_entries(self, lottery_id: int) -> int:
        async with self.database.transaction() as cursor:
            await cursor.execute(
                "SELECT COUNT(*) FROM lottery_entries WHERE lottery_id = %s",
                (lottery_id,),
            )
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def count_eligible_entries(self, lottery_id: int) -> int:
        async with self.database.transaction() as cursor:
            await cursor.execute(
                "SELECT COUNT(*) FROM lottery_entries "
                "WHERE lottery_id = %s AND answered_correct = TRUE",
                (lottery_id,),
            )
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------------
    # 创建与预览编辑
    # ------------------------------------------------------------------
    async def create_lottery(
        self,
        event: LotteryEvent,
        prizes: Sequence[str],
        actor_id: int,
    ) -> None:
        if event.lifecycle is not LotteryLifecycle.PREVIEW:
            raise LotteryConflict("新抽奖必须从预览状态创建。")
        async with self.database.transaction() as cursor:
            await cursor.execute(
                "SELECT lottery_id FROM lottery_preview_queue "
                "WHERE creator_id = %s FOR UPDATE",
                (event.creator_id,),
            )
            if await cursor.fetchone():
                raise LotteryConflict("你已有一个抽奖预览在配置中。")
            try:
                await cursor.execute(
                    """
                    INSERT INTO lottery_events (
                        lottery_id, guild_id, channel_id, creator_id, title,
                        status, participation_mode, required_role_ids,
                        min_join_days, winners_count, allow_repeat, random_mode,
                        prize_hosting_enabled, draw_type, draw_duration_minutes,
                        draw_time, preview_expires_at, question_payload,
                        draw_outcome, delivery_status, state_version, data_origin
                    ) VALUES (
                        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s
                    )
                    """,
                    (
                        event.lottery_id,
                        event.guild_id,
                        event.channel_id,
                        event.creator_id,
                        event.title,
                        event.lifecycle.value,
                        event.participation_mode.value,
                        json.dumps(list(event.required_role_ids)),
                        event.min_join_days,
                        event.winners_count,
                        event.allow_repeat,
                        event.random_mode.value,
                        event.prize_hosting_enabled,
                        event.draw_type.value,
                        event.draw_duration_minutes,
                        persist_time(event.draw_time),
                        persist_time(event.preview_expires_at),
                        (
                            json.dumps(dict(event.question_payload))
                            if event.question_payload
                            else None
                        ),
                        DrawOutcome.PENDING.value,
                        DeliveryStatus.NOT_APPLICABLE.value,
                        1,
                        "native",
                    ),
                )
                for prize_text in prizes:
                    await cursor.execute(
                        "INSERT INTO lottery_prizes (lottery_id, prize_text) "
                        "VALUES (%s, %s)",
                        (event.lottery_id, prize_text),
                    )
                await cursor.execute(
                    "INSERT INTO lottery_preview_queue (creator_id, lottery_id) "
                    "VALUES (%s, %s)",
                    (event.creator_id, event.lottery_id),
                )
            except aiomysql.IntegrityError as exc:
                raise LotteryConflict("你已有一个抽奖预览在配置中。") from exc
            await self._history(
                cursor,
                event.lottery_id,
                "created",
                None,
                LotteryLifecycle.PREVIEW.value,
                "创建抽奖预览",
                actor_id=actor_id,
            )

    async def update_preview_config(
        self,
        lottery_id: int,
        creator_id: int,
        config: LotteryConfig,
        prize_hosting_enabled: bool,
        *,
        now: datetime.datetime,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            self._require_creator(row, creator_id)
            self._require_lifecycle(row, LotteryLifecycle.PREVIEW, "只有预览状态可修改。")
            locked = locked_time(now, clock)
            self._require_preview_not_expired(row, locked)
            legacy = row_is_legacy(row)
            await cursor.execute(
                """
                UPDATE lottery_events
                SET title = %s,
                    required_role_ids = %s,
                    min_join_days = %s,
                    winners_count = %s,
                    allow_repeat = %s,
                    random_mode = %s,
                    prize_hosting_enabled = %s,
                    draw_type = %s,
                    draw_duration_minutes = %s,
                    draw_time = %s,
                    config_version = config_version + 1,
                    state_version = state_version + 1
                WHERE lottery_id = %s
                """,
                (
                    config.title,
                    json.dumps(list(config.required_role_ids)),
                    config.min_join_days,
                    config.winners_count,
                    config.allow_repeat,
                    config.random_mode.value,
                    prize_hosting_enabled,
                    config.draw_type.value,
                    config.draw_duration_minutes,
                    persist_event_time(config.draw_time, legacy),
                    lottery_id,
                ),
            )
            await self._history(
                cursor,
                lottery_id,
                "config_updated",
                LotteryLifecycle.PREVIEW.value,
                LotteryLifecycle.PREVIEW.value,
                "修改抽奖配置",
                actor_id=creator_id,
            )

    async def add_prizes(
        self,
        lottery_id: int,
        creator_id: int,
        prize_texts: Sequence[str],
        *,
        now: datetime.datetime,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> int:
        if not prize_texts:
            raise LotteryConflict("没有需要添加的奖品。")
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            self._require_creator(row, creator_id)
            self._require_lifecycle(row, LotteryLifecycle.PREVIEW, "只有预览状态可修改奖品。")
            self._require_preview_not_expired(row, locked_time(now, clock))
            await cursor.execute(
                "SELECT COUNT(*) AS prize_count FROM lottery_prizes "
                "WHERE lottery_id = %s",
                (lottery_id,),
            )
            count_row = await cursor.fetchone()
            current = int(count_row["prize_count"]) if count_row else 0
            if current + len(prize_texts) > 100:
                raise LotteryConflict("单次抽奖奖品总数不能超过 100。")
            for prize_text in prize_texts:
                await cursor.execute(
                    "INSERT INTO lottery_prizes (lottery_id, prize_text) "
                    "VALUES (%s, %s)",
                    (lottery_id, prize_text),
                )
            await self._history(
                cursor,
                lottery_id,
                "prizes_added",
                LotteryLifecycle.PREVIEW.value,
                LotteryLifecycle.PREVIEW.value,
                f"添加 {len(prize_texts)} 个奖品",
                actor_id=creator_id,
            )
        return len(prize_texts)

    async def delete_prizes(
        self,
        lottery_id: int,
        creator_id: int,
        prize_ids: Sequence[int],
        *,
        now: datetime.datetime,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> int:
        if not prize_ids:
            raise LotteryConflict("没有需要删除的奖品。")
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            self._require_creator(row, creator_id)
            self._require_lifecycle(row, LotteryLifecycle.PREVIEW, "只有预览状态可修改奖品。")
            self._require_preview_not_expired(row, locked_time(now, clock))
            placeholders = ",".join(["%s"] * len(prize_ids))
            await cursor.execute(
                f"DELETE FROM lottery_prizes WHERE lottery_id = %s "
                f"AND prize_id IN ({placeholders})",
                (lottery_id, *prize_ids),
            )
            deleted = int(cursor.rowcount or 0)
            if deleted:
                await self._history(
                    cursor,
                    lottery_id,
                    "prizes_deleted",
                    LotteryLifecycle.PREVIEW.value,
                    LotteryLifecycle.PREVIEW.value,
                    f"删除 {deleted} 个奖品",
                    actor_id=creator_id,
                )
        return deleted

    async def cancel_preview(
        self, lottery_id: int, creator_id: int, reason: str
    ) -> None:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            self._require_creator(row, creator_id)
            self._require_lifecycle(row, LotteryLifecycle.PREVIEW, "只有预览状态可关闭。")
            await self._set_lifecycle(
                cursor,
                lottery_id,
                LotteryLifecycle.PREVIEW,
                LotteryLifecycle.CANCELLED,
                "preview_cancelled",
                reason,
                actor_id=creator_id,
            )
            await cursor.execute(
                "DELETE FROM lottery_preview_queue "
                "WHERE creator_id = %s AND lottery_id = %s",
                (creator_id, lottery_id),
            )

    async def list_expired_preview_ids(
        self, now: datetime.datetime, limit: int
    ) -> list[tuple[int, int]]:
        async with self.database.transaction() as cursor:
            expression = schedule_time_sql("preview_expires_at")
            await cursor.execute(
                f"""
                SELECT lottery_id, creator_id FROM lottery_events
                WHERE status = %s AND {expression} <= %s
                ORDER BY {expression} LIMIT %s
                """,
                (LotteryLifecycle.PREVIEW.value, persist_time(now), limit),
            )
            rows = await cursor.fetchall()
        return [(int(row[0]), int(row[1])) for row in rows]

    async def expire_preview(
        self, lottery_id: int, now: datetime.datetime
    ) -> bool:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._event_row(cursor, lottery_id, lock=True)
            if row is None:
                return False
            if str(row["status"]) != LotteryLifecycle.PREVIEW.value:
                return False
            expires = stored_event_time(row, "preview_expires_at")
            if expires is None or expires > now:
                return False
            creator_id = int(row["creator_id"])
            await self._set_lifecycle(
                cursor,
                lottery_id,
                LotteryLifecycle.PREVIEW,
                LotteryLifecycle.CANCELLED,
                "preview_expired",
                "预览已到期",
            )
            await cursor.execute(
                "DELETE FROM lottery_preview_queue "
                "WHERE creator_id = %s AND lottery_id = %s",
                (creator_id, lottery_id),
            )
        return True



    # ------------------------------------------------------------------
    # 发布参与入口
    # ------------------------------------------------------------------
    async def begin_publish(
        self,
        lottery_id: int,
        creator_id: int,
        expected_config_version: int | None,
        now: datetime.datetime,
        *,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> PublishIntent:
        """在事务内重新校验发布条件并写入发布意图。

        奖品数量、配置版本、预览有效期和开奖时间都以取得 event 行锁后的
        当前时间与事务读取的记录为准，避免使用事务外的陈旧快照。
        """

        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            self._require_creator(row, creator_id)
            locked = locked_time(now, clock)
            current = LotteryLifecycle(str(row["status"]))
            if current not in {LotteryLifecycle.PREVIEW, LotteryLifecycle.ACTIVE}:
                raise LotteryConflict("当前抽奖无法发布参与入口。")
            config_version = int(row.get("config_version") or 1)
            if (
                expected_config_version is not None
                and config_version != expected_config_version
            ):
                raise LotteryConflict("抽奖配置已变更，请重新确认后发布。")
            await cursor.execute(
                "SELECT COUNT(*) AS prize_count FROM lottery_prizes "
                "WHERE lottery_id = %s",
                (lottery_id,),
            )
            prize_row = await cursor.fetchone()
            prize_count = int(prize_row["prize_count"]) if prize_row else 0
            if prize_count < int(row["winners_count"]):
                raise LotteryConflict("奖品数量必须大于或等于中奖人数。")
            if current is LotteryLifecycle.PREVIEW:
                expires = stored_event_time(row, "preview_expires_at")
                if expires is None or expires <= locked:
                    raise LotteryConflict("预览已过期，请重新创建抽奖。")
                draw_type = str(row.get("draw_type") or "fixed")
                if draw_type == "duration":
                    duration = row.get("draw_duration_minutes")
                    if duration is None or int(duration) <= 0:
                        raise LotteryConflict("相对开奖时长配置缺失。")
                    draw_time = locked + datetime.timedelta(minutes=int(duration))
                else:
                    draw_time = stored_event_time(row, "draw_time")
                    if draw_time is None or draw_time <= locked:
                        raise LotteryConflict("固定开奖时间已早于当前时间。")
                await self._set_lifecycle(
                    cursor,
                    lottery_id,
                    LotteryLifecycle.PREVIEW,
                    LotteryLifecycle.PUBLISHING,
                    "publish_requested",
                    "请求发布参与入口",
                    actor_id=creator_id,
                )
                await cursor.execute(
                    "UPDATE lottery_events SET draw_time = %s, "
                    "published_at = %s WHERE lottery_id = %s",
                    (
                        persist_event_time(draw_time, row_is_legacy(row)),
                        persist_time(locked),
                        lottery_id,
                    ),
                )
            else:
                draw_time = stored_event_time(row, "draw_time")
                if draw_time is None or draw_time <= locked:
                    raise LotteryConflict("开奖时间已过，无法新增参与入口。")
            await cursor.execute(
                """
                SELECT COALESCE(MAX(part_index), -1) + 1 AS next_index,
                       COALESCE(SUM(status IN (%s, %s, %s)), 0) AS active_count
                FROM lottery_deliveries
                WHERE lottery_id = %s AND delivery_type = %s
                """,
                (
                    DeliveryTaskState.PENDING.value,
                    DeliveryTaskState.SENDING.value,
                    DeliveryTaskState.RETRY_WAIT.value,
                    lottery_id,
                    DeliveryType.ENTRY_PUBLICATION.value,
                ),
            )
            index_row = await cursor.fetchone()
            active_count = int((index_row or {}).get("active_count") or 0)
            if active_count > 0:
                raise LotteryConflict(
                    "上一次参与入口发布尚未确认，请核实频道后重试。"
                )
            entry_index = int((index_row or {}).get("next_index") or 0)
            key = delivery_key(
                lottery_id,
                DeliveryType.ENTRY_PUBLICATION,
                target_id=int(row["channel_id"]),
                part_index=entry_index,
            )
            await cursor.execute(
                """
                INSERT INTO lottery_deliveries (
                    lottery_id, delivery_type, dedupe_key, target_id,
                    part_index, winner_id, prize_id, status, attempts
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,0)
                """,
                (
                    lottery_id,
                    DeliveryType.ENTRY_PUBLICATION.value,
                    key,
                    int(row["channel_id"]),
                    entry_index,
                    None,
                    None,
                    DeliveryTaskState.PENDING.value,
                ),
            )
        return PublishIntent(
            lottery_id=lottery_id,
            previous=current,
            draw_time=draw_time,
            config_version=config_version,
            dedupe_key=key,
            entry_index=entry_index,
        )

    async def confirm_publish(
        self,
        lottery_id: int,
        dedupe_key: str,
        message_id: int,
        now: datetime.datetime,
    ) -> LotteryLifecycle:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            await cursor.execute(
                "SELECT * FROM lottery_deliveries WHERE dedupe_key = %s FOR UPDATE",
                (dedupe_key,),
            )
            delivery = await cursor.fetchone()
            if delivery is None:
                raise LotteryNotFound("发布记录不存在。")
            if str(delivery["status"]) == DeliveryTaskState.SENT.value:
                return LotteryLifecycle(str(row["status"]))
            if str(delivery["status"]) not in {
                DeliveryTaskState.PENDING.value,
                DeliveryTaskState.SENDING.value,
            }:
                raise LotteryConflict("发布记录已结束，无法确认。")
            current = LotteryLifecycle(str(row["status"]))
            if current is LotteryLifecycle.PUBLISHING:
                await self._set_lifecycle(
                    cursor,
                    lottery_id,
                    LotteryLifecycle.PUBLISHING,
                    LotteryLifecycle.ACTIVE,
                    "published",
                    "参与入口已发布",
                )
                await cursor.execute(
                    "UPDATE lottery_events SET published_at = %s WHERE lottery_id = %s",
                    (persist_time(now), lottery_id),
                )
                await cursor.execute(
                    "DELETE FROM lottery_preview_queue "
                   "WHERE lottery_id = %s AND creator_id = %s",
                    (lottery_id, int(row["creator_id"])),
                )
            elif current is not LotteryLifecycle.ACTIVE:
                raise LotteryConflict("当前抽奖状态无法确认发布。")
            await cursor.execute(
                """
                UPDATE lottery_deliveries
                SET status = %s, sent_at = %s, discord_message_id = %s,
                    error_code = NULL, error_message = NULL, next_retry_at = NULL
                WHERE dedupe_key = %s
                """,
                (
                    DeliveryTaskState.SENT.value,
                    persist_time(now),
                    message_id,
                    dedupe_key,
                ),
            )
        return LotteryLifecycle.ACTIVE

    async def abort_publish(
        self,
        lottery_id: int,
        dedupe_key: str,
        error_code: str,
        uncertain: bool,
        detail: str,
    ) -> LotteryLifecycle:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            await cursor.execute(
                "SELECT * FROM lottery_deliveries WHERE dedupe_key = %s FOR UPDATE",
                (dedupe_key,),
            )
            delivery = await cursor.fetchone()
            if delivery is not None and str(delivery["status"]) == (
                DeliveryTaskState.SENT.value
            ):
                return LotteryLifecycle(str(row["status"]))
            current = LotteryLifecycle(str(row["status"]))
            delivery_state = (
                DeliveryTaskState.UNKNOWN
                if uncertain
                else DeliveryTaskState.FAILED
            )
            if delivery is not None:
                await cursor.execute(
                    """
                    UPDATE lottery_deliveries
                    SET status = %s, error_code = %s, error_message = %s
                    WHERE dedupe_key = %s
                    """,
                    (delivery_state.value, error_code, detail[:500], dedupe_key),
                )
            if current is LotteryLifecycle.PUBLISHING:
                if uncertain:
                    await self._set_lifecycle(
                        cursor,
                        lottery_id,
                        LotteryLifecycle.PUBLISHING,
                        LotteryLifecycle.ERROR,
                        "publish_uncertain",
                        detail[:200],
                        error_code=error_code,
                        error_stage="publish",
                    )
                    return LotteryLifecycle.ERROR
                await self._set_lifecycle(
                    cursor,
                    lottery_id,
                    LotteryLifecycle.PUBLISHING,
                    LotteryLifecycle.PREVIEW,
                    "publish_failed",
                    detail[:200],
                )
                return LotteryLifecycle.PREVIEW
        return current

    async def list_stale_publishing_ids(
        self,
        now: datetime.datetime,
        stale_seconds: float,
        limit: int,
    ) -> list[int]:
        threshold = persist_time(now)
        if threshold is None:
            return []
        threshold = threshold - datetime.timedelta(seconds=stale_seconds)
        async with self.database.transaction() as cursor:
            await cursor.execute(
                """
                SELECT lottery_id FROM lottery_events
                WHERE status = %s AND published_at IS NOT NULL
                  AND published_at <= %s
                ORDER BY published_at LIMIT %s
                """,
                (LotteryLifecycle.PUBLISHING.value, threshold, limit),
            )
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    # ------------------------------------------------------------------
    # 参与
    # ------------------------------------------------------------------
    async def try_enter(
        self,
        lottery_id: int,
        user_id: int,
        answered_correct: bool,
        now: datetime.datetime,
        guild_id: int | None,
        channel_id: int | None,
        *,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> tuple[EntryDecision, EntryRecord | None]:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            if guild_id is not None and int(row["guild_id"]) != guild_id:
                raise LotteryConflict("抽奖不属于当前服务器。")
            if channel_id is not None and int(row["channel_id"]) != channel_id:
                raise LotteryConflict("参与入口与抽奖频道不一致。")
            event = LotteryEvent.from_row(row)
            # 取得 event 行锁后重新读取当前时间，避免使用等待连接或锁之前
            # 捕获的时间快照接受已过截止时间的参与。
            locked_now = clock() if clock is not None else now
            if not is_entry_open(event.lifecycle, event.draw_time, locked_now):
                raise LotteryConflict("抽奖未在进行中或已截止。")
            try:
                await cursor.execute(
                    """
                    INSERT INTO lottery_entries (lottery_id, user_id, answered_correct)
                    VALUES (%s, %s, %s)
                    """,
                    (lottery_id, user_id, answered_correct),
                )
            except aiomysql.IntegrityError:
                await cursor.execute(
                    "SELECT user_id, answered_correct FROM lottery_entries "
                    "WHERE lottery_id = %s AND user_id = %s",
                    (lottery_id, user_id),
                )
                existing_row = await cursor.fetchone()
                existing = self._entry(existing_row) if existing_row else None
                return decide_entry(existing, answered_correct), existing
        return EntryDecision.ACCEPTED, EntryRecord(user_id, answered_correct)

    # ------------------------------------------------------------------
    # 开奖认领与原子提交
    # ------------------------------------------------------------------
    async def claim_draw(
        self,
        lottery_id: int,
        now: datetime.datetime,
        token: str,
        max_attempts: int | None = None,
    ) -> bool:
        now_value = persist_time(now)
        if now_value is None:
            return False
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._event_row(cursor, lottery_id, lock=True)
            if row is None:
                return False
            event = LotteryEvent.from_row(row)
            current = event.lifecycle
            if current is LotteryLifecycle.ACTIVE:
                if event.draw_time_utc8 > now.astimezone(UTC_PLUS_8):
                    return False
                await self._set_lifecycle(
                    cursor,
                    lottery_id,
                    LotteryLifecycle.ACTIVE,
                    LotteryLifecycle.DRAWING,
                    "draw_claimed",
                    "取得开奖执行权",
                )
                await cursor.execute(
                    """
                    UPDATE lottery_events
                    SET draw_started_at = %s, claim_token = %s,
                        claim_version = claim_version + 1, retry_count = 0,
                        draw_attempt = 1,
                        next_retry_at = NULL, error_code = NULL,
                        error_stage = NULL, error_message = NULL
                    WHERE lottery_id = %s
                    """,
                    (now_value, token, lottery_id),
                )
                return True
            elif current is LotteryLifecycle.DRAWING:
                next_retry = row.get("next_retry_at")
                if isinstance(next_retry, datetime.datetime) and next_retry > now_value:
                    return False
                # 进程中断或失败状态写入失败后再次认领，也必须消耗有限尝试预算。
                attempts = max(
                    int(row.get("draw_attempt") or 0),
                    int(row.get("retry_count") or 0),
                ) + 1
                if max_attempts is not None and attempts > max_attempts:
                    await self._set_lifecycle(
                        cursor,
                        lottery_id,
                        LotteryLifecycle.DRAWING,
                        LotteryLifecycle.ERROR,
                        "draw_attempts_exhausted",
                        "开奖尝试预算已耗尽",
                        error_code="draw_attempts_exhausted",
                        error_stage="draw",
                    )
                    await cursor.execute(
                        """
                        UPDATE lottery_events
                        SET retry_count = %s, draw_attempt = %s,
                            next_retry_at = NULL, claim_token = NULL,
                            draw_outcome = %s
                        WHERE lottery_id = %s
                        """,
                        (
                            attempts,
                            attempts,
                            DrawOutcome.FAILED.value,
                            lottery_id,
                        ),
                    )
                    return False
                await cursor.execute(
                    """
                    UPDATE lottery_events
                    SET claim_token = %s, claim_version = claim_version + 1,
                        draw_attempt = %s,
                        next_retry_at = NULL, state_version = state_version + 1
                    WHERE lottery_id = %s
                    """,
                    (token, attempts, lottery_id),
                )
                await self._history(
                    cursor,
                    lottery_id,
                    "draw_reclaimed",
                    LotteryLifecycle.DRAWING.value,
                    LotteryLifecycle.DRAWING.value,
                    f"重新取得开奖执行权 attempt={attempts}",
                )
                return True
        return False

    async def load_draw_inputs(self, lottery_id: int) -> DrawInputs:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id)
            await cursor.execute(
                "SELECT prize_id, prize_text FROM lottery_prizes "
                "WHERE lottery_id = %s ORDER BY prize_id",
                (lottery_id,),
            )
            prize_rows = await cursor.fetchall()
            await cursor.execute(
                """
                SELECT user_id, answered_correct FROM lottery_entries
                WHERE lottery_id = %s AND answered_correct = TRUE
                ORDER BY entry_id LIMIT %s
                """,
                (lottery_id, MAX_DRAW_ENTRIES + 1),
            )
            entry_rows = await cursor.fetchall()
        if len(entry_rows) > MAX_DRAW_ENTRIES:
            raise LotteryConflict("参与人数超过单场开奖可处理上限。")
        return DrawInputs(
            event=LotteryEvent.from_row(row),
            prizes=tuple(
                Prize(int(item["prize_id"]), str(item["prize_text"]))
                for item in prize_rows
            ),
            entries=tuple(self._entry(item) for item in entry_rows),
        )

    async def load_draw_facts(self, lottery_id: int) -> DrawFacts:
        """读取数据库中已持久化的开奖事实，不重新计算或分配。"""

        placeholders = ",".join(["%s"] * len(DRAW_DELIVERY_TYPES))
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id)
            await cursor.execute(
                "SELECT user_id FROM lottery_winners WHERE lottery_id = %s "
                "ORDER BY winner_id",
                (lottery_id,),
            )
            winner_rows = await cursor.fetchall()
            await cursor.execute(
                f"SELECT COUNT(*) AS delivery_count FROM lottery_deliveries "
                f"WHERE lottery_id = %s AND delivery_type IN ({placeholders})",
                (lottery_id, *DRAW_DELIVERY_TYPES),
            )
            delivery_row = await cursor.fetchone()
        return DrawFacts(
            lifecycle=LotteryLifecycle(str(row["status"])),
            outcome=DrawOutcome(
                str(row.get("draw_outcome") or DrawOutcome.PENDING.value)
            ),
            winners=tuple(int(item["user_id"]) for item in winner_rows),
            delivery_count=(
                int(delivery_row["delivery_count"]) if delivery_row else 0
            ),
        )

    async def commit_draw(
        self,
        lottery_id: int,
        token: str,
        assignments: Sequence[PrizeAssignment],
        outcome: DrawOutcome,
        actual_random_mode: str,
        specs: Sequence[DeliverySpec],
        now: datetime.datetime,
    ) -> bool:
        """在同一事务提交中奖记录、交付计划与开奖结果。

        交付阶段只处理这里已经写入的稳定计划，不再重新分配奖品。
        """

        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            current = LotteryLifecycle(str(row["status"]))
            if current is LotteryLifecycle.DRAWN:
                return False
            if current is not LotteryLifecycle.DRAWING:
                raise LotteryConflict("抽奖不在可提交的开奖状态。")
            if str(row.get("claim_token") or "") != token:
                raise LotteryConflict("开奖执行权已失效。")
            await cursor.execute(
                "SELECT COUNT(*) AS winner_count FROM lottery_winners "
                "WHERE lottery_id = %s",
                (lottery_id,),
            )
            winner_row = await cursor.fetchone()
            if winner_row and int(winner_row["winner_count"]) > 0:
                return False
            prize_ids = [item.prize_id for item in assignments]
            if len(set(prize_ids)) != len(prize_ids):
                raise LotteryConflict("奖品分配存在重复实例。")
            if outcome is DrawOutcome.SUCCESS and not assignments:
                raise LotteryConflict("开奖成功但缺少中奖分配。")
            if assignments:
                prize_ids = sorted({item.prize_id for item in assignments})
                placeholders = ",".join(["%s"] * len(prize_ids))
                await cursor.execute(
                    f"SELECT COUNT(*) AS prize_count FROM lottery_prizes "
                    f"WHERE lottery_id = %s AND prize_id IN ({placeholders})",
                    (lottery_id, *prize_ids),
                )
                prize_row = await cursor.fetchone()
                if not prize_row or int(prize_row["prize_count"]) != len(prize_ids):
                    raise LotteryConflict("奖品分配与抽奖记录不一致。")
                for item in assignments:
                    await cursor.execute(
                        """
                        INSERT INTO lottery_winners (lottery_id, user_id, prize_id)
                        VALUES (%s, %s, %s)
                        """,
                        (lottery_id, item.winner_user_id, item.prize_id),
                    )
            inserted = 0
            for spec in specs:
                await cursor.execute(
                    """
                    INSERT IGNORE INTO lottery_deliveries (
                        lottery_id, delivery_type, dedupe_key, target_id,
                        part_index, winner_id, prize_id, content, status, attempts
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,0)
                    """,
                    (
                        lottery_id,
                        spec.delivery_type.value,
                        spec.dedupe_key,
                        spec.target_id,
                        spec.part_index,
                        spec.winner_id,
                        spec.prize_id,
                        spec.content,
                        DeliveryTaskState.PENDING.value,
                    ),
                )
                inserted += int(cursor.rowcount or 0)
            if inserted != len(specs):
                raise LotteryConflict("交付计划与既有记录冲突。")
            await self._set_lifecycle(
                cursor,
                lottery_id,
                LotteryLifecycle.DRAWING,
                LotteryLifecycle.DRAWN,
                "draw_committed",
                f"开奖结果已提交 outcome={outcome.value}",
            )
            delivery_status = (
                DeliveryStatus.PROCESSING if specs else DeliveryStatus.NOT_APPLICABLE
            )
            await cursor.execute(
                """
                UPDATE lottery_events
                SET draw_outcome = %s, actual_random_mode = %s,
                    draw_committed_at = %s, delivery_status = %s,
                    claim_token = NULL, next_retry_at = NULL,
                    error_code = NULL, error_stage = NULL, error_message = NULL
                WHERE lottery_id = %s
                """,
                (
                    outcome.value,
                    actual_random_mode,
                    persist_time(now),
                    delivery_status.value,
                    lottery_id,
                ),
            )
        return True

    async def fail_draw(
        self,
        lottery_id: int,
        token: str,
        error_code: str,
        error_stage: str,
        detail: str,
        permanent: bool,
        now: datetime.datetime,
        max_attempts: int,
        retry_delay: float,
    ) -> tuple[bool, int]:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._event_row(cursor, lottery_id, lock=True)
            if row is None:
                return False, 0
            if str(row["status"]) != LotteryLifecycle.DRAWING.value:
                return False, int(row.get("retry_count") or 0)
            if str(row.get("claim_token") or "") != token:
                return False, int(row.get("retry_count") or 0)
            attempts = max(
                int(row.get("draw_attempt") or 0),
                int(row.get("retry_count") or 0) + 1,
            )
            if permanent or attempts >= max_attempts:
                await self._set_lifecycle(
                    cursor,
                    lottery_id,
                    LotteryLifecycle.DRAWING,
                    LotteryLifecycle.ERROR,
                    "draw_failed",
                    detail[:200],
                    error_code=error_code,
                    error_stage=error_stage,
                )
                await cursor.execute(
                    """
                    UPDATE lottery_events
                    SET retry_count = %s, draw_attempt = %s,
                        next_retry_at = NULL,
                        claim_token = NULL, error_code = %s,
                        error_stage = %s, error_message = %s,
                        draw_outcome = %s
                    WHERE lottery_id = %s
                    """,
                    (
                        attempts,
                        attempts,
                        error_code,
                        error_stage,
                        detail[:500],
                        DrawOutcome.FAILED.value,
                        lottery_id,
                    ),
                )
                return False, attempts
            next_retry = persist_time(now)
            if next_retry is None:
                return False, attempts
            next_retry = next_retry + datetime.timedelta(seconds=retry_delay)
            await cursor.execute(
                """
                UPDATE lottery_events
                SET retry_count = %s, draw_attempt = %s,
                    next_retry_at = %s, claim_token = NULL,
                    error_code = %s, error_stage = %s, error_message = %s
                WHERE lottery_id = %s
                """,
                (
                    attempts,
                    attempts,
                    next_retry,
                    error_code,
                    error_stage,
                    detail[:500],
                    lottery_id,
                ),
            )
            await self._history(
                cursor,
                lottery_id,
                "draw_retry_scheduled",
                LotteryLifecycle.DRAWING.value,
                LotteryLifecycle.DRAWING.value,
                f"开奖失败准备重试 attempt={attempts}",
            )
        return True, attempts

    async def list_due_draw_ids(
        self, now: datetime.datetime, limit: int
    ) -> list[int]:
        now_value = persist_time(now)
        if now_value is None:
            return []
        async with self.database.transaction() as cursor:
            expression = schedule_time_sql("draw_time")
            await cursor.execute(
                f"""
                SELECT lottery_id FROM lottery_events
                WHERE status = %s AND {expression} <= %s
                ORDER BY {expression} LIMIT %s
                """,
                (LotteryLifecycle.ACTIVE.value, now_value, limit),
            )
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def list_retry_draw_ids(
        self, now: datetime.datetime, limit: int
    ) -> list[int]:
        now_value = persist_time(now)
        if now_value is None:
            return []
        async with self.database.transaction() as cursor:
            expression = schedule_time_sql("draw_time")
            await cursor.execute(
                f"""
                SELECT lottery_id FROM lottery_events
                WHERE status = %s
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                ORDER BY COALESCE(next_retry_at, draw_started_at, {expression})
                LIMIT %s
                """,
                (LotteryLifecycle.DRAWING.value, now_value, limit),
            )
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]



    # ------------------------------------------------------------------
    # 持久化交付
    # ------------------------------------------------------------------
    async def begin_delivery(
        self,
        lottery_id: int,
        specs: Sequence[DeliverySpec] | None = None,
    ) -> bool:
        """开始已提交的交付计划；重复扫描不重复初始化。

        specs 参数仅为调用兼容保留，交付阶段不得用它插入或扩展记录。
        """

        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            current = LotteryLifecycle(str(row["status"]))
            if current not in {
                LotteryLifecycle.DRAWN,
                LotteryLifecycle.DELIVERING,
            }:
                return False
            placeholders = ",".join(["%s"] * len(DRAW_DELIVERY_TYPES))
            await cursor.execute(
                f"SELECT COUNT(*) AS delivery_count FROM lottery_deliveries "
                f"WHERE lottery_id = %s AND delivery_type IN ({placeholders})",
                (lottery_id, *DRAW_DELIVERY_TYPES),
            )
            count_row = await cursor.fetchone()
            existing = int(count_row["delivery_count"]) if count_row else 0
            if current is LotteryLifecycle.DELIVERING:
                if existing > 0:
                    return False
                await cursor.execute(
                    "UPDATE lottery_events SET delivery_status = %s, "
                    "error_code = 'delivery_plan_missing', "
                    "error_stage = 'delivery', error_message = %s "
                    "WHERE lottery_id = %s",
                    (
                        DeliveryStatus.FAILED.value,
                        "已进入交付阶段但缺少交付计划",
                        lottery_id,
                    ),
                )
                await self._history(
                    cursor,
                    lottery_id,
                    "delivery_plan_missing",
                    LotteryLifecycle.DELIVERING.value,
                    LotteryLifecycle.DELIVERING.value,
                    "已进入交付阶段但缺少交付计划，未自动重建",
                )
                return True
            if existing <= 0:
                # 历史异常记录缺少已提交计划，不重建内容，直接进入可核实的终态。
                await self._set_lifecycle(
                    cursor,
                    lottery_id,
                    LotteryLifecycle.DRAWN,
                    LotteryLifecycle.DELIVERING,
                    "delivery_plan_missing",
                    "缺少已提交交付计划，未自动重建",
                    error_code="delivery_plan_missing",
                    error_stage="delivery",
                )
                await cursor.execute(
                    "UPDATE lottery_events SET delivery_status = %s, "
                    "error_message = %s WHERE lottery_id = %s",
                    (
                        DeliveryStatus.FAILED.value,
                        "缺少已提交交付计划，未自动重建",
                        lottery_id,
                    ),
                )
                return True
            await self._set_lifecycle(
                cursor,
                lottery_id,
                LotteryLifecycle.DRAWN,
                LotteryLifecycle.DELIVERING,
                "delivery_started",
                "开始执行已提交交付计划",
            )
            await cursor.execute(
                "UPDATE lottery_events SET delivery_status = %s "
                "WHERE lottery_id = %s",
                (DeliveryStatus.PROCESSING.value, lottery_id),
            )
            return True

    async def claim_deliveries(
        self, now: datetime.datetime, limit: int
    ) -> list[DeliveryTask]:
        now_value = persist_time(now)
        if now_value is None:
            return []
        placeholders = ",".join(["%s"] * len(DRAW_DELIVERY_TYPES))
        async with self.database.transaction(dict_cursor=True) as cursor:
            await cursor.execute(
                f"""
                SELECT * FROM lottery_deliveries
                WHERE delivery_type IN ({placeholders})
                  AND status IN (%s, %s)
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                ORDER BY delivery_id LIMIT %s
                """,
                (
                    *DRAW_DELIVERY_TYPES,
                    DeliveryTaskState.PENDING.value,
                    DeliveryTaskState.RETRY_WAIT.value,
                    now_value,
                    limit,
                ),
            )
            rows = await cursor.fetchall()
            claimed: list[DeliveryTask] = []
            for row in rows:
                delivery_id = int(row["delivery_id"])
                claim_token = uuid.uuid4().hex
                await cursor.execute(
                    """
                    UPDATE lottery_deliveries
                    SET status = %s, attempts = attempts + 1,
                        claim_token = %s, claimed_at = %s,
                        next_retry_at = NULL,
                        error_code = NULL, error_message = NULL
                    WHERE delivery_id = %s AND status IN (%s, %s)
                    """,
                    (
                        DeliveryTaskState.SENDING.value,
                        claim_token,
                        now_value,
                        delivery_id,
                        DeliveryTaskState.PENDING.value,
                        DeliveryTaskState.RETRY_WAIT.value,
                    ),
                )
                if int(cursor.rowcount or 0) != 1:
                    continue
                claimed.append(
                    DeliveryTask(
                        delivery_id=delivery_id,
                        lottery_id=int(row["lottery_id"]),
                        delivery_type=DeliveryType(str(row["delivery_type"])),
                        dedupe_key=str(row["dedupe_key"]),
                        target_id=int(row["target_id"]),
                        part_index=int(row["part_index"]),
                        winner_id=(
                            int(row["winner_id"])
                            if row.get("winner_id") is not None
                            else None
                        ),
                        prize_id=(
                            int(row["prize_id"])
                            if row.get("prize_id") is not None
                            else None
                        ),
                        attempts=int(row["attempts"]) + 1,
                        claim_token=claim_token,
                        content=(
                            str(row["content"])
                            if row.get("content") is not None
                            else None
                        ),
                    )
                )
        return claimed

    async def finish_delivery(
        self,
        delivery_id: int,
        state: DeliveryTaskState,
        *,
        message_id: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        next_retry_at: datetime.datetime | None = None,
        claim_token: str | None = None,
        now: datetime.datetime,
    ) -> bool:
        sent_at = persist_time(now) if state is DeliveryTaskState.SENT else None
        async with self.database.transaction() as cursor:
            sql = (
                "UPDATE lottery_deliveries "
                "SET status = %s, sent_at = %s, discord_message_id = %s, "
                "error_code = %s, error_message = %s, next_retry_at = %s "
                "WHERE delivery_id = %s AND status = %s"
            )
            params: list[Any] = [
                state.value,
                sent_at,
                message_id,
                error_code,
                error_message[:500] if error_message else None,
                persist_time(next_retry_at),
                delivery_id,
                DeliveryTaskState.SENDING.value,
            ]
            if claim_token is not None:
                sql += " AND claim_token = %s"
                params.append(claim_token)
            await cursor.execute(sql, tuple(params))
            return int(cursor.rowcount or 0) == 1

    async def delivery_counts(self, lottery_id: int) -> DeliveryCounts:
        placeholders = ",".join(["%s"] * len(DRAW_DELIVERY_TYPES))
        async with self.database.transaction() as cursor:
            await cursor.execute(
                f"""
                SELECT status, COUNT(*) FROM lottery_deliveries
                WHERE lottery_id = %s AND delivery_type IN ({placeholders})
                GROUP BY status
                """,
                (lottery_id, *DRAW_DELIVERY_TYPES),
    )
            rows = await cursor.fetchall()
        values = {str(row[0]): int(row[1]) for row in rows}
        return DeliveryCounts(
            total=sum(values.values()),
            sent=values.get(DeliveryTaskState.SENT.value, 0),
            failed=values.get(DeliveryTaskState.FAILED.value, 0),
            unknown=values.get(DeliveryTaskState.UNKNOWN.value, 0),
            skipped=values.get(DeliveryTaskState.SKIPPED.value, 0),
            active=(
                values.get(DeliveryTaskState.PENDING.value, 0)
                + values.get(DeliveryTaskState.SENDING.value, 0)
                + values.get(DeliveryTaskState.RETRY_WAIT.value, 0)
            ),
        )

    async def refresh_delivery_status(
        self, lottery_id: int, now: datetime.datetime
    ) -> DeliveryStatus:
        counts = await self.delivery_counts(lottery_id)
        aggregate = aggregate_delivery_status(counts.states)
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._event_row(cursor, lottery_id, lock=True)
            if row is None:
                return aggregate
            previous = str(row.get("delivery_status") or "")
            error_code = row.get("error_code")
            error_stage = row.get("error_stage")
            # 空交付集合通常表示没有可执行任务；但如果此前已明确记录交付
            # 失败或缺失计划证据，则不能把失败原因聚合成 NOT_APPLICABLE。
            if counts.total == 0:
                if previous in {
                    DeliveryStatus.FAILED.value,
                    DeliveryStatus.UNKNOWN.value,
                }:
                    aggregate = DeliveryStatus(previous)
                elif str(error_code or "") == "delivery_plan_missing":
                    aggregate = DeliveryStatus.FAILED
            if previous != aggregate.value:
                await cursor.execute(
                    "UPDATE lottery_events SET delivery_status = %s "
                    "WHERE lottery_id = %s",
                    (aggregate.value, lottery_id),
                )
            current = LotteryLifecycle(str(row["status"]))
            terminal = aggregate not in {
                DeliveryStatus.PENDING,
                DeliveryStatus.PROCESSING,
            }
            if terminal and current is LotteryLifecycle.DELIVERING:
                await self._set_lifecycle(
                    cursor,
                    lottery_id,
                    LotteryLifecycle.DELIVERING,
                    LotteryLifecycle.FINISHED,
                    "finished",
                    f"自动交付结束 status={aggregate.value}",
                    error_code=error_code,
                    error_stage=error_stage,
                )
                await cursor.execute(
                    "UPDATE lottery_events SET finished_at = %s "
                    "WHERE lottery_id = %s",
                    (persist_time(now), lottery_id),
                )
        return aggregate

    async def list_delivery_lottery_ids(
        self, now: datetime.datetime, limit: int
    ) -> list[int]:
        now_value = persist_time(now)
        if now_value is None:
            return []
        placeholders = ",".join(["%s"] * len(DRAW_DELIVERY_TYPES))
        async with self.database.transaction() as cursor:
            await cursor.execute(
                f"""
                SELECT DISTINCT lottery_id FROM lottery_deliveries
                WHERE delivery_type IN ({placeholders})
                  AND status IN (%s, %s)
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                ORDER BY lottery_id LIMIT %s
                """,
                (
                    *DRAW_DELIVERY_TYPES,
                    DeliveryTaskState.PENDING.value,
                    DeliveryTaskState.RETRY_WAIT.value,
                    now_value,
                    limit,
                ),
            )
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def list_unfinished_delivery_ids(self, limit: int) -> list[int]:
        async with self.database.transaction() as cursor:
            await cursor.execute(
                """
                SELECT lottery_id FROM lottery_events
                WHERE status IN (%s, %s)
                ORDER BY updated_at LIMIT %s
                """,
                (
                    LotteryLifecycle.DRAWN.value,
                    LotteryLifecycle.DELIVERING.value,
                    limit,
                ),
            )
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def recover_stale_sending(
        self, now: datetime.datetime, stale_seconds: float
    ) -> int:
        """把中断的 SENDING 隔离为 UNKNOWN，不自动重新发送。

        stale_seconds=0 时处理全部既有 SENDING，适用于单 Scheduler
        启动时清理上一进程遗留的发送认领。
        """

        now_value = persist_time(now)
        if now_value is None:
            return 0
        threshold = now_value - datetime.timedelta(seconds=stale_seconds)
        async with self.database.transaction() as cursor:
            await cursor.execute(
                """
                UPDATE lottery_deliveries
                SET status = %s, error_code = 'send_outcome_unknown',
                    error_message = '发送进程中断，结果需核实',
                    next_retry_at = NULL
                WHERE status = %s
                  AND (claimed_at IS NULL OR claimed_at <= %s)
                """,
                (
                    DeliveryTaskState.UNKNOWN.value,
                    DeliveryTaskState.SENDING.value,
                    threshold,
                ),
            )
            return int(cursor.rowcount or 0)

    async def isolate_stale_publish(
        self, lottery_id: int, now: datetime.datetime
    ) -> bool:
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._event_row(cursor, lottery_id, lock=True)
            if row is None or str(row["status"]) != (
                LotteryLifecycle.PUBLISHING.value
            ):
                return False
            await cursor.execute(
                """
                UPDATE lottery_deliveries
                SET status = %s, error_code = 'publish_outcome_unknown',
                    error_message = '发布结果需人工核实'
                WHERE lottery_id = %s AND delivery_type = %s
                  AND status IN (%s, %s)
                """,
                (
                    DeliveryTaskState.UNKNOWN.value,
                    lottery_id,
                    DeliveryType.ENTRY_PUBLICATION.value,
                    DeliveryTaskState.PENDING.value,
                    DeliveryTaskState.SENDING.value,
                ),
            )
            await self._set_lifecycle(
                cursor,
                lottery_id,
                LotteryLifecycle.PUBLISHING,
                LotteryLifecycle.ERROR,
                "publish_uncertain",
                "发布状态长时间未确认，已隔离",
                error_code="publish_outcome_unknown",
                error_stage="publish",
            )
        return True

    async def list_stale_entry_publication_ids(
        self,
        now: datetime.datetime,
        stale_seconds: float,
        limit: int,
    ) -> list[int]:
        """查找不属于 PUBLISHING 事件的残留入口发布记录。"""

        threshold = persist_time(now)
        if threshold is None:
            return []
        threshold = threshold - datetime.timedelta(seconds=stale_seconds)
        async with self.database.transaction() as cursor:
            await cursor.execute(
                """
                SELECT DISTINCT d.lottery_id
                FROM lottery_deliveries d
                JOIN lottery_events e ON e.lottery_id = d.lottery_id
                WHERE d.delivery_type = %s
                  AND d.status IN (%s, %s, %s)
                  AND e.status <> %s
                  AND COALESCE(d.claimed_at, d.updated_at, d.created_at) <= %s
                ORDER BY d.lottery_id LIMIT %s
                """,
                (
                    DeliveryType.ENTRY_PUBLICATION.value,
                    DeliveryTaskState.PENDING.value,
                    DeliveryTaskState.SENDING.value,
                    DeliveryTaskState.RETRY_WAIT.value,
                    LotteryLifecycle.PUBLISHING.value,
                    threshold,
                    limit,
                ),
            )
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def isolate_stale_entry_publication(
        self,
        lottery_id: int,
        now: datetime.datetime,
        stale_seconds: float = 60.0,
    ) -> bool:
        """隔离 ACTIVE 等状态下遗留的入口发布，不改变抽奖生命周期。"""

        now_value = persist_time(now)
        if now_value is None:
            return False
        threshold = now_value - datetime.timedelta(seconds=stale_seconds)
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._event_row(cursor, lottery_id, lock=True)
            if row is None:
                return False
            current = str(row["status"])
            if current == LotteryLifecycle.PUBLISHING.value:
                return False
            await cursor.execute(
                """
                UPDATE lottery_deliveries
                SET status = %s, error_code = 'publish_outcome_unknown',
                    error_message = '入口发布结果需人工核实',
                    next_retry_at = NULL
                WHERE lottery_id = %s AND delivery_type = %s
                  AND status IN (%s, %s, %s)
                  AND COALESCE(claimed_at, updated_at, created_at) <= %s
                """,
                (
                    DeliveryTaskState.UNKNOWN.value,
                    lottery_id,
                    DeliveryType.ENTRY_PUBLICATION.value,
                    DeliveryTaskState.PENDING.value,
                    DeliveryTaskState.SENDING.value,
                    DeliveryTaskState.RETRY_WAIT.value,
                    threshold,
                ),
            )
            if int(cursor.rowcount or 0) == 0:
                return False
            await self._history(
                cursor,
                lottery_id,
                "entry_publication_isolated",
                current,
                current,
                "入口发布长时间未确认，已隔离",
            )
        return True


    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    async def count_winners(self, lottery_id: int) -> int:
        async with self.database.transaction() as cursor:
            await cursor.execute(
                "SELECT COUNT(*) FROM lottery_winners WHERE lottery_id = %s",
                (lottery_id,),
            )
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def recover_error(
        self,
        lottery_id: int,
        target: LotteryLifecycle,
        actor_id: int,
        now: datetime.datetime,
        reason: str,
        preview_ttl_seconds: float,
        confirmed: bool = False,
    ) -> None:
        """按失败阶段和已持久化的业务证据执行人工恢复。"""

        if target not in {
            LotteryLifecycle.PREVIEW,
            LotteryLifecycle.DRAWING,
        }:
            raise LotteryConflict("只允许恢复到预览或开奖阶段。")
        async with self.database.transaction(dict_cursor=True) as cursor:
            row = await self._require_event_row(cursor, lottery_id, lock=True)
            if str(row["status"]) != LotteryLifecycle.ERROR.value:
                raise LotteryConflict("只有 ERROR 状态可以恢复。")
            stage = str(row.get("error_stage") or "")
            outcome = str(row.get("draw_outcome") or DrawOutcome.PENDING.value)
            committed_outcomes = {
                DrawOutcome.SUCCESS.value,
                DrawOutcome.NO_ELIGIBLE_ENTRIES.value,
            }
            draw_committed = (
                row.get("draw_committed_at") is not None
                or outcome in committed_outcomes
            )
            await cursor.execute(
                "SELECT COUNT(*) AS winner_count FROM lottery_winners "
                "WHERE lottery_id = %s",
                (lottery_id,),
            )
            winner_row = await cursor.fetchone()
            winners = int(winner_row["winner_count"]) if winner_row else 0
            placeholders = ",".join(["%s"] * len(DRAW_DELIVERY_TYPES))
            await cursor.execute(
                f"SELECT COUNT(*) AS delivery_count FROM lottery_deliveries "
                f"WHERE lottery_id = %s AND delivery_type IN ({placeholders})",
                (lottery_id, *DRAW_DELIVERY_TYPES),
            )
            delivery_row = await cursor.fetchone()
            deliveries = (
                int(delivery_row["delivery_count"]) if delivery_row else 0
            )
            has_result = draw_committed or winners > 0 or deliveries > 0
            if target is LotteryLifecycle.DRAWING:
                if stage != "draw":
                    raise LotteryConflict(
                        "当前失败阶段不允许恢复到开奖阶段，请人工核实。"
                    )
                if outcome == DrawOutcome.UNKNOWN.value:
                    raise LotteryConflict("开奖结果不确定，不能自动重新开奖。")
                if has_result:
                    raise LotteryConflict("已存在开奖业务事实，不能重新开奖。")
                await self._set_lifecycle(
                    cursor,
                    lottery_id,
                    LotteryLifecycle.ERROR,
                    target,
                    "manual_recovered",
                    reason,
                    actor_id=actor_id,
                )
                await cursor.execute(
                    """
                    UPDATE lottery_events
                    SET error_code = NULL, error_stage = NULL,
                        error_message = NULL, claim_token = NULL,
                        retry_count = 0, draw_attempt = 0, draw_outcome = %s,
                        draw_started_at = NULL, draw_committed_at = NULL,
                        finished_at = NULL, delivery_status = %s,
                        next_retry_at = %s
                    WHERE lottery_id = %s
                    """,
                    (
                        DrawOutcome.PENDING.value,
                        DeliveryStatus.NOT_APPLICABLE.value,
                        persist_time(now),
                        lottery_id,
                    ),
                )
                await cursor.execute(
                    "DELETE FROM lottery_preview_queue WHERE lottery_id = %s",
                    (lottery_id,),
                )
                return
            if stage != "publish":
                raise LotteryConflict(
                    "当前失败阶段不允许恢复到预览阶段，请人工核实。"
                )
            if has_result:
                raise LotteryConflict("已存在业务结果，不能恢复为预览。")
            if not confirmed:
                raise LotteryConflict(
                    "发布结果可能已产生外部副作用，必须确认已完成核实后才能恢复。"
                )
            await self._set_lifecycle(
                cursor,
                lottery_id,
                LotteryLifecycle.ERROR,
                target,
                "manual_recovered",
                reason,
                actor_id=actor_id,
            )
            expires_at = now + datetime.timedelta(seconds=preview_ttl_seconds)
            await cursor.execute(
                """
                UPDATE lottery_events
                SET error_code = NULL, error_stage = NULL,
                    error_message = NULL, claim_token = NULL,
                    retry_count = 0, draw_attempt = 0, draw_outcome = %s,
                    draw_started_at = NULL, draw_committed_at = NULL,
                    finished_at = NULL, delivery_status = %s,
                    published_at = NULL, next_retry_at = NULL,
                    preview_expires_at = %s
                WHERE lottery_id = %s
                """,
                (
                    DrawOutcome.PENDING.value,
                    DeliveryStatus.NOT_APPLICABLE.value,
                    persist_event_time(expires_at, row_is_legacy(row)),
                    lottery_id,
                ),
            )
            await cursor.execute(
                """
                INSERT INTO lottery_preview_queue (creator_id, lottery_id)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE lottery_id = %s
                """,
                (int(row["creator_id"]), lottery_id, lottery_id),
            )

    async def list_lotteries(
        self,
        statuses: Sequence[LotteryLifecycle],
        limit: int,
        offset: int = 0,
        *,
        guild_id: int | None = None,
        creator_id: int | None = None,
        public_statuses: Sequence[LotteryLifecycle] | None = None,
    ) -> list[LotteryEvent]:
        """按查询范围读取抽奖列表。

        非管理员同时传入 creator_id 与 public_statuses，由 SQL 限定为
        自己创建的记录或公开状态，不先读取全部记录再过滤。
        """

        if not statuses:
            return []
        placeholders = ",".join(["%s"] * len(statuses))
        conditions = [f"status IN ({placeholders})"]
        params: list[Any] = [item.value for item in statuses]
        if guild_id is not None:
            conditions.append("guild_id = %s")
            params.append(guild_id)
        if creator_id is not None and public_statuses:
            public_placeholders = ",".join(["%s"] * len(public_statuses))
            conditions.append(
                f"(creator_id = %s OR status IN ({public_placeholders}))"
            )
            params.append(creator_id)
            params.extend(item.value for item in public_statuses)
        elif creator_id is not None:
            conditions.append("creator_id = %s")
            params.append(creator_id)
        elif public_statuses:
            public_placeholders = ",".join(["%s"] * len(public_statuses))
            conditions.append(f"status IN ({public_placeholders})")
            params.extend(item.value for item in public_statuses)
        where_clause = " AND ".join(conditions)
        params.extend([limit, offset])
        async with self.database.transaction(dict_cursor=True) as cursor:
            await cursor.execute(
                f"""
                SELECT {_EVENT_COLUMNS} FROM lottery_events
                WHERE {where_clause}
                ORDER BY created_at DESC LIMIT %s OFFSET %s
                """,
                tuple(params),
            )
            rows = await cursor.fetchall()
        events: list[LotteryEvent] = []
        for row in rows:
            try:
                events.append(LotteryEvent.from_row(row))
            except LotteryConfigError:
                log.warning(
                    "跳过无法解析的抽奖记录 lottery=%s",
                    row.get("lottery_id"),
                    extra={"event": "lottery_row_unreadable"},
                )
        return events

    async def list_winners(self, lottery_id: int) -> list[WinnerRecord]:
        async with self.database.transaction(dict_cursor=True) as cursor:
            await cursor.execute(
                """
                SELECT w.user_id, w.prize_id, p.prize_text
                FROM lottery_winners w
                JOIN lottery_prizes p
                  ON p.prize_id = w.prize_id AND p.lottery_id = w.lottery_id
                WHERE w.lottery_id = %s
                ORDER BY w.winner_id
                """,
                (lottery_id,),
            )
            rows = await cursor.fetchall()
        return [
            WinnerRecord(
                user_id=int(row["user_id"]),
                prize_id=int(row["prize_id"]),
                prize_text=str(row["prize_text"]),
            )
            for row in rows
        ]

    async def list_history(
        self, lottery_id: int, limit: int = 20
    ) -> list[HistoryRecord]:
        async with self.database.transaction(dict_cursor=True) as cursor:
            await cursor.execute(
                """
                SELECT event_type, previous_state, current_state, reason,
                       actor_type, created_at
                FROM lottery_state_history
                WHERE lottery_id = %s
                ORDER BY history_id DESC LIMIT %s
                """,
                (lottery_id, limit),
            )
            rows = await cursor.fetchall()
        return [
            HistoryRecord(
                event_type=str(row["event_type"]),
                previous_state=row.get("previous_state"),
                current_state=row.get("current_state"),
                reason=row.get("reason"),
                actor_type=str(row.get("actor_type", "system")),
                created_at=row.get("created_at"),
            )
            for row in rows
        ]

    async def entry_message_ids(self, lottery_id: int) -> list[int]:
        async with self.database.transaction() as cursor:
            await cursor.execute(
                """
                SELECT discord_message_id FROM lottery_deliveries
                WHERE lottery_id = %s AND delivery_type = %s
                  AND status = %s AND discord_message_id IS NOT NULL
                ORDER BY part_index
                """,
                (
                    lottery_id,
                    DeliveryType.ENTRY_PUBLICATION.value,
                    DeliveryTaskState.SENT.value,
                ),
            )
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def next_wake_at(
        self, stale_sending_seconds: float = 120.0
    ) -> datetime.datetime | None:
        """返回下一个需要处理的持久化时间；无任务时为 None。"""

        draw_expression = schedule_time_sql("draw_time")
        preview_expression = schedule_time_sql("preview_expires_at")
        async with self.database.transaction() as cursor:
            await cursor.execute(
                f"""
                SELECT MIN(candidate) FROM (
                    SELECT MIN({draw_expression}) AS candidate
                    FROM lottery_events
                    WHERE status = %s
                    UNION ALL
                    SELECT MIN(UTC_TIMESTAMP())
                    FROM lottery_events
                    WHERE status = %s
                    UNION ALL
                    SELECT MIN(next_retry_at)
                    FROM lottery_events
                    WHERE status = %s AND next_retry_at IS NOT NULL
                    UNION ALL
                    SELECT MIN(COALESCE(next_retry_at, draw_started_at, UTC_TIMESTAMP()))
                    FROM lottery_events
                    WHERE status = %s
                    UNION ALL
                    SELECT MIN(COALESCE(next_retry_at, UTC_TIMESTAMP()))
                    FROM lottery_deliveries
                    WHERE status IN (%s, %s)
                      AND delivery_type IN (%s, %s, %s)
                    UNION ALL
                    SELECT MIN(DATE_ADD(claimed_at, INTERVAL %s SECOND))
                    FROM lottery_deliveries
                    WHERE status = %s
                      AND claimed_at IS NOT NULL
                      AND delivery_type IN (%s, %s, %s)
                    UNION ALL
                    SELECT MIN({preview_expression})
                    FROM lottery_events
                    WHERE status = %s
                ) AS candidates
                """,
                (
                    LotteryLifecycle.ACTIVE.value,
                    LotteryLifecycle.DRAWN.value,
                    LotteryLifecycle.DRAWING.value,
                    LotteryLifecycle.DRAWING.value,
                    DeliveryTaskState.PENDING.value,
                    DeliveryTaskState.RETRY_WAIT.value,
                    *DRAW_DELIVERY_TYPES,
                    max(0, int(stale_sending_seconds)),
                    DeliveryTaskState.SENDING.value,
                    *DRAW_DELIVERY_TYPES,
                    LotteryLifecycle.PREVIEW.value,
                ),
            )
            row = await cursor.fetchone()
        if not row or not isinstance(row[0], datetime.datetime):
            return None
        return row[0]


    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _require_preview_not_expired(
        row: Mapping[str, Any], now: datetime.datetime
    ) -> None:
        expires = stored_event_time(row, "preview_expires_at")
        if expires is None or expires <= now:
            raise LotteryConflict("预览已过期，请重新创建抽奖。")

    async def _event_row(
        self, cursor: Any, lottery_id: int, lock: bool = False
    ) -> Mapping[str, Any] | None:
        sql = (
            f"SELECT {_EVENT_COLUMNS} FROM lottery_events "
            "WHERE lottery_id = %s"
        )
        if lock:
            sql += " FOR UPDATE"
        await cursor.execute(sql, (lottery_id,))
        return await cursor.fetchone()

    async def _require_event_row(
        self, cursor: Any, lottery_id: int, lock: bool = False
    ) -> Mapping[str, Any]:
        row = await self._event_row(cursor, lottery_id, lock=lock)
        if row is None:
            raise LotteryNotFound("抽奖不存在。")
        return row

    @staticmethod
    def _require_creator(row: Mapping[str, Any], creator_id: int) -> None:
        if int(row.get("creator_id") or 0) != creator_id:
            raise LotteryConflict("只有抽奖创建者可以执行该操作。")

    @staticmethod
    def _require_lifecycle(
        row: Mapping[str, Any],
        expected: LotteryLifecycle,
        message: str,
    ) -> None:
        if str(row.get("status")) != expected.value:
            raise LotteryConflict(message)

    async def _set_lifecycle(
        self,
        cursor: Any,
        lottery_id: int,
        previous: LotteryLifecycle,
        target: LotteryLifecycle,
        event_type: str,
        reason: str,
        *,
        actor_id: int | None = None,
        error_code: str | None = None,
        error_stage: str | None = None,
    ) -> None:
        if not can_transition(previous, target):
            raise LotteryConflict(
                f"非法状态转换: {previous.value} -> {target.value}"
            )
        await cursor.execute(
            """
            UPDATE lottery_events
            SET status = %s, state_version = state_version + 1,
                error_code = %s, error_stage = %s
            WHERE lottery_id = %s AND status = %s
            """,
            (target.value, error_code, error_stage, lottery_id, previous.value),
        )
        if int(cursor.rowcount or 0) != 1:
            raise LotteryConflict("抽奖状态已被其他操作改变，请重试。")
        await self._history(
            cursor,
            lottery_id,
            event_type,
            previous.value,
            target.value,
            reason,
            actor_id=actor_id,
        )

    async def _history(
        self,
        cursor: Any,
        lottery_id: int,
        event_type: str,
        previous: str | None,
        current: str | None,
        reason: str,
        *,
        actor_id: int | None = None,
        actor_type: str | None = None,
    ) -> None:
        resolved_actor = actor_type or ("user" if actor_id is not None else "system")
        await cursor.execute(
            """
            INSERT INTO lottery_state_history (
                lottery_id, event_type, previous_state, current_state,
                reason, actor_type, actor_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                lottery_id,
                event_type,
                previous,
                current,
                reason[:200],
                resolved_actor,
                actor_id,
            ),
        )

    @staticmethod
    def _entry(row: Mapping[str, Any]) -> EntryRecord:
        return EntryRecord(
            user_id=int(row["user_id"]),
            answered_correct=bool(row["answered_correct"]),
        )
