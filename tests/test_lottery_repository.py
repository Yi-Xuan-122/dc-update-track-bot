from __future__ import annotations

import datetime
from typing import Any, Sequence

import pytest

from src.config import UTC_PLUS_8
from src.lottery.models import (
    DeliverySpec,
    DeliveryType,
    DrawOutcome,
    DrawTimeType,
    EntryDecision,
    LotteryConfig,
    LotteryLifecycle,
    ParticipationMode,
    PrizeAssignment,
    RandomMode,
)
from src.lottery.repository import (
    LotteryConflict,
    LotteryRepository,
    persist_event_time,
    schedule_time_sql,
    stored_event_time,
)
from tests.lottery_fakes import FakeDatabase, ScriptedCursor, make_event_row


def utc8(hour: int, minute: int = 0, day: int = 1) -> datetime.datetime:
    return datetime.datetime(
        2026, 4, day, hour, minute, tzinfo=UTC_PLUS_8
    )


def make_repo(
    cursor: ScriptedCursor,
) -> tuple[LotteryRepository, FakeDatabase]:
    database = FakeDatabase(cursor)
    return LotteryRepository(database), database  # type: ignore[arg-type]


def make_spec(key: str = "lottery:1:announcement:t20:0") -> DeliverySpec:
    return DeliverySpec(
        dedupe_key=key,
        delivery_type=DeliveryType.CHANNEL_ANNOUNCEMENT,
        target_id=20,
        part_index=0,
        content="结果",
    )


async def test_add_prizes_uses_dict_cursor_and_alias() -> None:
    row = make_event_row(
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
        draw_time=datetime.datetime(2026, 5, 1, 0, 0),
    )
    cursor = ScriptedCursor(
        True, one_results=[row, {"prize_count": 1}]
    )
    repository, database = make_repo(cursor)

    count = await repository.add_prizes(
        1, 30, ["奖品A"], now=utc8(12)
    )

    assert count == 1
    assert database.dict_modes == [True]
    assert database.commits == 1
    assert any(
        "INSERT INTO lottery_prizes" in sql for sql, _ in cursor.executed
    )


async def test_begin_publish_uses_dict_cursor_and_next_index_alias() -> None:
    row = make_event_row(
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
        draw_time=datetime.datetime(2026, 5, 1, 0, 0),
    )
    cursor = ScriptedCursor(
        True,
        one_results=[
            row,
            {"prize_count": 1},
            {"next_index": 0},
        ],
    )
    repository, database = make_repo(cursor)

    intent = await repository.begin_publish(1, 30, 1, utc8(12))

    assert intent.entry_index == 0
    assert intent.config_version == 1
    assert database.dict_modes == [True]
    assert any(
        "AS next_index" in sql for sql, _ in cursor.executed
    )


async def test_commit_draw_uses_aggregate_aliases_and_claim_token() -> None:
    row = make_event_row(status="drawing", claim_token="token-a")
    cursor = ScriptedCursor(
        True,
        one_results=[
            row,
            {"winner_count": 0},
            {"prize_count": 1},
        ],
    )
    repository, database = make_repo(cursor)
    assignment = PrizeAssignment(
        winner_user_id=99, prize_id=101, prize_text="奖品A"
    )

    committed = await repository.commit_draw(
        1,
        "token-a",
        [assignment],
        DrawOutcome.SUCCESS,
        "pseudo",
        [make_spec()],
        utc8(12),
    )

    assert committed is True
    assert database.commits == 1
    assert any(
        "INSERT INTO lottery_winners" in sql for sql, _ in cursor.executed
    )
    assert any(
        "INSERT IGNORE INTO lottery_deliveries" in sql
        for sql, _ in cursor.executed
    )


async def test_commit_draw_rejects_stale_claim_token() -> None:
    row = make_event_row(status="drawing", claim_token="token-new")
    cursor = ScriptedCursor(True, one_results=[row])
    repository, database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.commit_draw(
            1,
            "token-old",
            [],
            DrawOutcome.SUCCESS,
            "pseudo",
            [],
            utc8(12),
        )

    assert database.rollbacks == 1
    assert not any(
        "INSERT INTO lottery_winners" in sql for sql, _ in cursor.executed
    )


async def test_fail_draw_ignores_stale_claim_token() -> None:
    row = make_event_row(
        status="drawing", claim_token="token-new", retry_count=2
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, database = make_repo(cursor)

    scheduled, attempts = await repository.fail_draw(
        1,
        "token-old",
        "draw_failed",
        "draw",
        "失败",
        False,
        utc8(12),
        5,
        1.0,
    )

    assert scheduled is False
    assert attempts == 2
    assert not any(
        "UPDATE lottery_events" in sql for sql, _ in cursor.executed
    )


async def test_expire_preview_uses_dict_cursor_and_stored_time() -> None:
    row = make_event_row(
        preview_expires_at=datetime.datetime(2026, 4, 1, 0, 0)
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, database = make_repo(cursor)

    expired = await repository.expire_preview(1, utc8(12, day=2))

    assert expired is True
    assert database.dict_modes == [True]
    assert any(
        "DELETE FROM lottery_preview_queue" in sql
        for sql, _ in cursor.executed
    )


async def test_recover_error_uses_preview_queue_and_expiry() -> None:
    row = make_event_row(
        status="error",
        error_stage="publish",
        draw_outcome="pending",
        preview_expires_at=datetime.datetime(2026, 4, 1, 0, 0),
    )
    cursor = ScriptedCursor(
        True,
        one_results=[
            row,
            {"winner_count": 0},
            {"delivery_count": 0},
        ],
    )
    repository, database = make_repo(cursor)

    await repository.recover_error(
        1,
        LotteryLifecycle.PREVIEW,
        30,
        utc8(12),
        "管理员恢复",
        3600.0,
        confirmed=True,
    )

    assert database.commits == 1
    assert any(
        "INSERT INTO lottery_preview_queue" in sql
        for sql, _ in cursor.executed
    )
    assert any(
        "preview_expires_at = %s" in sql for sql, _ in cursor.executed
    )


def test_schedule_sql_normalizes_legacy_rows() -> None:
    expression = schedule_time_sql("draw_time")
    assert "data_origin = 'legacy'" in expression
    assert "DATE_SUB(draw_time, INTERVAL 8 HOUR)" in expression


def test_persist_event_time_keeps_legacy_storage_basis() -> None:
    value = utc8(20)
    assert persist_event_time(value, legacy=False) == datetime.datetime(
        2026, 4, 1, 12, 0
    )
    assert persist_event_time(value, legacy=True) == datetime.datetime(
        2026, 4, 1, 20, 0
    )


def test_stored_event_time_interprets_both_sources() -> None:
    native = make_event_row(
        draw_time=datetime.datetime(2026, 4, 1, 12, 0),
        data_origin="native",
    )
    legacy = make_event_row(
        draw_time=datetime.datetime(2026, 4, 1, 20, 0),
        data_origin="legacy",
    )
    assert stored_event_time(native, "draw_time") == utc8(20)
    assert stored_event_time(legacy, "draw_time") == utc8(20)



async def test_recover_stale_sending_isolates_old_claims() -> None:
    cursor = ScriptedCursor(False, write_rowcount=2)
    repository, database = make_repo(cursor)

    recovered = await repository.recover_stale_sending(utc8(12), 0.0)

    assert recovered == 2
    assert database.dict_modes == [False]
    sql = cursor.executed[0][0]
    assert "send_outcome_unknown" in sql
    assert "claimed_at IS NULL OR claimed_at <=" in sql


async def test_begin_publish_rejects_changed_config_version() -> None:
    row = make_event_row(
        config_version=2,
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.begin_publish(1, 30, 1, utc8(12))

    assert database.rollbacks == 1


async def test_begin_publish_rejects_insufficient_prizes() -> None:
    row = make_event_row(
        winners_count=2,
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(
        True, one_results=[row, {"prize_count": 1}]
    )
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.begin_publish(1, 30, 1, utc8(12))


async def test_begin_publish_rejects_expired_preview() -> None:
    row = make_event_row(
        preview_expires_at=datetime.datetime(2026, 4, 1, 0, 0)
    )
    cursor = ScriptedCursor(
        True, one_results=[row, {"prize_count": 1}]
    )
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.begin_publish(1, 30, 1, utc8(12))


async def test_begin_publish_uses_transaction_draw_time() -> None:
    row = make_event_row(
        draw_type="duration",
        draw_duration_minutes=10,
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(
        True,
        one_results=[row, {"prize_count": 1}, {"next_index": 1}],
    )
    repository, _database = make_repo(cursor)

    intent = await repository.begin_publish(1, 30, 1, utc8(12))

    assert intent.draw_time == utc8(12, 10)
    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "UPDATE lottery_events SET draw_time" in sql
    )
    assert update[1][0] == datetime.datetime(2026, 4, 1, 4, 10)


async def test_recover_error_rejects_unverified_migration() -> None:
    row = make_event_row(
        status="error", error_stage="migration", draw_outcome="unknown"
    )
    cursor = ScriptedCursor(
        True,
        one_results=[row, {"winner_count": 0}, {"delivery_count": 0}],
    )
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.recover_error(
            1, LotteryLifecycle.DRAWING, 30, utc8(12), "恢复", 3600.0
        )


async def test_recover_error_rejects_committed_draw_without_winners() -> None:
    row = make_event_row(
        status="error",
        error_stage="draw",
        draw_outcome="failed",
        draw_committed_at=datetime.datetime(2026, 4, 1, 0, 0),
    )
    cursor = ScriptedCursor(
        True,
        one_results=[row, {"winner_count": 0}, {"delivery_count": 0}],
    )
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.recover_error(
            1, LotteryLifecycle.DRAWING, 30, utc8(12), "恢复", 3600.0
        )


async def test_recover_error_allows_failed_draw_without_result() -> None:
    row = make_event_row(
        status="error", error_stage="draw", draw_outcome="failed"
    )
    cursor = ScriptedCursor(
        True,
        one_results=[row, {"winner_count": 0}, {"delivery_count": 0}],
    )
    repository, _database = make_repo(cursor)

    await repository.recover_error(
        1, LotteryLifecycle.DRAWING, 30, utc8(12), "恢复", 3600.0
    )

    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "next_retry_at = %s" in sql
    )
    assert update[1][2] == datetime.datetime(2026, 4, 1, 4, 0)


async def test_try_enter_rechecks_deadline_after_lock() -> None:
    row = make_event_row(
        status="active",
        draw_time=datetime.datetime(2026, 4, 1, 0, 0),
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.try_enter(
            1,
            99,
            True,
            utc8(7, 59),
            10,
            20,
            clock=lambda: utc8(8),
        )

    assert not any(
        "INSERT INTO lottery_entries" in sql for sql, _ in cursor.executed
    )


async def test_try_enter_accepts_before_deadline_with_fresh_clock() -> None:
    row = make_event_row(
        status="active",
        draw_time=datetime.datetime(2026, 4, 1, 0, 0),
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    decision, record = await repository.try_enter(
        1,
        99,
        True,
        utc8(7, 0),
        10,
        20,
        clock=lambda: utc8(7, 59),
    )

    assert decision is EntryDecision.ACCEPTED
    assert record is not None and record.user_id == 99


async def test_begin_delivery_does_not_reinitialize_existing_plan() -> None:
    row = make_event_row(status="delivering")
    cursor = ScriptedCursor(
        True,
        one_results=[row, {"delivery_count": 3}],
    )
    repository, _database = make_repo(cursor)

    started = await repository.begin_delivery(1, [make_spec()])

    assert started is False
    assert not any(
        "INSERT IGNORE INTO lottery_deliveries" in sql
        for sql, _ in cursor.executed
    )


async def test_list_due_draw_ids_normalizes_legacy_time() -> None:
    cursor = ScriptedCursor(False, all_results=[[(1,)]])
    repository, _database = make_repo(cursor)

    ids = await repository.list_due_draw_ids(utc8(12), 10)

    assert ids == [1]
    assert "DATE_SUB(draw_time, INTERVAL 8 HOUR)" in cursor.executed[0][0]



async def test_begin_publish_legacy_duration_uses_utc8_storage() -> None:
    row = make_event_row(
        data_origin="legacy",
        draw_type="duration",
        draw_duration_minutes=10,
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(
        True,
        one_results=[row, {"prize_count": 1}, {"next_index": 0}],
    )
    repository, _database = make_repo(cursor)

    intent = await repository.begin_publish(1, 30, 1, utc8(12))

    assert intent.draw_time == utc8(12, 10)
    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "UPDATE lottery_events SET draw_time" in sql
    )
    assert update[1][0] == datetime.datetime(2026, 4, 1, 12, 10)


async def test_expire_preview_legacy_uses_utc8_stored_time() -> None:
    row = make_event_row(
        data_origin="legacy",
        preview_expires_at=datetime.datetime(2026, 4, 1, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    expired = await repository.expire_preview(1, utc8(1))

    assert expired is True


def make_config() -> LotteryConfig:
    return LotteryConfig(
        title=None,
        participation_mode=ParticipationMode.OPEN,
        required_role_ids=(),
        min_join_days=0,
        winners_count=1,
        allow_repeat=False,
        random_mode=RandomMode.PSEUDO,
        draw_type=DrawTimeType.FIXED,
        draw_time=utc8(20),
        draw_duration_minutes=None,
    )


async def test_update_preview_config_rejects_expired_preview() -> None:
    row = make_event_row(
        preview_expires_at=datetime.datetime(2026, 4, 1, 0, 0)
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.update_preview_config(
            1, 30, make_config(), False, now=utc8(12)
        )

    assert not any(
        "UPDATE lottery_events" in sql for sql, _ in cursor.executed
    )


async def test_add_prizes_rejects_expired_preview() -> None:
    row = make_event_row(
        preview_expires_at=datetime.datetime(2026, 4, 1, 0, 0)
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.add_prizes(1, 30, ["奖品A"], now=utc8(12))

    assert not any(
        "INSERT INTO lottery_prizes" in sql for sql, _ in cursor.executed
    )



async def test_update_preview_legacy_preserves_utc8_storage() -> None:
    row = make_event_row(
        data_origin="legacy",
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    await repository.update_preview_config(
        1, 30, make_config(), False, now=utc8(12)
    )

    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "UPDATE lottery_events" in sql and "draw_time = %s" in sql
    )
    assert update[1][9] == datetime.datetime(2026, 4, 1, 20, 0)




async def test_recover_uncertain_publish_requires_confirmation() -> None:
    row = make_event_row(
        status="error",
        error_stage="publish",
        error_code="publish_confirm_failed",
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(
        True,
        one_results=[row, {"winner_count": 0}, {"delivery_count": 0}],
    )
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.recover_error(
            1, LotteryLifecycle.PREVIEW, 30, utc8(12), "恢复", 3600.0
        )


async def test_recover_confirmed_publish_restores_preview() -> None:
    row = make_event_row(
        status="error",
        error_stage="publish",
        error_code="publish_confirm_failed",
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(
        True,
        one_results=[row, {"winner_count": 0}, {"delivery_count": 0}],
    )
    repository, _database = make_repo(cursor)

    await repository.recover_error(
        1,
        LotteryLifecycle.PREVIEW,
        30,
        utc8(12),
        "已人工核对频道",
        3600.0,
        confirmed=True,
    )

    assert any(
        "INSERT INTO lottery_preview_queue" in sql
        for sql, _ in cursor.executed
    )



async def test_fail_draw_permanent_marks_error_outcome() -> None:
    row = make_event_row(
        status="drawing", claim_token="token-a", retry_count=1
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    scheduled, attempts = await repository.fail_draw(
        1,
        "token-a",
        "draw_failed",
        "draw",
        "配置永久错误",
        True,
        utc8(12),
        5,
        1.0,
    )

    assert scheduled is False
    assert attempts == 2
    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "draw_outcome = %s" in sql
    )
    assert update[1][5] == "failed"


async def test_fail_draw_transient_schedules_retry() -> None:
    row = make_event_row(
        status="drawing", claim_token="token-a", retry_count=0
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    scheduled, attempts = await repository.fail_draw(
        1,
        "token-a",
        "draw_failed",
        "draw",
        "临时故障",
        False,
        utc8(12),
        5,
        5.0,
    )

    assert scheduled is True
    assert attempts == 1
    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "next_retry_at = %s" in sql
    )
    assert update[1][2] == datetime.datetime(2026, 4, 1, 4, 0, 5)


async def test_drawn_delivery_starts_committed_plan_without_insert() -> None:
    row = make_event_row(status="drawn")
    cursor = ScriptedCursor(
        True, one_results=[row, {"delivery_count": 2}]
    )
    repository, _database = make_repo(cursor)

    started = await repository.begin_delivery(
        1, [make_spec("lottery:1:announcement:t20:99")]
    )

    assert started is True
    assert not any(
        "INSERT IGNORE INTO lottery_deliveries" in sql
        for sql, _ in cursor.executed
    )
    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "delivery_status = %s" in sql
    )
    assert update[1][0] == "processing"


async def test_drawn_missing_plan_is_isolated_not_rebuilt() -> None:
    row = make_event_row(status="drawn")
    cursor = ScriptedCursor(True, one_results=[row, {"delivery_count": 0}])
    repository, _database = make_repo(cursor)

    started = await repository.begin_delivery(1, [make_spec()])

    assert started is True
    assert not any(
        "INSERT IGNORE INTO lottery_deliveries" in sql
        for sql, _ in cursor.executed
    )
    assert any(
        "delivery_plan_missing" in str(params)
        for _sql, params in cursor.executed
    )


async def test_missing_plan_failure_survives_delivery_aggregation() -> None:
    drawn = make_event_row(status="drawn")
    delivering = make_event_row(
        status="delivering",
        delivery_status="failed",
        error_code="delivery_plan_missing",
        error_stage="delivery",
    )
    cursor = ScriptedCursor(
        True,
        one_results=[drawn, {"delivery_count": 0}, delivering],
        all_results=[[]],
    )
    repository, _database = make_repo(cursor)

    await repository.begin_delivery(1, [make_spec()])
    aggregate = await repository.refresh_delivery_status(1, utc8(12))

    assert aggregate.value == "failed"
    lifecycle_updates = [
        (sql, params)
        for sql, params in cursor.executed
        if "SET status = %s, state_version = state_version + 1" in sql
    ]
    lifecycle_update = lifecycle_updates[-1]
    assert lifecycle_update[1][0] == "finished"
    assert lifecycle_update[1][1] == "delivery_plan_missing"
    assert lifecycle_update[1][2] == "delivery"
    assert any(
        "UPDATE lottery_events SET finished_at" in sql
        for sql, _ in cursor.executed
    )
    assert not any(
        "UPDATE lottery_events SET delivery_status = %s" in sql
        and params[0] == "not_applicable"
        for sql, params in cursor.executed
    )


class EntryPublicationCursor(ScriptedCursor):
    """按 UPDATE 的截止时间条件模拟行级隔离。"""

    def __init__(self, event_row: dict[str, Any], records: list[dict[str, Any]]) -> None:
        super().__init__(True, one_results=[event_row])
        self.records = records

    async def execute(self, sql: str, params: Sequence[Any] | None = None) -> None:
        normalized = " ".join(str(sql).split())
        self.executed.append((normalized, tuple(params or ())))
        if normalized.startswith("UPDATE lottery_deliveries"):
            values = tuple(params or ())
            target = values[0]
            lottery_id = values[1]
            delivery_type = values[2]
            statuses = set(values[3:6])
            cutoff = values[6]
            affected = 0
            for record in self.records:
                if (
                    record["lottery_id"] == lottery_id
                    and record["delivery_type"] == delivery_type
                    and record["status"] in statuses
                    and record["updated_at"] <= cutoff
                ):
                    record["status"] = target
                    affected += 1
            self.rowcount = affected
            return
        self.rowcount = (
            1
            if normalized.startswith(("INSERT", "UPDATE", "DELETE"))
            else 0
        )


async def test_isolate_only_expired_entry_publication() -> None:
    event_row = make_event_row(status="active")
    old_record = {
        "lottery_id": 1,
        "delivery_type": DeliveryType.ENTRY_PUBLICATION.value,
        "status": "pending",
        "updated_at": datetime.datetime(2026, 4, 1, 3, 0),
    }
    new_record = {
        "lottery_id": 1,
        "delivery_type": DeliveryType.ENTRY_PUBLICATION.value,
        "status": "pending",
        "updated_at": datetime.datetime(2026, 4, 1, 3, 59, 30),
    }
    cursor = EntryPublicationCursor(event_row, [old_record, new_record])
    repository = LotteryRepository(
        FakeDatabase(cursor)  # type: ignore[arg-type]
    )

    isolated = await repository.isolate_stale_entry_publication(
        1, utc8(12), 60.0
    )

    assert isolated is True
    assert old_record["status"] == "unknown"
    assert new_record["status"] == "pending"



async def test_begin_publish_rechecks_expiry_after_lock() -> None:
    row = make_event_row(
        preview_expires_at=datetime.datetime(2026, 4, 1, 4, 0)
    )
    cursor = ScriptedCursor(True, one_results=[row, {"prize_count": 1}])
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.begin_publish(
            1, 30, 1, utc8(11, 59), clock=lambda: utc8(12, 1)
        )

    assert not any(
        "INSERT INTO lottery_deliveries" in sql
        for sql, _ in cursor.executed
    )


async def test_update_preview_rechecks_expiry_after_lock() -> None:
    row = make_event_row(
        preview_expires_at=datetime.datetime(2026, 4, 1, 4, 0)
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.update_preview_config(
            1,
            30,
            make_config(),
            False,
            now=utc8(11, 59),
            clock=lambda: utc8(12, 1),
        )

    assert not any(
        "UPDATE lottery_events" in sql for sql, _ in cursor.executed
    )


async def test_claim_draw_exhausts_persisted_attempt_budget() -> None:
    row = make_event_row(
        status="drawing",
        retry_count=4,
        draw_attempt=5,
        claim_token="old",
        draw_time=datetime.datetime(2026, 4, 1, 4, 0),
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _ = make_repo(cursor)

    claimed = await repository.claim_draw(
        1, utc8(12), "new-token", max_attempts=5
    )

    assert claimed is False
    assert any(
        "draw_attempts_exhausted" in str(params)
        for _sql, params in cursor.executed
    )


async def test_claim_draw_counts_interrupted_attempt() -> None:
    row = make_event_row(
        status="drawing",
        retry_count=1,
        draw_attempt=1,
        claim_token="old",
        draw_time=datetime.datetime(2026, 4, 1, 4, 0),
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    claimed = await repository.claim_draw(
        1, utc8(12), "new-token", max_attempts=5
    )

    assert claimed is True
    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "claim_token = %s" in sql and "draw_attempt = %s" in sql
    )
    assert update[1][1] == 2


async def test_next_wake_at_ignores_entry_publication() -> None:
    cursor = ScriptedCursor(False, one_results=[(None,)])
    repository, _database = make_repo(cursor)

    await repository.next_wake_at(120.0)

    sql = cursor.executed[0][0]
    assert "delivery_type IN" in sql


async def test_isolate_stale_entry_publication_keeps_lifecycle() -> None:
    row = make_event_row(status="active")
    cursor = ScriptedCursor(True, one_results=[row], write_rowcount=1)
    repository, _database = make_repo(cursor)

    isolated = await repository.isolate_stale_entry_publication(
        1, utc8(12), 60.0
    )

    assert isolated is True
    update = next(
        (sql, params)
        for sql, params in cursor.executed
        if "UPDATE lottery_deliveries" in sql
    )
    assert "COALESCE(claimed_at, updated_at, created_at) <= %s" in update[0]
    assert update[1][-1] == datetime.datetime(2026, 4, 1, 3, 59)
    assert not any(
        "SET status = %s, state_version = state_version + 1" in sql
        for sql, _ in cursor.executed
    )




async def test_update_preview_rejects_stale_config_version() -> None:
    row = make_event_row(
        config_version=2,
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, _database = make_repo(cursor)

    with pytest.raises(LotteryConflict):
        await repository.update_preview_config(
            1,
            30,
            make_config(),
            False,
            now=utc8(12),
            expected_config_version=1,
        )

    assert not any(
        "UPDATE lottery_events" in sql for sql, _ in cursor.executed
    )


async def test_update_preview_accepts_matching_config_version() -> None:
    row = make_event_row(
        config_version=2,
        preview_expires_at=datetime.datetime(2026, 4, 2, 0, 0),
    )
    cursor = ScriptedCursor(True, one_results=[row])
    repository, database = make_repo(cursor)

    await repository.update_preview_config(
        1,
        30,
        make_config(),
        False,
        now=utc8(12),
        expected_config_version=2,
    )

    assert database.commits == 1
    assert any(
        "UPDATE lottery_events" in sql for sql, _ in cursor.executed
    )
