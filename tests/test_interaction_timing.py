"""Discord Interaction 首次响应时序的回归测试。"""
# pyright: reportArgumentType=false, reportAttributeAccessIssue=false, reportCallIssue=false

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.lottery import command as lottery_command
from src.lottery import ui as lottery_ui
from src.lottery.models import LotteryLifecycle
from src.track import track_command
from src.track import track_ui


class FakeResponse:
    def __init__(self, *, fail_defer: bool = False) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.done = False
        self.fail_defer = fail_defer

    async def defer(self, **kwargs: Any) -> None:
        if self.fail_defer:
            raise RuntimeError("defer failed")
        self.events.append(("defer", kwargs))
        self.done = True

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        self.events.append(("send_message", {"args": args, **kwargs}))
        self.done = True

    async def edit_message(self, **kwargs: Any) -> None:
        self.events.append(("edit_message", kwargs))
        self.done = True

    async def send_modal(self, modal: Any) -> None:
        self.events.append(("send_modal", {"modal": modal}))
        self.done = True

    def is_done(self) -> bool:
        return self.done


class FakeFollowup:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    async def send(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append({"args": args, **kwargs})
        if self.fail:
            raise RuntimeError("followup failed")


class FakeInteraction:
    def __init__(
        self,
        *,
        fail_defer: bool = False,
        followup_fail: bool = False,
    ) -> None:
        self.response = FakeResponse(fail_defer=fail_defer)
        self.followup = FakeFollowup(fail=followup_fail)
        self.edits: list[dict[str, Any]] = []
        self.id = 10
        self.user = SimpleNamespace(id=1, mention="<@1>")
        self.guild_id = 2
        self.channel_id = 3
        self.client = SimpleNamespace()

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


@pytest.mark.asyncio
async def test_lottery_create_defers_before_service_generation(monkeypatch) -> None:
    interaction = FakeInteraction()
    calls: list[str] = []

    class FakeService:
        async def create_preview(self, **kwargs: Any) -> Any:
            assert interaction.response.done is True
            calls.append("create_preview")
            return SimpleNamespace(lottery_id=1)

    monkeypatch.setattr(
        lottery_command, "get_service", lambda client: FakeService()
    )
    monkeypatch.setattr(
        lottery_command,
        "get_config",
        lambda: SimpleNamespace(
            lottery=SimpleNamespace(default_role_id=None)
        ),
    )
    monkeypatch.setattr(
        lottery_command,
        "build_preview_embed",
        lambda event, creator_id: SimpleNamespace(),
    )
    monkeypatch.setattr(
        lottery_command, "LotteryPreviewView", lambda lottery_id: None
    )

    await lottery_command.create_lottery.callback(
        interaction, draw_after_minutes=10
    )

    assert interaction.response.events[0][0] == "defer"
    assert interaction.response.events[0][1]["ephemeral"] is True
    assert calls == ["create_preview"]
    assert interaction.followup.calls


@pytest.mark.asyncio
async def test_defer_failure_stops_lottery_write(monkeypatch) -> None:
    interaction = FakeInteraction(fail_defer=True)
    calls: list[str] = []

    class FakeService:
        async def create_preview(self, **kwargs: Any) -> Any:
            calls.append("create_preview")
            return SimpleNamespace(lottery_id=1)

    monkeypatch.setattr(
        lottery_command, "get_service", lambda client: FakeService()
    )
    monkeypatch.setattr(
        lottery_command,
        "get_config",
        lambda: SimpleNamespace(
            lottery=SimpleNamespace(default_role_id=None)
        ),
    )

    with pytest.raises(RuntimeError, match="defer failed"):
        await lottery_command.create_lottery.callback(
            interaction, draw_after_minutes=10
        )

    assert calls == []


@pytest.mark.asyncio
async def test_lottery_create_business_failure_after_defer(monkeypatch) -> None:
    interaction = FakeInteraction()

    class FakeService:
        async def create_preview(self, **kwargs: Any) -> Any:
            raise RuntimeError("business failed")

    monkeypatch.setattr(
        lottery_command, "get_service", lambda client: FakeService()
    )
    monkeypatch.setattr(
        lottery_command,
        "get_config",
        lambda: SimpleNamespace(
            lottery=SimpleNamespace(default_role_id=None)
        ),
    )

    await lottery_command.create_lottery.callback(
        interaction, draw_after_minutes=10
    )

    assert interaction.response.events[0][0] == "defer"
    assert interaction.followup.calls
    assert "创建抽奖失败" in interaction.followup.calls[0]["args"][0]


@pytest.mark.asyncio
async def test_manage_panel_defers_before_database_query(monkeypatch) -> None:
    interaction = FakeInteraction()
    interaction.client = SimpleNamespace(
        db_pool=object(),
        DM_PANEL_TITLE="panel",
        DM_PANEL_TEXT="{{user}} {{thread_update_number}} {{author_update_number}}",
    )

    async def fake_user(*args: Any, **kwargs: Any) -> None:
        assert interaction.response.done is True

    async def fake_count(*args: Any, **kwargs: Any) -> tuple[int, int]:
        assert interaction.response.done is True
        return 1, 2

    monkeypatch.setattr(track_command, "check_and_create_user", fake_user)
    monkeypatch.setattr(
        track_command, "count_update_notifications", fake_count
    )
    monkeypatch.setattr(track_command, "UserPanel", lambda: None)

    await track_command.manage_subscription_panel.callback(interaction)

    assert interaction.response.events[0][0] == "defer"
    assert interaction.response.events[0][1]["ephemeral"] is True
    assert interaction.edits
    assert interaction.edits[0]["embed"].title == "panel"


@pytest.mark.asyncio
async def test_paginator_defers_before_page_database_wait(monkeypatch) -> None:
    bot = SimpleNamespace(UPDATES_PER_PAGE=10)
    view = track_ui.UpdatesPaginatorView(bot, 1, 1, 0)
    interaction = FakeInteraction()
    interaction.data = {"custom_id": "view_thread_updates"}

    async def fake_fetch() -> None:
        assert interaction.response.done is True
        view.current_page_items = []

    monkeypatch.setattr(view, "_fetch_page_data", fake_fetch)

    await view.initial_choice_callback(interaction)

    assert interaction.response.events[0][0] == "defer"
    assert interaction.edits


@pytest.mark.asyncio
async def test_edit_modal_opener_does_not_defer(monkeypatch) -> None:
    event = SimpleNamespace(
        creator_id=1,
        lifecycle=LotteryLifecycle.PREVIEW,
    )
    monkeypatch.setattr(
        lottery_ui, "LotteryEditModal", lambda current_event: object()
    )
    interaction = FakeInteraction()
    button = lottery_ui.LotteryEditOpenButton(event)  # type: ignore[arg-type]

    await button.callback(interaction)

    assert interaction.response.events[0][0] == "send_modal"
    assert all(call[0] != "defer" for call in interaction.response.events)


@pytest.mark.asyncio
async def test_preview_edit_defers_before_loading_config() -> None:
    interaction = FakeInteraction()
    button = lottery_ui.LotteryPreviewButton("edit", 5)
    observed: list[str] = []

    async def fake_edit(current: Any) -> None:
        observed.append("handle_edit")
        assert current.response.done is True

    button._handle_edit = fake_edit  # type: ignore[method-assign]

    await button.callback(interaction)

    assert interaction.response.events[0][0] == "defer"
    assert observed == ["handle_edit"]


@pytest.mark.asyncio
async def test_prize_modal_response_failure_does_not_repeat_write(
    monkeypatch,
) -> None:
    class FakeService:
        def __init__(self) -> None:
            self.calls = 0

        async def add_prizes(self, *args: Any, **kwargs: Any) -> int:
            self.calls += 1
            return 1

    service = FakeService()
    monkeypatch.setattr(
        lottery_ui, "get_service", lambda client: service
    )
    modal = SimpleNamespace(
        lottery_id=1,
        prize_input=SimpleNamespace(value="prize"),
    )

    class FailingInteraction(FakeInteraction):
        async def edit_original_response(self, **kwargs: Any) -> None:
            raise RuntimeError("response failed")

    interaction = FailingInteraction()

    await lottery_ui.PrizeModal.on_submit(modal, interaction)  # type: ignore[arg-type]

    assert service.calls == 1
    assert interaction.response.events[0][0] == "defer"


@pytest.mark.asyncio
async def test_summary_confirmation_buttons_acknowledge_interaction() -> None:
    from src.summary.summary_ui import summary_check_view

    view = summary_check_view()
    interaction = FakeInteraction()
    yes_button = next(
        child for child in view.children if getattr(child, "label", "") == "✅Yes"
    )

    await yes_button.callback(interaction)  # type: ignore[arg-type]

    assert interaction.response.events[0][0] == "defer"
    assert view.value is True


@pytest.mark.asyncio
async def test_already_responded_interaction_uses_edit_not_first_response(
    monkeypatch,
) -> None:
    interaction = FakeInteraction()
    interaction.response.done = True

    await track_command.send_admin_denied_message(interaction)

    assert interaction.edits
    assert not any(
        event[0] == "send_message" for event in interaction.response.events
    )



@pytest.mark.asyncio
async def test_edit_modal_submits_expected_config_version(monkeypatch) -> None:
    from src.lottery.models import ParticipationMode, RandomMode

    versions: list[int | None] = []

    class FakeService:
        async def update_preview(
            self,
            lottery_id: int,
            creator_id: int,
            config: Any,
            prize_hosting_enabled: bool,
            expected_config_version: int | None = None,
        ) -> None:
            versions.append(expected_config_version)

    monkeypatch.setattr(lottery_ui, "get_service", lambda client: FakeService())
    interaction = FakeInteraction()
    modal = SimpleNamespace(
        event=SimpleNamespace(
            lottery_id=5,
            title=None,
            participation_mode=ParticipationMode.OPEN,
            random_mode=RandomMode.PSEUDO,
            prize_hosting_enabled=False,
            config_version=7,
        ),
        join_days_input=SimpleNamespace(value="0"),
        winners_input=SimpleNamespace(value="1"),
        repeat_input=SimpleNamespace(value="否"),
        roles_input=SimpleNamespace(value=""),
        draw_time_input=SimpleNamespace(value="10"),
    )

    await lottery_ui.LotteryEditModal.on_submit(modal, interaction)

    assert versions == [7]
    assert interaction.response.events[0][0] == "defer"
