from __future__ import annotations

import datetime
from typing import Any

import pytest

from src.config import UTC_PLUS_8
from src.lottery.models import (
    DeliveryStatus,
    DeliveryTaskState,
    DeliveryType,
    DrawTimeType,
    DrawOutcome,
    EntryDecision,
    EntryRecord,
    LegacyDisposition,
    LotteryConfigError,
    LotteryEvent,
    LotteryLifecycle,
    ParticipationMode,
    Prize,
    PrizeAssignment,
    RandomMode,
    aggregate_delivery_status,
    can_transition,
    classify_legacy_event,
    compute_retry_delay,
    decide_entry,
    delivery_key,
    is_entry_open,
    plan_prize_assignments,
    select_winners,
    should_retry,
    split_lines,
    winner_slot_sizes,
)
from src.lottery.service import (
    build_delivery_specs,
    parse_prize_input,
    select_prize_ids_by_text,
)


def make_event(**overrides: object) -> LotteryEvent:
    base: dict[str, Any] = dict(
        lottery_id=1,
        guild_id=10,
        channel_id=20,
        creator_id=30,
        lifecycle=LotteryLifecycle.ACTIVE,
        participation_mode=ParticipationMode.OPEN,
        required_role_ids=(),
        min_join_days=0,
        winners_count=2,
        allow_repeat=False,
        random_mode=RandomMode.PSEUDO,
        prize_hosting_enabled=False,
        draw_type=DrawTimeType.FIXED,
        draw_duration_minutes=None,
        draw_time=datetime.datetime(2026, 5, 1, 12, 0, tzinfo=UTC_PLUS_8),
        preview_expires_at=datetime.datetime(2026, 4, 1, 12, 0, tzinfo=UTC_PLUS_8),
    )
    base.update(overrides)
    return LotteryEvent(**base)  # type: ignore[arg-type]


def test_lifecycle_allows_expected_edges() -> None:
    assert can_transition(LotteryLifecycle.PREVIEW, LotteryLifecycle.PUBLISHING)
    assert can_transition(LotteryLifecycle.PUBLISHING, LotteryLifecycle.ACTIVE)
    assert can_transition(LotteryLifecycle.ACTIVE, LotteryLifecycle.DRAWING)
    assert can_transition(LotteryLifecycle.DRAWING, LotteryLifecycle.DRAWN)
    assert can_transition(LotteryLifecycle.DRAWN, LotteryLifecycle.DELIVERING)
    assert can_transition(LotteryLifecycle.DELIVERING, LotteryLifecycle.FINISHED)
    assert can_transition(LotteryLifecycle.ERROR, LotteryLifecycle.DRAWING)
    assert can_transition(LotteryLifecycle.FINISHED, LotteryLifecycle.FINISHED)


def test_lifecycle_rejects_illegal_edges() -> None:
    assert not can_transition(LotteryLifecycle.PREVIEW, LotteryLifecycle.ACTIVE)
    assert not can_transition(LotteryLifecycle.ACTIVE, LotteryLifecycle.DRAWN)
    assert not can_transition(LotteryLifecycle.DRAWING, LotteryLifecycle.ACTIVE)
    assert not can_transition(LotteryLifecycle.DRAWN, LotteryLifecycle.DRAWING)
    assert not can_transition(LotteryLifecycle.FINISHED, LotteryLifecycle.DELIVERING)
    assert not can_transition(LotteryLifecycle.CANCELLED, LotteryLifecycle.PREVIEW)


def test_entry_deadline_is_strictly_before_draw_time() -> None:
    draw_time = datetime.datetime(2026, 5, 1, 12, 0, tzinfo=UTC_PLUS_8)
    before = draw_time - datetime.timedelta(seconds=1)
    assert is_entry_open(LotteryLifecycle.ACTIVE, draw_time, before)
    assert not is_entry_open(LotteryLifecycle.ACTIVE, draw_time, draw_time)
    assert not is_entry_open(
        LotteryLifecycle.DRAWING, draw_time, before
    )
    assert not is_entry_open(
        LotteryLifecycle.ACTIVE,
        draw_time,
        draw_time + datetime.timedelta(seconds=1),
    )


def test_entry_first_answer_cannot_be_overwritten() -> None:
    assert decide_entry(None, True) is EntryDecision.ACCEPTED
    assert (
        decide_entry(EntryRecord(1, True), False)
        is EntryDecision.ALREADY_ACCEPTED
    )
    assert (
        decide_entry(EntryRecord(1, False), True)
        is EntryDecision.ALREADY_REJECTED
    )


def test_winner_slot_sizes_respect_allow_repeat() -> None:
    assert winner_slot_sizes(3, 5, False) == (3, 2, 1)
    assert winner_slot_sizes(3, 5, True) == (3, 3, 3, 3, 3)
    assert winner_slot_sizes(0, 2, False) == ()
    assert winner_slot_sizes(2, 0, False) == ()


def test_select_winners_without_repeat_uses_each_candidate_once() -> None:
    winners = select_winners([10, 20, 30], 2, False, [0, 0])
    assert winners == [10, 20]
    assert len(winners) == len(set(winners))


def test_select_winners_with_repeat_allows_same_user() -> None:
    winners = select_winners([10, 20], 2, True, [0, 0])
    assert winners == [10, 10]


def test_select_winners_deduplicates_candidates() -> None:
    winners = select_winners([10, 10, 20], 2, False, [0, 0])
    assert winners == [10, 20]


def test_select_winners_rejects_out_of_range_index() -> None:
    with pytest.raises(LotteryConfigError):
        select_winners([10, 20], 1, False, [5])


def test_prize_assignment_keeps_prize_instances_unique() -> None:
    prizes = (Prize(101, "A"), Prize(102, "B"), Prize(103, "C"))
    assignments = plan_prize_assignments([1, 1], prizes)
    assert [item.prize_id for item in assignments] == [101, 102]
    assert len({item.prize_id for item in assignments}) == 2


def test_prize_assignment_stops_when_prizes_run_out() -> None:
    assignments = plan_prize_assignments([1, 2, 3], [Prize(101, "A")])
    assert len(assignments) == 1
    assert assignments[0].winner_user_id == 1


def test_aggregate_delivery_status() -> None:
    assert aggregate_delivery_status([]) is DeliveryStatus.NOT_APPLICABLE
    assert (
        aggregate_delivery_status([DeliveryTaskState.PENDING])
        is DeliveryStatus.PROCESSING
    )
    assert (
        aggregate_delivery_status([DeliveryTaskState.SENT])
        is DeliveryStatus.SUCCESS
    )
    assert (
        aggregate_delivery_status(
            [DeliveryTaskState.SENT, DeliveryTaskState.FAILED]
        )
        is DeliveryStatus.PARTIAL_FAILURE
    )
    assert (
        aggregate_delivery_status([DeliveryTaskState.FAILED])
        is DeliveryStatus.FAILED
    )
    assert (
        aggregate_delivery_status(
            [DeliveryTaskState.SENT, DeliveryTaskState.UNKNOWN]
        )
        is DeliveryStatus.UNKNOWN
    )
    assert (
        aggregate_delivery_status([DeliveryTaskState.SKIPPED])
        is DeliveryStatus.SUCCESS
    )


def test_retry_delay_is_bounded_and_grows() -> None:
    assert compute_retry_delay(1, 5.0, 300.0) == 5.0
    assert compute_retry_delay(2, 5.0, 300.0) == 10.0
    assert compute_retry_delay(3, 5.0, 300.0) == 20.0
    assert compute_retry_delay(20, 5.0, 300.0) == 300.0
    with pytest.raises(ValueError):
        compute_retry_delay(1, 10.0, 5.0)
    assert should_retry(1, 5)
    assert not should_retry(5, 5)
    assert not should_retry(1, 5, permanent=True)


def test_legacy_status_classification() -> None:
    assert (
        classify_legacy_event("preview", False, False, False)
        is LegacyDisposition.KEEP
    )
    assert (
        classify_legacy_event("preview", False, False, True)
        is LegacyDisposition.CANCEL
    )
    assert (
        classify_legacy_event("active", False, False, False)
        is LegacyDisposition.KEEP
    )
    assert (
        classify_legacy_event("active", True, False, False)
        is LegacyDisposition.ISOLATE
    )
    assert (
        classify_legacy_event("active", False, True, False)
        is LegacyDisposition.ISOLATE
    )
    assert (
        classify_legacy_event("drawing", False, True, False)
        is LegacyDisposition.ISOLATE
    )
    assert (
        classify_legacy_event("finished", True, True, False)
        is LegacyDisposition.KEEP
    )
    assert (
        classify_legacy_event("cancelled", False, True, False)
        is LegacyDisposition.KEEP
    )
    assert (
        classify_legacy_event("unexpected", False, False, False)
        is LegacyDisposition.ISOLATE
    )


def test_split_lines_is_monotonic_and_bounded() -> None:
    chunks = split_lines(["a", "b", "c"], limit=3)
    assert chunks == ["a\nb", "c"]
    assert all(len(chunk) <= 3 for chunk in chunks)
    long_chunks = split_lines(["abcdef"], limit=3)
    assert long_chunks == ["abc", "def"]
    assert split_lines([], limit=10) == []


def test_delivery_key_is_stable_and_distinguishes_parts() -> None:
    first = delivery_key(
        1, DeliveryType.CHANNEL_ANNOUNCEMENT, target_id=20, part_index=0
    )
    second = delivery_key(
        1, DeliveryType.CHANNEL_ANNOUNCEMENT, target_id=20, part_index=1
    )
    assert first == delivery_key(
        1, DeliveryType.CHANNEL_ANNOUNCEMENT, target_id=20, part_index=0
    )
    assert first != second
    assert "winner" not in first


def test_delivery_specs_are_deterministic_and_hide_hosted_prizes() -> None:
    event = make_event(prize_hosting_enabled=True)
    winners = [(1, 101, "机密奖品"), (2, 102, "公开奖品")]
    from src.lottery.repository import WinnerRecord

    winner_records = tuple(
        WinnerRecord(user_id=item[0], prize_id=item[1], prize_text=item[2])
        for item in winners
    )
    prizes = (Prize(101, "机密奖品"), Prize(102, "公开奖品"))
    first = build_delivery_specs(event, winner_records, prizes)
    second = build_delivery_specs(event, winner_records, prizes)
    assert [item.dedupe_key for item in first] == [
        item.dedupe_key for item in second
    ]
    announcements = [
        item
        for item in first
        if item.delivery_type is DeliveryType.CHANNEL_ANNOUNCEMENT
    ]
    assert announcements
    assert "机密奖品" not in announcements[0].content
    assert "托管奖品" in announcements[0].content
    dms = [
        item for item in first if item.delivery_type is DeliveryType.WINNER_DM
    ]
    assert len(dms) == 2
    assert "机密奖品" in dms[0].content
    assert all("公开奖品" not in item.content for item in dms if item.prize_id == 101)


def test_delivery_specs_without_eligible_entries() -> None:
    event = make_event(lifecycle=LotteryLifecycle.DRAWN, draw_outcome=DrawOutcome.NO_ELIGIBLE_ENTRIES)
    specs = build_delivery_specs(event, (), ())
    announcements = [
        item
        for item in specs
        if item.delivery_type is DeliveryType.CHANNEL_ANNOUNCEMENT
    ]
    assert "没有符合条件的参与者" in announcements[0].content
    summaries = [
        item
        for item in specs
        if item.delivery_type is DeliveryType.CREATOR_SUMMARY
    ]
    assert "本次没有中奖者" in summaries[0].content


def test_parse_prize_input_supports_counts_and_validates() -> None:
    assert parse_prize_input("A:::2\nB") == ["A", "A", "B"]
    with pytest.raises(LotteryConfigError):
        parse_prize_input("")
    with pytest.raises(LotteryConfigError):
        parse_prize_input("A:::0")
    with pytest.raises(LotteryConfigError):
        parse_prize_input("A:::abc")


def test_select_prize_ids_by_text_matches_instances() -> None:
    prizes = (Prize(1, "A"), Prize(2, "A"), Prize(3, "B"))
    assert select_prize_ids_by_text(prizes, "A:::1") == [1]
    assert select_prize_ids_by_text(prizes, "A") == [1, 2]
    with pytest.raises(LotteryConfigError):
        select_prize_ids_by_text(prizes, "C")


def test_native_event_time_is_treated_as_utc() -> None:
    row = {
        "lottery_id": 1,
        "guild_id": 2,
        "channel_id": 3,
        "creator_id": 4,
        "status": "active",
        "participation_mode": "open",
        "required_role_ids": "[]",
        "min_join_days": 0,
        "winners_count": 1,
        "allow_repeat": False,
        "random_mode": "true",
        "prize_hosting_enabled": False,
        "draw_type": "fixed",
        "draw_duration_minutes": None,
        "draw_time": datetime.datetime(2026, 5, 1, 0, 0),
        "preview_expires_at": datetime.datetime(2026, 5, 1, 0, 0),
        "data_origin": "native",
    }
    event = LotteryEvent.from_row(row)
    assert event.draw_time_utc8.hour == 8
    assert event.draw_time_utc8.tzinfo is UTC_PLUS_8


def test_legacy_event_time_is_treated_as_utc_plus_8() -> None:
    row = {
        "lottery_id": 1,
        "guild_id": 2,
        "channel_id": 3,
        "creator_id": 4,
        "status": "active",
        "participation_mode": "open",
        "required_role_ids": "[]",
        "min_join_days": 0,
        "winners_count": 1,
        "allow_repeat": False,
        "random_mode": "true",
        "prize_hosting_enabled": False,
        "draw_type": "fixed",
        "draw_duration_minutes": None,
        "draw_time": datetime.datetime(2026, 5, 1, 0, 0),
        "preview_expires_at": datetime.datetime(2026, 5, 1, 0, 0),
        "data_origin": "legacy",
    }
    event = LotteryEvent.from_row(row)
    assert event.draw_time_utc8.hour == 0
    assert event.draw_time_utc8.tzinfo is UTC_PLUS_8


def test_assignment_type_is_usable_for_mapping() -> None:
    assignment = PrizeAssignment(winner_user_id=1, prize_id=2, prize_text="A")
    assert assignment.winner_user_id == 1
