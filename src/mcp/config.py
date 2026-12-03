"""MCP 配置解析与静态校验。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.config import MCPSettings
from src.tools.models import Authority, Effect

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class MCPConfigError(ValueError):
    pass


@dataclass(frozen=True)
class MCPToolPolicy:
    authority: Authority = Authority.CALLER_AUTHORITY
    effect: Effect = Effect.UNKNOWN
    requires_admin: bool = True
    allowed_in_dm: bool = True
    required_permissions: tuple[str, ...] = ()


@dataclass(frozen=True)
class MCPServerConfig:
    server_id: str
    enabled: bool
    transport: str
    url: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    allowed_tools: frozenset[str] = frozenset()
    timeout: float = 60.0
    max_concurrency: int = 8
    command: str = ""
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    cwd: str = ""
    tool_policies: tuple[tuple[str, MCPToolPolicy], ...] = ()

    def policy_for(self, tool_name: str) -> MCPToolPolicy:
        for name, policy in self.tool_policies:
            if name == tool_name:
                return policy
        return MCPToolPolicy()


@dataclass(frozen=True)
class MCPConfig:
    servers: tuple[MCPServerConfig, ...] = ()


def load_mcp_config(path: str, settings: MCPSettings) -> MCPConfig:
    file_path = Path(path)
    if not file_path.is_file():
        raise MCPConfigError(f"MCP 配置文件不存在: {path}")
    if file_path.stat().st_size > 1024 * 1024:
        raise MCPConfigError("MCP 配置文件超过大小上限")
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MCPConfigError("MCP 配置文件读取或解析失败") from exc
    if not isinstance(data, dict):
        raise MCPConfigError("MCP 配置顶层必须是对象")
    raw_servers = data.get("mcpServers")
    if not isinstance(raw_servers, dict):
        raise MCPConfigError("MCP 配置缺少 mcpServers 对象")
    if len(raw_servers) > settings.max_servers:
        raise MCPConfigError("MCP Server 数量超过上限")
    servers = tuple(
        _parse_server(str(name), value, settings)
        for name, value in raw_servers.items()
    )
    return MCPConfig(servers=servers)


def _parse_server(
    server_id: str, raw: Any, settings: MCPSettings
) -> MCPServerConfig:
    if not _NAME_RE.match(server_id):
        raise MCPConfigError(f"MCP Server 名称非法: {server_id}")
    if not isinstance(raw, dict):
        raise MCPConfigError(f"MCP Server 配置必须是对象: {server_id}")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise MCPConfigError(f"enabled 必须是布尔值: {server_id}")
    transport = raw.get("transport")
    if transport not in {"streamable_http", "stdio"}:
        raise MCPConfigError(f"不支持的 MCP transport: {server_id}")
    timeout = _number(raw.get("timeout", settings.call_timeout), "timeout", 1, 600)
    concurrency = _integer(
        raw.get("maxConcurrency", settings.server_concurrency),
        "maxConcurrency",
        1,
        64,
    )
    allowed_raw = raw.get("allowedTools", [])
    if not isinstance(allowed_raw, list) or any(
        not isinstance(item, str) or not item for item in allowed_raw
    ):
        raise MCPConfigError(f"allowedTools 必须是字符串数组: {server_id}")
    allowed = frozenset(allowed_raw)
    if enabled and not allowed:
        raise MCPConfigError(
            f"启用的 MCP Server 必须配置非空 allowedTools: {server_id}"
        )
    if len(allowed) > settings.max_tools_per_server:
        raise MCPConfigError(f"allowedTools 数量超过上限: {server_id}")
    policies = _parse_policies(raw.get("toolPolicies", {}), server_id)
    if transport == "streamable_http":
        url = raw.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise MCPConfigError(f"HTTP MCP 缺少合法 url: {server_id}")
        headers = _parse_env_map(raw.get("headers", {}), f"{server_id}.headers")
        return MCPServerConfig(
            server_id=server_id,
            enabled=enabled,
            transport=transport,
            url=url,
            headers=tuple(sorted(headers.items())),
            allowed_tools=allowed,
            timeout=timeout,
            max_concurrency=concurrency,
            tool_policies=policies,
        )
    command = raw.get("command")
    if not isinstance(command, str) or not command.strip():
        raise MCPConfigError(f"stdio MCP 缺少 command: {server_id}")
    args = raw.get("args", [])
    if not isinstance(args, list) or any(not isinstance(item, str) for item in args):
        raise MCPConfigError(f"stdio args 必须是字符串数组: {server_id}")
    env = _parse_env_map(raw.get("env", {}), f"{server_id}.env")
    cwd = raw.get("cwd", "")
    if not isinstance(cwd, str):
        raise MCPConfigError(f"stdio cwd 必须是字符串: {server_id}")
    return MCPServerConfig(
        server_id=server_id,
        enabled=enabled,
        transport=transport,
        allowed_tools=allowed,
        timeout=timeout,
        max_concurrency=concurrency,
        command=command,
        args=tuple(args),
        env=tuple(sorted(env.items())),
        cwd=cwd,
        tool_policies=policies,
    )


def _parse_policies(raw: Any, server_id: str) -> tuple[tuple[str, MCPToolPolicy], ...]:
    if not isinstance(raw, dict):
        raise MCPConfigError(f"toolPolicies 必须是对象: {server_id}")
    result: list[tuple[str, MCPToolPolicy]] = []
    for name, value in raw.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            raise MCPConfigError(f"toolPolicies 项非法: {server_id}")
        authority_raw = value.get("authority", "CALLER_AUTHORITY")
        effect_raw = value.get("effect", "UNKNOWN")
        try:
            authority = Authority(authority_raw)
            effect = Effect(effect_raw)
        except ValueError as exc:
            raise MCPConfigError(f"toolPolicies 枚举非法: {server_id}/{name}") from exc
        requires_admin = value.get("requiresAdmin", False)
        allowed_in_dm = value.get("allowedInDm", True)
        if not isinstance(requires_admin, bool) or not isinstance(allowed_in_dm, bool):
            raise MCPConfigError(f"toolPolicies 布尔字段非法: {server_id}/{name}")
        permissions_raw = value.get("requiredPermissions", [])
        if not isinstance(permissions_raw, list) or any(
            not isinstance(item, str) or not item for item in permissions_raw
        ):
            raise MCPConfigError(f"toolPolicies 权限字段非法: {server_id}/{name}")
        result.append(
            (
                name,
                MCPToolPolicy(
                    authority=authority,
                    effect=effect,
                    requires_admin=requires_admin,
                    allowed_in_dm=allowed_in_dm,
                    required_permissions=tuple(permissions_raw),
                ),
            )
        )
    return tuple(result)


def _parse_env_map(raw: Any, label: str) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise MCPConfigError(f"{label} 必须是对象")
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise MCPConfigError(f"{label} 键值必须是字符串")
        result[key] = _expand_env(value, label)
    return result


def _expand_env(value: str, label: str) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        resolved = os.environ.get(name)
        if resolved is None:
            raise MCPConfigError(f"{label} 缺少环境变量: {name}")
        return resolved

    return _ENV_RE.sub(replace, value)


def _number(value: Any, label: str, minimum: float, maximum: float) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise MCPConfigError(f"{label} 必须是数字")
    result = float(value)
    if not minimum <= result <= maximum:
        raise MCPConfigError(f"{label} 超出范围")
    return result


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise MCPConfigError(f"{label} 必须是整数")
    if not minimum <= value <= maximum:
        raise MCPConfigError(f"{label} 超出范围")
    return value
