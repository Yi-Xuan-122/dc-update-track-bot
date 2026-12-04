"""公开配置示例的离线一致性检查。

本模块只读取仓库内的示例文件，不连接 Discord、LLM、MCP 或 MySQL。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from dotenv import dotenv_values

from src.chat.chat_src import load_chat_prompts
from src.config import MCPSettings, load_config
from src.core.errors import ConfigError
from src.llm.types import parse_scalar_mapping
from src.mcp.config import load_mcp_config
from src.tools.custom_parser import parse_custom_tool

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "config" / "examples"

PROMPT_EXAMPLES = {
    "chat_prompt.txt": "chat_prompt.txt.example",
    "chat_prefix_prompt.txt": "chat_prefix_prompt.txt.example",
    "chat_tool_retry_prefix_prompt.txt": "chat_tool_retry_prefix_prompt.txt.example",
    "custom_tool_prompt.txt": "custom_tool_prompt.txt.example",
    "summary_prompt.txt": "summary_prompt.txt.example",
}

BASE_ENV = {
    "DISCORD_TOKEN": "offline-token",
    "TARGET_GUILD_IDS": "100",
    "ADMIN_IDS": "1",
    "ALLOWED_CHANNELS": "10",
    "LLM_ALLOW_CHANNELS": "10",
    "MYSQL_USER": "bot",
    "MYSQL_PASSWORD": "pw",
    "MYSQL_DATABASE": "bot",
    "BASE_URL": "https://example.invalid/v1",
    "MODEL": "offline-model",
    "LLM_CHAT_SETUP": "1",
    "SUMMARY_SETUP": "1",
    "MCP_ENABLED": "0",
}


def _copy_examples(target: Path, names: tuple[str, ...] | None = None) -> None:
    target.mkdir(parents=True, exist_ok=True)
    selected = names if names is not None else tuple(PROMPT_EXAMPLES)
    for name in selected:
        shutil.copyfile(EXAMPLES / PROMPT_EXAMPLES[name], target / name)


def _chat_env(target: Path, mode: str, custom: bool = True) -> dict[str, str]:
    env = dict(BASE_ENV)
    env["TOOL_CALL_MODE"] = mode
    env["CHAT_PROMPT_FILE"] = str(target / "chat_prompt.txt")
    env["SUMMARY_PROMPT_FILE"] = str(target / "summary_prompt.txt")
    if custom:
        env["CHAT_PREFIX_PROMPT_FILE"] = str(target / "chat_prefix_prompt.txt")
        env["CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE"] = str(
            target / "chat_tool_retry_prefix_prompt.txt"
        )
        env["CUSTOM_TOOL_PROMPT_FILE"] = str(target / "custom_tool_prompt.txt")
    else:
        env["CHAT_PREFIX_PROMPT_FILE"] = str(target / "missing-prefix.txt")
        env["CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE"] = str(
            target / "missing-retry-prefix.txt"
        )
        env["CUSTOM_TOOL_PROMPT_FILE"] = str(target / "missing-tool.txt")
    return env


def test_prompt_examples_are_present_and_not_placeholders() -> None:
    for name, example in PROMPT_EXAMPLES.items():
        path = EXAMPLES / example
        assert path.is_file(), f"缺少示例文件: {example}"
        text = path.read_text(encoding="utf-8")
        assert text != "", f"示例文件为空: {example}"
        # 提示词会被整段发送，注释行会改变提示词语义。
        assert not text.lstrip().startswith("#"), f"示例不得以注释开头: {example}"
        if name != "chat_tool_retry_prefix_prompt.txt":
            assert text.strip(), f"示例只有空白: {example}"


def test_custom_tool_prompt_matches_parser() -> None:
    text = (EXAMPLES / PROMPT_EXAMPLES["custom_tool_prompt.txt"]).read_text(
        encoding="utf-8"
    )
    for marker in ("<custom_tool_call>", "</custom_tool_call>", "<||tool_end||>"):
        assert marker in text, f"示例缺少标记: {marker}"
    assert 'name="func_name"' in text

    call_text = (
        "思考内容</think><custom_tool_call>"
        'name="func_name", "arg_name"="value", "arg_int"=123'
        "</custom_tool_call><||tool_end||>"
    )
    parsed = parse_custom_tool(call_text)
    assert parsed is not None
    assert parsed.error is None
    assert parsed.call is not None
    assert parsed.call.name == "func_name"
    assert parsed.call.arguments == {"arg_name": "value", "arg_int": 123}


def test_custom_mode_loads_all_public_prompts(tmp_path) -> None:
    _copy_examples(tmp_path)
    env = _chat_env(tmp_path, "custom")
    config = load_config(env=env, runtime_file=None, require_secrets=True)
    assert config.chat.enabled
    assert config.summary.enabled
    prompt, first, second = load_chat_prompts(
        config.chat, config.llm.tool_call_mode
    )
    assert prompt == (tmp_path / "chat_prompt.txt").read_text(encoding="utf-8")
    assert first == (tmp_path / "chat_prefix_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert second == (
        tmp_path / "chat_tool_retry_prefix_prompt.txt"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["native", "disabled"])
def test_native_and_disabled_do_not_need_prefix_prompts(tmp_path, mode) -> None:
    _copy_examples(tmp_path, ("chat_prompt.txt", "summary_prompt.txt"))
    env = _chat_env(tmp_path, mode, custom=False)
    config = load_config(env=env, runtime_file=None, require_secrets=True)
    prompt, first, second = load_chat_prompts(
        config.chat, config.llm.tool_call_mode
    )
    assert prompt.strip()
    assert (first, second) == ("", "")


@pytest.mark.parametrize(
    "missing",
    [
        "chat_prefix_prompt.txt",
        "chat_tool_retry_prefix_prompt.txt",
        "custom_tool_prompt.txt",
    ],
)
def test_custom_mode_requires_each_prompt(tmp_path, missing: str) -> None:
    _copy_examples(tmp_path)
    env = _chat_env(tmp_path, "custom")
    (tmp_path / missing).unlink()
    with pytest.raises(ConfigError):
        load_config(env=env, runtime_file=None, require_secrets=True)


def test_summary_prompt_is_required_when_enabled(tmp_path) -> None:
    _copy_examples(tmp_path)
    env = _chat_env(tmp_path, "native", custom=False)
    (tmp_path / "summary_prompt.txt").unlink()
    with pytest.raises(ConfigError):
        load_config(env=env, runtime_file=None, require_secrets=True)


def test_mcp_example_matches_loader(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KNOWLEDGE_TOKEN", "offline-value")
    path = tmp_path / "mcp.json"
    shutil.copyfile(EXAMPLES / "mcp.json.example", path)
    config = load_mcp_config(str(path), MCPSettings())
    assert {server.server_id for server in config.servers} == {
        "knowledge",
        "calculator",
    }


def test_runtime_env_example_contains_only_reloadable_keys() -> None:
    env = dict(BASE_ENV)
    env["LLM_CHAT_SETUP"] = "0"
    env["SUMMARY_SETUP"] = "0"
    config = load_config(
        env=env,
        runtime_file=str(EXAMPLES / "runtime.env.example"),
        require_secrets=True,
    )
    assert config.logging.level == "INFO"
    assert config.origin_map()["LOG_LEVEL"] == "runtime"


def test_default_runtime_env_example_does_not_clear_permissions() -> None:
    env = dict(BASE_ENV)
    env.update(
        {
            "ADMIN_IDS": "1,2",
            "ALLOWED_CHANNELS": "10,20",
            "LLM_ALLOW_CHANNELS": "30",
        }
    )
    config = load_config(
        env=env,
        runtime_file=str(EXAMPLES / "runtime.env.example"),
        require_secrets=False,
    )
    assert config.bot.admin_ids == frozenset({1, 2})
    assert config.bot.allowed_channels == frozenset({10, 20})
    assert config.llm.allow_channels == frozenset({30})


def _env_example() -> dict[str, str]:
    values = dotenv_values(ROOT / ".env.example", encoding="utf-8")
    env = {key: value for key, value in values.items() if value is not None}
    env.update(
        {
            "DISCORD_TOKEN": "offline-token",
            "TARGET_GUILD_ID": "100",
            "ADMIN_IDS": "1",
            "ALLOWED_CHANNELS": "10",
            "LLM_ALLOW_CHANNELS": "10",
            "MYSQL_USER": "bot",
            "MYSQL_PASSWORD": "pw",
            "MYSQL_DATABASE": "bot",
            "LOTTERY_DEFAULT_ROLE_ID": "1",
            "LLM_CHAT_SETUP": "0",
            "SUMMARY_SETUP": "0",
            "MCP_ENABLED": "0",
        }
    )
    return env


def test_env_example_disables_legacy_tool_mode_key() -> None:
    lines = [
        line.strip()
        for line in (ROOT / ".env.example")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert "TOOL_CALL_MODE=native" in lines
    assert not any(line.startswith("GEMINI_TOOL_CALL=") for line in lines)
    assert any(
        line.startswith("# GEMINI_TOOL_CALL=") for line in lines
    )


@pytest.mark.parametrize("mode", ["native", "custom", "disabled"])
def test_env_example_mode_switch_has_no_legacy_conflict(mode: str) -> None:
    env = _env_example()
    env["TOOL_CALL_MODE"] = mode
    config = load_config(env=env, runtime_file=None, require_secrets=False)
    assert config.llm.tool_call_mode == mode


def test_env_example_body_argument_uses_supported_fields() -> None:
    env = _env_example()
    body = parse_scalar_mapping(env.get("BODY_ARGUMENT", ""))
    assert "temperature" not in body
    assert "stream" not in body
    assert env.get("LLM_STREAM") == "0"



def test_env_example_exposes_separate_mysql_ports() -> None:
    env = _env_example()
    assert env["MYSQL_PORT"] == "3306"
    assert env["MYSQL_HOST_PORT"] == "3307"
