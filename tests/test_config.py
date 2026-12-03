from __future__ import annotations

import pytest

from src.config import load_config
from src.config_reload import classify_key, diff_config
from src.core.errors import ConfigError

BASE = {
    "DISCORD_TOKEN": "token-a",
    "TARGET_GUILD_IDS": "100,200",
    "ADMIN_IDS": "1,2",
    "ALLOWED_CHANNELS": "10,20",
    "LLM_ALLOW_CHANNELS": "30",
    "MYSQL_USER": "bot",
    "MYSQL_PASSWORD": "pw",
    "MYSQL_DATABASE": "db",
    "MYSQL_HOST": "db",
    "MYSQL_PORT": "3306",
    "POOL_SIZE": "10",
    "LLM_CHAT_SETUP": "0",
    "SUMMARY_SETUP": "0",
    "LOTTERY_SETUP": "0",
}


def make(**overrides: str):
    env = dict(BASE)
    env.update(overrides)
    return load_config(env=env, runtime_file=None, require_secrets=False)


def test_basic_parsing() -> None:
    config = make()
    assert config.bot.target_guild_ids == (100, 200)
    assert config.bot.admin_ids == frozenset({1, 2})
    assert config.database.host == "db"
    assert config.llm.tool_call_mode == "native"


def test_empty_lists_mean_no_authorization() -> None:
    config = make(ALLOWED_CHANNELS="", LLM_ALLOW_CHANNELS="")
    assert config.bot.allowed_channels == frozenset()
    assert config.llm.allow_channels == frozenset()


def test_invalid_id_is_rejected() -> None:
    with pytest.raises(ConfigError):
        make(ADMIN_IDS="1,abc")


def test_token_alias_conflict_is_rejected() -> None:
    with pytest.raises(ConfigError):
        make(BOT_TOKEN="token-b")


def test_token_alias_is_used_when_primary_missing() -> None:
    env = dict(BASE)
    env.pop("DISCORD_TOKEN")
    env["BOT_TOKEN"] = "legacy"
    config = load_config(env=env, runtime_file=None, require_secrets=False)
    assert config.bot.token == "legacy"


def test_llm_format_alias() -> None:
    config = make(LLM_FORMAT="messages")
    assert config.llm.format == "anthropic"


def test_tool_mode_conflict_is_rejected() -> None:
    with pytest.raises(ConfigError):
        make(TOOL_CALL_MODE="native", GEMINI_TOOL_CALL="custom")


def test_legacy_tool_mode_is_mapped() -> None:
    config = make(GEMINI_TOOL_CALL="gemini")
    assert config.llm.tool_call_mode == "native"


def test_bool_is_strict() -> None:
    with pytest.raises(ConfigError):
        make(IMG_VIEW="yes-please")


def test_pool_size_bounds() -> None:
    with pytest.raises(ConfigError):
        make(POOL_SIZE="0")


def test_missing_secrets_are_rejected() -> None:
    with pytest.raises(ConfigError):
        load_config(env={}, runtime_file=None, require_secrets=True)


def test_runtime_l3_key_is_rejected(tmp_path) -> None:
    path = tmp_path / "runtime.env"
    path.write_text("MYSQL_HOST=other\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(env=BASE, runtime_file=str(path), require_secrets=False)


def test_runtime_unknown_key_is_rejected(tmp_path) -> None:
    path = tmp_path / "runtime.env"
    path.write_text("UNKNOWN_KEY=1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(env=BASE, runtime_file=str(path), require_secrets=False)


def test_runtime_override_and_origin(tmp_path) -> None:
    path = tmp_path / "runtime.env"
    path.write_text("LOG_LEVEL=DEBUG\nEMBED_TITLE=hello\n", encoding="utf-8")
    config = load_config(env=BASE, runtime_file=str(path), require_secrets=False)
    assert config.logging.level == "DEBUG"
    assert config.track.embed_title == "hello"
    assert config.origin_map()["LOG_LEVEL"] == "runtime"
    assert config.origin_map()["MYSQL_HOST"] == "env"


def test_diff_levels() -> None:
    before = make()
    after = make(
        LOG_LEVEL="DEBUG",
        BASE_URL="https://example.invalid/v1",
        TARGET_GUILD_IDS="300",
    )
    diff = diff_config(before, after)
    assert "logging.level" in diff.l1_keys
    assert "llm.base_url" in diff.l2_keys
    assert "bot.target_guild_ids" in diff.l3_keys
    assert diff.requires_restart
    assert diff.requires_service_switch
    assert "bot.token" not in diff.changed_keys


def test_classify_key() -> None:
    assert classify_key("track.embed_title") == "L1"
    assert classify_key("database.host") == "L3"
    assert classify_key("mcp.enabled") == "L2"
    assert classify_key("llm.model") == "L2"
    assert classify_key("lottery.enabled") == "L3"
    # Agent 代际必须整体固定，不能在运行中的 Agent 内改变预算。
    assert classify_key("agent.max_tool_rounds") == "L2"
    # 构造时固定的结构参数需要重启，避免只发布快照但实际未生效。
    assert classify_key("scheduler.history_workers") == "L3"
    assert classify_key("scheduler.checkpoint_max_items") == "L3"
    assert classify_key("tools.global_concurrency") == "L3"
    # 运行中动态读取的普通参数仍为 L1。
    assert classify_key("scheduler.page_attempts") == "L1"
    assert classify_key("tools.timeout") == "L1"
    # Media 缓存与 Semaphore 在构造时固定。
    assert classify_key("media.cache_bytes") == "L3"
    # 日志 handler、队列与聚合容量需要重建。
    assert classify_key("logging.level") == "L1"
    assert classify_key("logging.queue_capacity") == "L3"
    # 频道白名单属于即时权限，不应触发 LLM 代际切换。
    assert classify_key("llm.allow_channels") == "L1"
