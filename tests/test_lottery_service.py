from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from src.config import UTC_PLUS_8
from src.lottery.command import build_query_embeds
from src.lottery.models import (
    PUBLIC_LOTTERY_STATES,
    DeliveryTaskState,
    DeliveryType,
    DrawTimeType,
    LotteryEvent,
    LotteryLifecycle,
    ParticipationMode,
    RandomMode,
    LotteryConfigError,
)
from src.lottery.repository import (
    DeliveryCounts,
    DeliveryTask,
    LotteryConflict,
    LotteryNotFound,
    WinnerRecord,
)
from src.lottery.service import (
    LotteryQuery,
    LotteryService,
    normalize_quiz_payload,
)
from src.lottery.ui import QuizAnswerSelect

SETTINGS = SimpleNamespace(
 delivery_attempts=3,
    delivery_concurrency=2,
    delivery_send_timeout=1.0,
    retry_initial=1.0,
    retry_max=10.0,
    draw_attempts=3,
    draw_timeout=10.0,
    preview_ttl=3600.0,
    preview_limit=10,
)


def make_event(**overrides: Any) -> LotteryEvent:
    base: dict[str, Any] = dict(
        lottery_id=1,
        guild_id=10,
        channel_id=20,
        creator_id=30,
        lifecycle=LotteryLifecycle.FINISHED,
        participation_mode=ParticipationMode.OPEN,
        required_role_ids=(),
        min_join_days=0,
        winners_count=1,
        allow_repeat=False,
        random_mode=RandomMode.PSEUDO,
        prize_hosting_enabled=False,
        draw_type=DrawTimeType.FIXED,
        draw_duration_minutes=None,
        draw_time=datetime.datetime(2026, 4, 1, 12, 0, tzinfo=UTC_PLUS_8),
        preview_expires_at=datetime.datetime(
            2026, 4, 2, 12, 0, tzinfo=UTC_PLUS_8
        ),
    )
    base.update(overrides)
    return LotteryEvent(**base)  # type: ignore[arg-type]


def make_service(repository: Any) -> LotteryService:
    return LotteryService(
        repository,  # type: ignore[arg-type]
        lambda: SETTINGS,
        clock=lambda: datetime.datetime(
            2026, 4, 1, 12, 0,tzinfo=UTC_PLUS_8
        ),
    )


def make_task() -> DeliveryTask:
    return DeliveryTask(
        delivery_id=1,
        lottery_id=1,
        delivery_type=DeliveryType.WINNER_DM,
        dedupe_key="lottery:1:winner:w99p101:0",
        target_id=99,
        part_index=0,
        winner_id=99,
        prize_id=101,
        attempts=1,
        claim_token="token-a",
    )


class FinishRepository:
    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc = exc
        self.calls: list[tuple[int, DeliveryTaskState, dict[str, Any]]] = []

    async def finish_delivery(
        self, delivery_id: int, state: DeliveryTaskState, **kwargs: Any
    ) -> bool:
        self.calls.append((delivery_id, state, kwargs))
        if self.exc is not None:
            raise self.exc
        return True


async def test_send_success_db_failure_does_not_resend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = FinishRepository(RuntimeError("db down"))
    service = make_service(repository)
    send_calls = 0

    async def fake_render(_task: DeliveryTask) -> str:
        return "content"

    async def fake_send(
        _bot: Any, _task: DeliveryTask, _content: str
    ) -> int:
        nonlocal send_calls
        send_calls += 1
        return 123

    monkeypatch.setattr(service, "_render_delivery", fake_render)
    monkeypatch.setattr(service, "_send", fake_send)

    await service._deliver_one(None, make_task(), asyncio.Semaphore(1))

    assert send_calls == 1
    assert len(repository.calls) == 2
    assert all(state is DeliveryTaskState.SENT for _, state, _ in repository.calls)


async def test_send_timeout_becomes_unknown_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = FinishRepository()
    service = make_service(repository)

    async def fake_render(_task: DeliveryTask) -> str:
        return "content"

    async def fake_send(
        _bot: Any, _task: DeliveryTask, _content: str
    ) -> int:
        raise TimeoutError("timeout")

    monkeypatch.setattr(service, "_render_delivery", fake_render)
    monkeypatch.setattr(service, "_send", fake_send)

    await service._deliver_one(None, make_task(), asyncio.Semaphore(1))

    assert len(repository.calls) == 1
    _, state, kwargs = repository.calls[0]
    assert state is DeliveryTaskState.UNKNOWN
    assert kwargs["error_code"] == "send_outcome_unknown"


class DrawRepository:
    def __init__(self, event: LotteryEvent, exc: BaseException) -> None:
        self.event = event
        self.exc = exc
        self.fail_calls: list[tuple[Any, ...]] = []

    async def claim_draw(
        self,
        _lottery_id: int,
        _now: datetime.datetime,
        _token: str,
        max_attempts: int | None = None,
    ) -> bool:
        return True

    async def get_event(self, _lottery_id: int) -> LotteryEvent:
        return self.event

    async def load_draw_inputs(self, _lottery_id: int) -> Any:
        raise self.exc

    async def fail_draw(self, *args: Any) -> tuple[bool, int]:
        self.fail_calls.append(args)
        return False, 1


async def test_permanent_draw_conflict_stops_retry() -> None:
    event = make_event(lifecycle=LotteryLifecycle.DRAWING)
    repository = DrawRepository(event, LotteryConflict("参与人数过多"))
    service = make_service(repository)

    with pytest.raises(LotteryConflict):
        await service.draw_once(1)

    assert len(repository.fail_calls) == 1
    assert repository.fail_calls[0][5] is True


async def test_query_denies_other_guild() -> None:
    event = make_event(guild_id=10, lifecycle=LotteryLifecycle.FINISHED)

    class Repository:
        async def get_event(self, _lottery_id: int) -> LotteryEvent:
            return event

    service = make_service(Repository())

    with pytest.raises(LotteryNotFound):
        await service.query(1, 99, False, guild_id=11)


def test_can_view_event_rules() -> None:
    public = make_event(lifecycle=LotteryLifecycle.FINISHED)
    preview = make_event(lifecycle=LotteryLifecycle.PREVIEW)
    assert LotteryService.can_view_event(public, 99, False, 10)
    assert not LotteryService.can_view_event(preview, 99, False, 10)
    assert not LotteryService.can_view_event(public, 99, False, 11)
    assert LotteryService.can_view_event(preview, 30, False, 10)
    assert LotteryService.can_view_event(preview, 99, True, 11)


async def test_list_lotteries_applies_scope() -> None:
    calls: list[dict[str, Any]] = []

    class Repository:
        async def list_lotteries(
            self, statuses: Any, limit: int, offset: int, **kwargs: Any
        ) -> list[LotteryEvent]:
            calls.append(
                {
                    "statuses": statuses,
                    "limit": limit,
                    "offset": offset,
                    **kwargs,
                }
            )
            return []

    service = make_service(Repository())
    await service.list_lotteries(
        [LotteryLifecycle.FINISHED], 99, False, guild_id=10
    )
    assert calls[0]["creator_id"] == 99
    assert set(calls[0]["public_statuses"]) == set(PUBLIC_LOTTERY_STATES)

    await service.list_lotteries(
        [LotteryLifecycle.FINISHED], 99, True, guild_id=10
    )
    assert calls[1]["creator_id"] is None
    assert calls[1]["public_statuses"] is None


def test_normalize_quiz_rejects_overlong_components() -> None:
    with pytest.raises(LotteryConfigError):
        normalize_quiz_payload(
            {
                "question": "题" * 1001,
                "options": ["A", "B", "C", "D"],
                "answer": "A",
            }
        )
    with pytest.raises(LotteryConfigError):
        normalize_quiz_payload(
            {
                "question": "题目",
                "options": ["A" * 101, "B", "C", "D"],
                "answer": "A" * 101,
            }
        )


def test_quiz_select_rejects_overlong_option() -> None:
    with pytest.raises(LotteryConfigError):
        QuizAnswerSelect(1, ["A" * 101, "B", "C", "D"])


def test_query_embeds_chunk_long_winner_lines() -> None:
    event = make_event(title="长结果")
    winners = tuple(
        WinnerRecord(
            user_id=100 + index,
            prize_id=index + 1,
            prize_text="奖" * 200,
        )
        for index in range(60)
    )
    query = LotteryQuery(
        event=event,
        prizes=(),
        winners=winners,
        counts=DeliveryCounts(sent=60),
        history=(),
        entry_count=60,
        eligible_count=60,
    )
    service = make_service(SimpleNamespace())
    embeds = build_query_embeds(service, query, 0, True)
    assert len(embeds) > 1
    for embed in embeds:
        total = len(embed.title or "")
        for field in embed.fields:
            assert len(field.value or "") <= 1024
            total += len(field.name or "") + len(field.value or "")
        assert total <= 6000
    joined = "\n".join(
        field.value or "" for embed in embeds for field in embed.fields
    )
    assert sum(joined.count(f"<@{100 + index}>") for index in range(60)) == 60


async def test_list_lotteries_filters_inaccessible_channels() -> None:
    visible = make_event(lottery_id=1, channel_id=20)
    hidden = make_event(lottery_id=2, channel_id=21)

    class Repository:
        async def list_lotteries(
            self, _statuses: Any, _limit: int, _offset: int, **_kwargs: Any
        ) -> list[LotteryEvent]:
            return [visible, hidden]

    service = make_service(Repository())
    events = await service.list_lotteries(
        [LotteryLifecycle.FINISHED],
        99,
        False,
        guild_id=10,
        can_access_channel=lambda channel_id: channel_id == 20,
    )

    assert [event.lottery_id for event in events] == [1]


async def test_list_lotteries_reads_requested_page_offset() -> None:
    seen: list[tuple[int, int]] = []
    target = make_event(lottery_id=301, channel_id=20)

    class Repository:
        async def list_lotteries(
            self, _statuses: Any, limit: int, offset: int, **_kwargs: Any
        ) -> list[LotteryEvent]:
            seen.append((limit, offset))
            return [target]

    service = make_service(Repository())
    events = await service.list_lotteries(
        [LotteryLifecycle.FINISHED],
        99,
        False,
        guild_id=10,
        limit=10,
        offset=300,
        can_access_channel=lambda _channel_id: True,
    )

    assert seen == [(10, 300)]
    assert [event.lottery_id for event in events] == [301]


async def test_query_denies_inaccessible_channel() -> None:
    event = make_event(lifecycle=LotteryLifecycle.FINISHED, channel_id=21)

    class Repository:
        async def get_event(self, _lottery_id: int) -> LotteryEvent:
            return event

    service = make_service(Repository())

    with pytest.raises(LotteryNotFound):
        await service.query(
            1,
            99,
            False,
            guild_id=10,
            can_access_channel=lambda _channel_id: False,
        )


async def test_query_allows_creator_without_channel_access() -> None:
    assert await LotteryService._channel_allowed(None, 21) is True
    service = make_service(SimpleNamespace())
    event = make_event(creator_id=99, channel_id=21)
    assert await service._can_access_event(
        event, 99, False, 10, lambda _channel_id: False
    )


def test_group_embeds_respects_message_capacity() -> None:
    import discord

    from src.lottery.command import group_embeds_by_message

    embeds = [
        discord.Embed(title="A", description="a" * 3000),
        discord.Embed(title="B", description="b" * 3000),
        discord.Embed(title="C", description="c" * 1000),
    ]
    groups = group_embeds_by_message(embeds)

    assert len(groups) == 2
    assert [embed for group in groups for embed in group] == embeds
    for group in groups:
        total = sum(
            len(embed.title or "") + len(embed.description or "")
            for embed in group
        )
        assert total <= 6000


async def test_draw_uses_persisted_facts_when_commit_is_uncertain() -> None:
    from src.lottery.models import DrawOutcome
    from src.lottery.repository import DrawFacts

    event = make_event(lifecycle=LotteryLifecycle.DRAWING)

    class Repository:
        def __init__(self) -> None:
            self.fail_calls = 0

        async def claim_draw(
            self,
            _lottery_id: int,
            _now: datetime.datetime,
            _token: str,
            max_attempts: int | None = None,
        ) -> bool:
            return True

        async def get_event(self, _lottery_id: int) -> LotteryEvent:
            return event

        async def load_draw_inputs(self, _lottery_id: int) -> Any:
            raise RuntimeError("提交结果不确定")

        async def load_draw_facts(self, _lottery_id: int) -> Any:
            return DrawFacts(
                lifecycle=LotteryLifecycle.DRAWN,
                outcome=DrawOutcome.SUCCESS,
                winners=(99,),
                delivery_count=1,
            )

        async def fail_draw(self, *_args: Any) -> Any:
            self.fail_calls += 1
            return False, 1

    repository = Repository()
    service = make_service(repository)

    report = await service.draw_once(1)

    assert report is not None and report.committed is True
    assert report.winners == (99,)
    assert repository.fail_calls == 0


async def test_draw_deadline_covers_input_reads() -> None:
    event = make_event(lifecycle=LotteryLifecycle.DRAWING)

    class Repository:
        def __init__(self) -> None:
            self.fail_calls = 0

        async def claim_draw(
            self,
            _lottery_id: int,
            _now: datetime.datetime,
            _token: str,
            max_attempts: int | None = None,
        ) -> bool:
            return True

        async def get_event(self, _lottery_id: int) -> LotteryEvent:
            return event

        async def load_draw_inputs(self, _lottery_id: int) -> Any:
            await asyncio.sleep(1.0)
            raise AssertionError("不应完成读取")

        async def fail_draw(self, *_args: Any) -> Any:
            self.fail_calls += 1
            return False, 1

    repository = Repository()
    service = LotteryService(
        repository,  # type: ignore[arg-type]
        lambda: SimpleNamespace(
            delivery_attempts=3,
            delivery_concurrency=2,
            delivery_send_timeout=1.0,
            retry_initial=1.0,
            retry_max=10.0,
            draw_attempts=3,
            draw_timeout=0.05,
            preview_ttl=3600.0,
            preview_limit=10,
        ),
        clock=lambda: datetime.datetime(
            2026, 4, 1, 12, 0, tzinfo=UTC_PLUS_8
        ),
    )

    with pytest.raises(RuntimeError):
        await service.draw_once(1)

    assert repository.fail_calls == 1


async def test_true_random_deadline_allows_pseudo_fallback_commit() -> None:
    from src.lottery.models import EntryRecord, Prize
    from src.lottery.repository import DrawInputs

    event = make_event(
        lifecycle=LotteryLifecycle.DRAWING,
        random_mode=RandomMode.TRUE,
        winners_count=2,
    )

    class Repository:
        def __init__(self) -> None:
            self.fail_calls = 0
            self.commit_calls = 0

        async def claim_draw(
            self,
            _lottery_id: int,
            _now: datetime.datetime,
            _token: str,
            max_attempts: int | None = None,
        ) -> bool:
            return True

        async def get_event(self, _lottery_id: int) -> LotteryEvent:
            return event

        async def load_draw_inputs(self, _lottery_id: int) -> Any:
            return DrawInputs(
                event=event,
                prizes=(Prize(1, "A"), Prize(2, "B")),
                entries=(
                    EntryRecord(99, True),
                    EntryRecord(100, True),
                ),
            )

        async def commit_draw(self, *_args: Any, **_kwargs: Any) -> bool:
            self.commit_calls += 1
            return True

        async def fail_draw(self, *_args: Any) -> Any:
            self.fail_calls += 1
            return False, 1

    async def slow_random(_minimum: int, _maximum: int) -> int:
        await asyncio.sleep(10)
        return 1

    repository = Repository()
    service = LotteryService(
        repository,  # type: ignore[arg-type]
        lambda: SimpleNamespace(
            delivery_attempts=3,
            delivery_concurrency=2,
            delivery_send_timeout=1.0,
            retry_initial=1.0,
            retry_max=10.0,
            draw_attempts=3,
            draw_timeout=1.0,
            preview_ttl=3600.0,
            preview_limit=10,
        ),
        clock=lambda: datetime.datetime(
            2026, 4, 1, 12, 0, tzinfo=UTC_PLUS_8
        ),
        random_source=slow_random,
    )

    report = await service.draw_once(1)

    assert report is not None
    assert report.used_pseudo_fallback is True
    assert report.committed is True
    assert repository.commit_calls == 1
    assert repository.fail_calls == 0


async def test_send_query_embeds_keeps_every_message_ephemeral() -> None:
    import discord

    from src.lottery.command import send_query_embeds

    class Followup:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send(self, **kwargs: Any) -> None:
            self.calls.append(kwargs)

    followup = Followup()
    interaction = SimpleNamespace(followup=followup)
    embeds = [
        discord.Embed(title="A", description="a" * 3000),
        discord.Embed(title="B", description="b" * 3000),
        discord.Embed(title="C", description="c" * 1000),
    ]

    await send_query_embeds(interaction, embeds)

    assert len(followup.calls) == 2
    assert all(call.get("ephemeral") is True for call in followup.calls)
    assert (
        sum(len(call["embeds"]) for call in followup.calls) == len(embeds)
    )

