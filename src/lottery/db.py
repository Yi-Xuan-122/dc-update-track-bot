"""Lottery 数据库结构定义与版本化迁移。

DDL 使用可重复执行的检查，不删除或覆盖既有业务记录。MySQL DDL 隐式
提交，因此每个步骤独立可检查；失败时抛出明确异常并保留已完成步骤。
"""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass
from typing import Any, Sequence

import aiomysql

from src.config import UTC_PLUS_8
from src.lottery.models import (
    LegacyDisposition,
    LotteryLifecycle,
    classify_legacy_event,
)

log = logging.getLogger(__name__)

LOTTERY_MIGRATION_KEY = "lottery_schema_v2"
LOTTERY_LEGACY_MIGRATION_KEY = "lottery_legacy_status_v1"


class LotterySchemaError(RuntimeError):
    """旧数据无法安全升级，必须人工审计后才能继续。"""


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    definition: str


EVENT_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("draw_outcome", "VARCHAR(32) NOT NULL DEFAULT 'pending'"),
    ColumnSpec("delivery_status", "VARCHAR(32) NOT NULL DEFAULT 'not_applicable'"),
    ColumnSpec("published_at", "DATETIME DEFAULT NULL"),
    ColumnSpec("draw_started_at", "DATETIME DEFAULT NULL"),
    ColumnSpec("draw_committed_at", "DATETIME DEFAULT NULL"),
    ColumnSpec("finished_at", "DATETIME DEFAULT NULL"),
    ColumnSpec("retry_count", "INT NOT NULL DEFAULT 0"),
    ColumnSpec("draw_attempt", "INT NOT NULL DEFAULT 0"),
    ColumnSpec("next_retry_at", "DATETIME DEFAULT NULL"),
    ColumnSpec("error_code", "VARCHAR(64) DEFAULT NULL"),
    ColumnSpec("error_stage", "VARCHAR(32) DEFAULT NULL"),
    ColumnSpec("error_message", "VARCHAR(500) DEFAULT NULL"),
    ColumnSpec("actual_random_mode", "VARCHAR(16) DEFAULT NULL"),
    ColumnSpec("state_version", "BIGINT NOT NULL DEFAULT 0"),
    ColumnSpec("data_origin", "VARCHAR(16) NOT NULL DEFAULT 'native'"),
    ColumnSpec("claim_token", "VARCHAR(64) DEFAULT NULL"),
    ColumnSpec("claim_version", "BIGINT NOT NULL DEFAULT 0"),
    ColumnSpec("config_version", "INT NOT NULL DEFAULT 1"),
)

EVENT_INDEXES: tuple[tuple[str, str], ...] = (
    ("idx_lottery_status_time", "(status, draw_time)"),
    ("idx_lottery_retry", "(status, next_retry_at)"),
    ("idx_lottery_creator", "(creator_id, status)"),
    ("idx_lottery_guild", "(guild_id, status)"),
)


async def setup_lottery_tables(pool: aiomysql.Pool) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await _create_base_tables(cursor)
            applied = await _migration_applied(cursor, LOTTERY_MIGRATION_KEY)
            await _ensure_event_columns(cursor)
            await _ensure_event_indexes(cursor)
            await _ensure_prize_uniqueness(cursor)
            await _ensure_winner_uniqueness(cursor)
            await _ensure_winner_prize_integrity(cursor)
            # 迁移写入 lottery_state_history，必须先创建所有依赖表。
            await _create_history_table(cursor)
            await _create_deliveries_table(cursor)
            await _ensure_delivery_columns(cursor)
            if not applied:
                await _mark_legacy_events(cursor)
                await _migrate_legacy_events(cursor)
            await cursor.execute(
                "INSERT IGNORE INTO schema_migrations (migration_key) VALUES (%s)",
                (LOTTERY_MIGRATION_KEY,),
            )
        await conn.commit()


async def _create_base_tables(cursor: Any) -> None:
    await cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            migration_key VARCHAR(100) NOT NULL PRIMARY KEY,
            applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    await cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS lottery_events (
            lottery_id BIGINT UNSIGNED NOT NULL PRIMARY KEY,
            guild_id BIGINT UNSIGNED NOT NULL,
            channel_id BIGINT UNSIGNED NOT NULL,
            creator_id BIGINT UNSIGNED NOT NULL,
            title VARCHAR(200) DEFAULT NULL,
            status VARCHAR(32) NOT NULL,
            participation_mode VARCHAR(32) NOT NULL,
            required_role_ids JSON NOT NULL,
            min_join_days INT NOT NULL,
            winners_count INT NOT NULL,
            allow_repeat BOOLEAN NOT NULL DEFAULT FALSE,
            random_mode VARCHAR(16) NOT NULL DEFAULT 'true',
            prize_hosting_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            draw_type VARCHAR(32) NOT NULL,
            draw_duration_minutes INT DEFAULT NULL,
            draw_time DATETIME NOT NULL,
            preview_expires_at DATETIME NOT NULL,
            question_payload JSON DEFAULT NULL,
            draw_outcome VARCHAR(32) NOT NULL DEFAULT 'pending',
            delivery_status VARCHAR(32) NOT NULL DEFAULT 'not_applicable',
            published_at DATETIME DEFAULT NULL,
            draw_started_at DATETIME DEFAULT NULL,
            draw_committed_at DATETIME DEFAULT NULL,
            finished_at DATETIME DEFAULT NULL,
            retry_count INT NOT NULL DEFAULT 0,
            draw_attempt INT NOT NULL DEFAULT 0,
            next_retry_at DATETIME DEFAULT NULL,
            error_code VARCHAR(64) DEFAULT NULL,
            error_stage VARCHAR(32) DEFAULT NULL,
            error_message VARCHAR(500) DEFAULT NULL,
            actual_random_mode VARCHAR(16) DEFAULT NULL,
            state_version BIGINT NOT NULL DEFAULT 0,
            data_origin VARCHAR(16) NOT NULL DEFAULT 'native',
            claim_token VARCHAR(64) DEFAULT NULL,
            claim_version BIGINT NOT NULL DEFAULT 0,
            config_version INT NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP
        );
        """
    )
    await cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS lottery_prizes (
            prize_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            lottery_id BIGINT UNSIGNED NOT NULL,
            prize_text VARCHAR(200) NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY unique_lottery_prize (lottery_id, prize_id),
            FOREIGN KEY (lottery_id)
                REFERENCES lottery_events(lottery_id) ON DELETE CASCADE
        );
        """
    )
    await cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS lottery_entries (
            entry_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            lottery_id BIGINT UNSIGNED NOT NULL,
            user_id BIGINT UNSIGNED NOT NULL,
            answered_correct BOOLEAN NOT NULL DEFAULT TRUE,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY unique_entry (lottery_id, user_id),
            FOREIGN KEY (lottery_id)
                REFERENCES lottery_events(lottery_id) ON DELETE CASCADE
        );
        """
    )
    await cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS lottery_winners (
            winner_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            lottery_id BIGINT UNSIGNED NOT NULL,
            user_id BIGINT UNSIGNED NOT NULL,
            prize_id BIGINT UNSIGNED NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY unique_prize_assignment (lottery_id, prize_id),
            KEY idx_winner_user (lottery_id, user_id),
            FOREIGN KEY (lottery_id)
                REFERENCES lottery_events(lottery_id) ON DELETE CASCADE,
            CONSTRAINT fk_winner_prize_lottery
                FOREIGN KEY (lottery_id, prize_id)
                REFERENCES lottery_prizes(lottery_id, prize_id)
                ON DELETE CASCADE
        );
        """
    )
    await cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS lottery_preview_queue (
            creator_id BIGINT UNSIGNED NOT NULL PRIMARY KEY,
            lottery_id BIGINT UNSIGNED NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )

async def _migration_applied(cursor: Any, migration_key: str) -> bool:
    await cursor.execute(
        "SELECT 1 FROM schema_migrations WHERE migration_key = %s",
        (migration_key,),
    )
    return await cursor.fetchone() is not None


async def _mark_legacy_events(cursor: Any) -> None:
    """首次升级时把既有记录标记为旧数据，用于区分时间存储时区。"""

    await cursor.execute("SELECT COUNT(*) FROM lottery_events")
    row = await cursor.fetchone()
    if not row or int(row[0]) == 0:
        return
    await cursor.execute(
        "UPDATE lottery_events SET data_origin = 'legacy' "
        "WHERE data_origin = 'native'"
    )
    log.warning(
        "既有 lottery_events 已标记为 legacy，时间转换需在迁移审计阶段核实",
        extra={"event": "lottery_legacy_events_marked", "category": "runtime"},
    )




async def _migrate_legacy_events(cursor: Any) -> None:
    """按旧状态映射规则处理既有记录；不确定的历史事实隔离而非推断成功。"""

    if await _migration_applied(cursor, LOTTERY_LEGACY_MIGRATION_KEY):
        return
    now = datetime.datetime.now(UTC_PLUS_8)
    migrated = 0
    while True:
        await cursor.execute(
            """
            SELECT lottery_id, creator_id, status, draw_time, preview_expires_at,
                   (SELECT COUNT(*) FROM lottery_winners w
                    WHERE w.lottery_id = e.lottery_id) AS winner_count
            FROM lottery_events e
            WHERE data_origin = 'legacy' AND state_version = 0
            ORDER BY lottery_id LIMIT 500
            """
        )
        rows = await cursor.fetchall()
        if not rows:
            break
        for row in rows:
            lottery_id = int(row[0])
            creator_id = int(row[1])
            status = str(row[2])
            draw_time = _legacy_time(row[3])
            preview_expires = _legacy_time(row[4])
            has_winners = int(row[5] or 0) > 0
            if draw_time is None or preview_expires is None:
                disposition = LegacyDisposition.ISOLATE
            else:
                disposition = classify_legacy_event(
                    status,
                    has_winners,
                    draw_time <= now,
                    preview_expires <= now,
                )
            if disposition is LegacyDisposition.CANCEL:
                await cursor.execute(
                    "UPDATE lottery_events SET status = %s, "
                    "state_version = state_version + 1 WHERE lottery_id = %s",
                    (LotteryLifecycle.CANCELLED.value, lottery_id),
                )
                await cursor.execute(
                    "DELETE FROM lottery_preview_queue "
                    "WHERE creator_id = %s AND lottery_id = %s",
                    (creator_id, lottery_id),
                )
                target = LotteryLifecycle.CANCELLED.value
                event_type = "legacy_preview_expired"
            elif disposition is LegacyDisposition.ISOLATE:
                await cursor.execute(
                    """
                    UPDATE lottery_events
                    SET status = %s, draw_outcome = 'unknown',
                        delivery_status = 'unknown',
                        error_code = 'legacy_isolated',
                        error_stage = 'migration',
                        error_message = '旧状态需人工核实',
                        state_version = state_version + 1
                    WHERE lottery_id = %s
                                   """,
                    (LotteryLifecycle.ERROR.value, lottery_id),
                )
                target = LotteryLifecycle.ERROR.value
                event_type = "legacy_isolated"
            else:
                target = status
                event_type = "legacy_kept"
                if status == LotteryLifecycle.FINISHED.value:
                    await cursor.execute(
                        """
                        UPDATE lottery_events
                        SET draw_outcome = 'unknown',
                            delivery_status = 'unknown',
                            state_version = state_version + 1
                        WHERE lottery_id = %s
                        """,
                        (lottery_id,),
                    )
                else:
                    await cursor.execute(
                        "UPDATE lottery_events "
                        "SET state_version = state_version + 1 "
                        "WHERE lottery_id = %s",
                        (lottery_id,),
                    )
            await cursor.execute(
                """
                INSERT INTO lottery_state_history (
                    lottery_id, event_type, previous_state, current_state,
                    reason, actor_type
                ) VALUES (%s, %s, %s, %s, %s, 'system')
                """,
                (
                    lottery_id,
                    event_type,
                    status,
                    target,
                    "旧库数据迁移分类",
                ),
            )
            migrated += 1
        if len(rows) < 500:
            break
    await cursor.execute(
        "INSERT IGNORE INTO schema_migrations (migration_key) VALUES (%s)",
        (LOTTERY_LEGACY_MIGRATION_KEY,),
    )
    if migrated:
        log.warning(
            "旧抽奖记录已按迁移规则处理 count=%s",
            migrated,
            extra={
                "event": "lottery_legacy_status_migrated",
                "category": "runtime",
            },
        )


def _legacy_time(value: Any) -> datetime.datetime | None:
    if not isinstance(value, datetime.datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC_PLUS_8)
    return value.astimezone(UTC_PLUS_8)


async def _column_exists(cursor: Any, table: str, column: str) -> bool:
    await cursor.execute(
        """
        SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s
        """,
        (table, column),
    )
    row = await cursor.fetchone()
    return bool(row and int(row[0]) > 0)


async def _index_exists(cursor: Any, table: str, index_name: str) -> bool:
    await cursor.execute(
        """
        SELECT COUNT(*) FROM INFORMATION_SCHEMA.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s
        """,
        (table, index_name),
    )
    row = await cursor.fetchone()
    return bool(row and int(row[0]) > 0)


async def _ensure_event_columns(cursor: Any) -> None:
    for spec in EVENT_COLUMNS:
        if await _column_exists(cursor, "lottery_events", spec.name):
            continue
        await cursor.execute(
            f"ALTER TABLE lottery_events ADD COLUMN {spec.name} {spec.definition}"
        )
        log.info(
            "lottery_events 已补充列 name=%s",
            spec.name,
            extra={"event": "lottery_column_added", "category": "runtime"},
        )


async def _ensure_event_indexes(cursor: Any) -> None:
    for index_name, columns in EVENT_INDEXES:
        if await _index_exists(cursor, "lottery_events", index_name):
            continue
        await cursor.execute(
            f"ALTER TABLE lottery_events ADD INDEX {index_name} {columns}"
        )


async def _ensure_prize_uniqueness(cursor: Any) -> None:
    if not await _index_exists(cursor, "lottery_prizes", "unique_lottery_prize"):
        await cursor.execute(
            "ALTER TABLE lottery_prizes "
            "ADD UNIQUE KEY unique_lottery_prize (lottery_id, prize_id)"
        )


async def _ensure_winner_uniqueness(cursor: Any) -> None:
    await cursor.execute(
        """
        SELECT lottery_id, prize_id, COUNT(*) AS duplicate_count
        FROM lottery_winners
        GROUP BY lottery_id, prize_id
        HAVING duplicate_count > 1
        LIMIT 20
        """
    )
    duplicates = await cursor.fetchall()
    if duplicates:
        conflicts = ", ".join(
            f"lottery={row[0]} prize={row[1]} count={row[2]}" for row in duplicates
        )
        raise LotterySchemaError(
            "lottery_winners 存在同一奖品重复分配，必须先人工审计: " + conflicts
        )
    if await _index_exists(cursor, "lottery_winners", "unique_prize_assignment"):
        return
    await cursor.execute(
        "ALTER TABLE lottery_winners "
        "ADD UNIQUE KEY unique_prize_assignment (lottery_id, prize_id)"
    )


async def _ensure_winner_prize_integrity(cursor: Any) -> None:
    """保证中奖记录的 prize_id 属于同一场抽奖。

    先检查旧数据是否存在跨场次奖品引用；存在冲突时阻断升级，
    不自动删除、修改或选择中奖者。
    """

    await cursor.execute(
        """
        SELECT w.lottery_id, w.prize_id
        FROM lottery_winners w
        LEFT JOIN lottery_prizes p
          ON p.lottery_id = w.lottery_id AND p.prize_id = w.prize_id
        WHERE p.prize_id IS NULL
        LIMIT 20
        """
    )
    conflicts = await cursor.fetchall()
    if conflicts:
        detail = ", ".join(
            f"lottery={row[0]} prize={row[1]}" for row in conflicts
        )
        raise LotterySchemaError(
            "lottery_winners 存在跨场次奖品引用，必须先人工审计: " + detail
        )
    if await _winner_prize_fk_exists(cursor):
        return
    await cursor.execute(
        "ALTER TABLE lottery_winners "
        "ADD CONSTRAINT fk_winner_prize_lottery "
        "FOREIGN KEY (lottery_id, prize_id) "
        "REFERENCES lottery_prizes (lottery_id, prize_id) "
        "ON DELETE CASCADE"
    )


async def _winner_prize_fk_exists(cursor: Any) -> bool:
    await cursor.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT CONSTRAINT_NAME
            FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'lottery_winners'
              AND REFERENCED_TABLE_NAME = 'lottery_prizes'
              AND COLUMN_NAME IN ('lottery_id', 'prize_id')
            GROUP BY CONSTRAINT_NAME
            HAVING COUNT(DISTINCT COLUMN_NAME) = 2
        ) AS composite_fk
        """
    )
    row = await cursor.fetchone()
    return bool(row and int(row[0]) > 0)


async def _create_history_table(cursor: Any) -> None:
    await cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS lottery_state_history (
            history_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            lottery_id BIGINT UNSIGNED NOT NULL,
            event_type VARCHAR(48) NOT NULL,
            previous_state VARCHAR(32) DEFAULT NULL,
            current_state VARCHAR(32) DEFAULT NULL,
            reason VARCHAR(200) DEFAULT NULL,
            actor_type VARCHAR(16) NOT NULL DEFAULT 'system',
            actor_id BIGINT UNSIGNED DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_history_lottery (lottery_id, history_id),
            FOREIGN KEY (lottery_id)
                REFERENCES lottery_events(lottery_id) ON DELETE CASCADE
        );
        """
    )


async def _create_deliveries_table(cursor: Any) -> None:
    await cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS lottery_deliveries (
            delivery_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            lottery_id BIGINT UNSIGNED NOT NULL,
            delivery_type VARCHAR(32) NOT NULL,
  dedupe_key VARCHAR(160) NOT NULL,
            target_id BIGINT UNSIGNED NOT NULL,
            part_index INT NOT NULL DEFAULT 0,
            winner_id BIGINT UNSIGNED DEFAULT NULL,
            prize_id BIGINT UNSIGNED DEFAULT NULL,
            content MEDIUMTEXT DEFAULT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            attempts INT NOT NULL DEFAULT 0,
            next_retry_at DATETIME DEFAULT NULL,
            error_code VARCHAR(64) DEFAULT NULL,
            error_message VARCHAR(500) DEFAULT NULL,
            sent_at DATETIME DEFAULT NULL,
            claimed_at DATETIME DEFAULT NULL,
            discord_message_id BIGINT UNSIGNED DEFAULT NULL,
            claim_token VARCHAR(64) DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY unique_delivery (dedupe_key),
            KEY idx_delivery_scan (status, next_retry_at),
            KEY idx_delivery_lottery (lottery_id, delivery_type),
            FOREIGN KEY (lottery_id)
                REFERENCES lottery_events(lottery_id) ON DELETE CASCADE
        );
        """
    )



async def _ensure_delivery_columns(cursor: Any) -> None:
    if not await _column_exists(cursor, "lottery_deliveries", "claimed_at"):
        await cursor.execute(
            "ALTER TABLE lottery_deliveries "
            "ADD COLUMN claimed_at DATETIME DEFAULT NULL"
        )
    if not await _column_exists(cursor, "lottery_deliveries", "content"):
        await cursor.execute(
            "ALTER TABLE lottery_deliveries "
            "ADD COLUMN content MEDIUMTEXT DEFAULT NULL"
        )


async def ensure_schema_migrations_table(pool: aiomysql.Pool) -> None:
    """供不启用 Track 的测试或工具调用，不读取业务数据。"""

    async with pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    migration_key VARCHAR(100) NOT NULL PRIMARY KEY,
                    applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
        await conn.commit()


def migration_steps() -> Sequence[str]:
    """返回迁移步骤标识，供运维核对；顺序固定。"""

    return (
        "create_lottery_base_tables",
        "extend_lottery_events",
        "ensure_lottery_indexes",
        "enforce_prize_uniqueness",
        "enforce_winner_prize_ownership",
        "create_lottery_state_history",
        "create_lottery_deliveries",
        "migrate_legacy_events",
    )
