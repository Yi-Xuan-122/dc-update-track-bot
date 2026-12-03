"""Lottery 查询使用的 Discord 频道访问判断。

列表与详情共用同一套判断：先复用 discord.py 的频道权限解析，再对
私有 Thread 补充成员边界检查。判断结果在单次指令内缓存，避免对同一
频道重复发起请求。
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable

import discord

log = logging.getLogger(__name__)


async def is_private_thread_member(
    thread: discord.Thread,
    member: discord.Member,
) -> bool:
    try:
        members = await thread.fetch_members()
    except (discord.Forbidden, discord.HTTPException, AttributeError):
        return False
    return any(item.id == member.id for item in members)


async def member_can_view_channel(
    channel: discord.abc.GuildChannel | discord.Thread,
    member: discord.Member,
) -> bool:
    try:
        permissions = channel.permissions_for(member)
    except discord.ClientException:
        return False
    if not permissions.view_channel:
        return False
    if isinstance(channel, discord.Thread):
        parent = getattr(channel, "parent", None)
        if parent is None:
            return False
        try:
            if not parent.permissions_for(member).view_channel:
                return False
        except (discord.ClientException, AttributeError):
            return False
        is_private = getattr(channel, "is_private", None)
        if callable(is_private) and is_private() and not (
            permissions.administrator
            or permissions.manage_threads
            or await is_private_thread_member(channel, member)
        ):
            return False
    return True


def build_channel_access_checker(
    interaction: discord.Interaction,
) -> Callable[[int], Awaitable[bool]] | None:
    """构造单次指令内可缓存的频道访问判断。"""

    guild = interaction.guild
    member = interaction.user
    if guild is None:
        return None
    if not isinstance(member, discord.Member):
        async def deny(_channel_id: int) -> bool:
            return False

        return deny
    cache: dict[int, bool] = {}

    async def can_view(channel_id: int) -> bool:
        if channel_id in cache:
            return cache[channel_id]
        allowed = False
        try:
            lookup = getattr(guild, "get_channel_or_thread", None) or getattr(
                guild, "get_channel", None
            )
            channel = lookup(channel_id) if lookup is not None else None
            if channel is not None:
                allowed = await member_can_view_channel(channel, member)
        except Exception:
            log.warning(
                "判断抽奖频道访问权限失败 channel=%s",
                channel_id,
                extra={"event": "lottery_channel_permission_failed"},
            )
            allowed = False
        cache[channel_id] = allowed
        return allowed

    return can_view
