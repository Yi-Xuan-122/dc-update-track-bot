# pyright: reportCallIssue=false, reportAttributeAccessIssue=false
from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.types import Tool

from src.config import MCPSettings
from src.mcp.client import MCPClientError, MCPSession
from src.mcp.config import (
    MCPConfigError,
    MCPServerConfig,
    load_mcp_config,
)
from src.mcp.manager import (
    MCPManager,
    MCPServerRuntime,
    MCPServerState,
    MCPToolSpec,
    _version,
)
from src.tools.models import Authority, Effect, ToolPolicy


def write_config(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_loads_http_and_stdio_servers(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KNOWLEDGE_TOKEN", "secret")
    path = write_config(
        tmp_path,
        {
            "mcpServers": {
                "knowledge": {
                    "enabled": True,
                    "transport": "streamable_http",
                    "url": "http://knowledge-mcp:8080/mcp",
                    "headers": {"Authorization": "Bearer ${KNOWLEDGE_TOKEN}"},
                    "allowedTools": ["search"],
                    "toolPolicies": {
                        "search": {
                            "authority": "AGENT_AUTHORITY",
                            "effect": "READ_ONLY",
                            "requiredPermissions": ["manage_guild"],
                        }
                    },
                },
                "calculator": {
                    "transport": "stdio",
                    "command": "python",
                    "args": ["-m", "calculator_server"],
                    "allowedTools": ["calculate"],
                    "timeout": 30,
                    "maxConcurrency": 2,
                },
            }
        },
    )
    config = load_mcp_config(str(path), MCPSettings())
    assert len(config.servers) == 2
    http_server = config.servers[0]
    assert http_server.headers == (("Authorization", "Bearer secret"),)
    assert http_server.allowed_tools == frozenset({"search"})
    assert http_server.policy_for("search").effect.value == "READ_ONLY"
    assert http_server.policy_for("search").required_permissions == (
        "manage_guild",
    )
    stdio_server = config.servers[1]
    assert stdio_server.transport == "stdio"
    assert stdio_server.command == "python"
    assert stdio_server.timeout == 30.0
    assert stdio_server.max_concurrency == 2
    assert stdio_server.policy_for("calculate").requires_admin is True


def test_rejects_unknown_transport(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        {
            "mcpServers": {
                "bad": {"transport": "websocket", "url": "http://x"}
            }
        },
    )
    with pytest.raises(MCPConfigError):
        load_mcp_config(str(path), MCPSettings())


def test_rejects_too_many_servers(tmp_path: Path) -> None:
    servers = {
        f"s{index}": {
            "transport": "stdio",
            "command": "x",
            "allowedTools": [],
        }
        for index in range(2)
    }
    path = write_config(tmp_path, {"mcpServers": servers})
    with pytest.raises(MCPConfigError):
        load_mcp_config(str(path), MCPSettings(max_servers=1))


def test_rejects_missing_environment_variable(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        {
            "mcpServers": {
                "s": {
                    "transport": "streamable_http",
                    "url": "http://x",
                    "headers": {"Authorization": "Bearer ${MISSING_TOKEN}"},
                    "allowedTools": ["x"],
                }
            }
        },
    )
    with pytest.raises(MCPConfigError):
        load_mcp_config(str(path), MCPSettings())


def test_rejects_enabled_server_without_allowed_tools(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        {
            "mcpServers": {
                "s": {
                    "transport": "stdio",
                    "command": "python",
                    "allowedTools": [],
                }
            }
        },
    )
    with pytest.raises(MCPConfigError):
        load_mcp_config(str(path), MCPSettings())


def test_server_config_requires_allowed_tools() -> None:
    config = MCPServerConfig(
        server_id="s",
        enabled=True,
        transport="stdio",
        command="python",
        allowed_tools=frozenset({"x"}),
    )
    assert config.allowed_tools == frozenset({"x"})


@pytest.mark.asyncio
async def test_mcp_state_callback_receives_transitions() -> None:
    states: list[tuple[str, str]] = []

    def callback(server_id: str, state: MCPServerState) -> None:
        states.append((server_id, state.value))

    manager = MCPManager(MCPSettings(), on_state_changed=callback)
    runtime = MCPServerRuntime(
        config=MCPServerConfig(
            server_id="s",
            enabled=True,
            transport="stdio",
            command="python",
            allowed_tools=frozenset({"x"}),
        )
    )
    await manager._set_state(runtime, MCPServerState.CONNECTING)
    await manager._set_state(runtime, MCPServerState.READY)
    assert states == [("s", "CONNECTING"), ("s", "READY")]


@pytest.mark.asyncio
async def test_read_only_mcp_failure_is_not_outcome_unknown() -> None:
    class FailingSession:
        async def call_tool(self, *args, **kwargs):
            raise RuntimeError("transport lost")

    config = MCPServerConfig(
        server_id="s",
        enabled=True,
        transport="stdio",
        command="python",
        allowed_tools=frozenset({"x"}),
    )
    session = MCPSession(config)
    session._session = FailingSession()  # type: ignore[assignment]
    with pytest.raises(MCPClientError) as read_error:
        await session.call_tool("x", {}, effect=Effect.READ_ONLY)
    assert read_error.value.outcome_unknown is False
    with pytest.raises(MCPClientError) as write_error:
        await session.call_tool("x", {}, effect=Effect.WRITE)
    assert write_error.value.outcome_unknown is True


def test_tool_version_is_stable_without_definition_change() -> None:
    tool = Tool(
        name="search",
        description="search",
        inputSchema={"type": "object", "properties": {}},
    )
    policy = ToolPolicy(
        authority=Authority.CALLER_AUTHORITY,
        effect=Effect.READ_ONLY,
    )
    first = _version(tool, policy)
    assert _version(tool, policy) == first

    changed = ToolPolicy(
        authority=Authority.CALLER_AUTHORITY,
        effect=Effect.WRITE,
    )
    assert _version(tool, changed) != first


@pytest.mark.asyncio
async def test_mcp_rechecks_identity_after_authorization() -> None:
    class FakeSession:
        async def call_tool(self, *args, **kwargs):
            raise AssertionError("不应发送请求")

    config = MCPServerConfig(
        server_id="s",
        enabled=True,
        transport="stdio",
        command="python",
        allowed_tools=frozenset({"x"}),
    )
    spec = MCPToolSpec(
        name="x",
        description="x",
        input_schema={},
        policy=ToolPolicy(effect=Effect.READ_ONLY),
        version="v1",
    )
    runtime = MCPServerRuntime(
        config=config,
        state=MCPServerState.READY,
        session=FakeSession(),  # type: ignore[arg-type]
        tools=(spec,),
    )
    manager = MCPManager(MCPSettings())
    manager._runtimes["s"] = runtime

    async def authorize_state() -> bool:
        runtime.state = MCPServerState.DISCONNECTED
        return True

    with pytest.raises(MCPClientError) as state_error:
        await manager.call(
            "s", "x", {}, expected_version="v1", authorize=authorize_state
        )
    assert state_error.value.retryable is True

    runtime.state = MCPServerState.READY

    async def authorize_version() -> bool:
        runtime.tools = ()
        return True

    with pytest.raises(MCPClientError) as version_error:
        await manager.call(
            "s", "x", {}, expected_version="v1", authorize=authorize_version
        )
    assert version_error.value.permanent is True

    runtime.state = MCPServerState.READY
    runtime.tools = (spec,)
    initial = FakeSession()
    replacement = FakeSession()
    runtime.session = initial

    async def authorize_session() -> bool:
        runtime.session = replacement
        return True

    with pytest.raises(MCPClientError) as session_error:
        await manager.call(
            "s", "x", {}, expected_version="v1", authorize=authorize_session
        )
    assert session_error.value.retryable is True
