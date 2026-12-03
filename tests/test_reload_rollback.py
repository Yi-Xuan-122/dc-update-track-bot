"""验证 L2 回滚只处理实际完成的状态变更。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.bot_app import MyBot


class Cog:
    def __init__(self, name: str) -> None:
        self.name = name
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class Tools:
    def __init__(self) -> None:
        self.released = False
        self.claimed = False
        self.on_mcp_state = None

    def release_discord_tool(self) -> None:
        self.released = True

    def claim_discord_tool(self) -> None:
        self.claimed = True


@pytest.mark.asyncio
async def test_rollback_restores_only_detached_cogs() -> None:
    bot = object.__new__(MyBot)
    bot._retiring = set()
    bot._refresh_mcp_health = lambda: None
    bot.apply_settings = lambda config: None

    old_chat = Cog("chat")
    old_summary = Cog("summary")
    new_chat = Cog("new-chat")
    new_summary = Cog("new-summary")
    # 旧 Chat 已被摘除，旧 Summary 仍正常挂载；
    # 新 Chat 已安装，新 Summary 尚未安装。
    cogs = {"summarizerCog": old_summary, "LLM_Chat": new_chat}
    removed: list[str] = []
    added: list[str] = []

    bot.get_cog = lambda name: cogs.get(name)

    def remove_cog(name: str):
        cogs.pop(name, None)
        removed.append(name)

    def add_cog(cog):
        name = "LLM_Chat" if cog is old_chat else "summarizerCog"
        cogs[name] = cog
        added.append(name)

    bot.remove_cog = remove_cog
    bot.add_cog = add_cog

    old_tools = Tools()
    target_tools = Tools()
    bot.tools = target_tools

    await bot._rollback_l2(
        previous_config=SimpleNamespace(),
        old_tools=old_tools,
        target_tools=target_tools,
        tools_switched=True,
        old_chat=old_chat,
        old_summary=old_summary,
        new_chat=new_chat,
        new_summary=new_summary,
        installed=("LLM_Chat",),
    )

    assert removed == ["LLM_Chat"]
    assert cogs["LLM_Chat"] is old_chat
    assert cogs["summarizerCog"] is old_summary
    assert added == ["LLM_Chat"]
    assert old_chat.close_calls == 0
    assert old_summary.close_calls == 0
    assert new_chat.close_calls == 1
    assert new_summary.close_calls == 1
    assert bot.tools is old_tools
    assert target_tools.released is True
    assert old_tools.claimed is True
