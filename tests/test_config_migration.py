"""旧版配置迁移脚本的离线回归测试。

本模块只在临时目录内运行 scripts/migrate_config.py，不连接 Discord、
LLM、MCP 或 MySQL，也不读取仓库中的真实私有配置。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "migrate_config.py"

SYSTEM_PROMPT = "系统提示词"
PREFIX_PROMPT = "\n<think>\n  前导空白与行尾空白保留   \n</think>\n\n"
TOOL_RETRY_PREFIX_PROMPT = "\n<think>修正工具调用格式</think>\n"
CUSTOM_TOOL_PROMPT = "工具说明"
SUMMARY_PROMPT = "总结提示词"

LEGACY_CHAT_ENV = '''SYSTEM_PROMPT = """系统提示词"""

CUSTOM_PROMPT_1 = """
<think>
  前导空白与行尾空白保留   
</think>

"""

CUSTOM_PROMPT_2 = """
<think>修正工具调用格式</think>
"""

CUSTOM_TOOL_PROMPT = """工具说明"""

ENABLE_CUSTOM_TOOLS = True
SEARXNG_URL = ""

raise RuntimeError("legacy module must never be executed")
'''

LEGACY_SUMMARY_ENV = '''SYSTEM_PROMPT = """总结提示词"""
'''

LEGACY_ENV = """\
BOT_TOKEN=legacy-token
TARGET_GUILD_ID=100
ADMIN_IDS=1,2
ALLOWED_CHANNELS=10
MYSQL_HOST=db
MYSQL_USER=bot
MYSQL_PASSWORD=pw
MYSQL_DATABASE=bot
BASE_URL=https://example.invalid/v1
MODEL=offline-model
LLM_CHAT_SETUP=1
SUMMARY_SETUP=0
TOOL_CALL_MODE=custom
CHAT_MAX_TOOL_ROUNDS=7
"""


def _write_legacy_repo(target: Path) -> None:
    (target / "src" / "chat").mkdir(parents=True)
    (target / "src" / "summary").mkdir(parents=True)
    (target / ".env").write_text(LEGACY_ENV, encoding="utf-8")
    (target / "src" / "chat" / "chat_env.py").write_text(
        LEGACY_CHAT_ENV, encoding="utf-8"
    )
    (target / "src" / "summary" / "summary_env.py").write_text(
        LEGACY_SUMMARY_ENV, encoding="utf-8"
    )


def _run(source: Path, output: Path, repo: Path) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--source",
            str(source),
            "--output",
            str(output),
            "--repo",
            str(repo),
        ],
        cwd=str(ROOT),
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_migration_preserves_prefix_prompts_and_new_paths(tmp_path) -> None:
    legacy = tmp_path / "legacy"
    _write_legacy_repo(legacy)
    output = tmp_path / "migrated"

    result = _run(legacy, output, ROOT)
    assert result.returncode == 0, result.stderr
    assert "PARTIAL" not in result.stdout

    env_text = (output / ".env").read_text(encoding="utf-8")
    assert "CHAT_PREFIX_PROMPT_FILE='config/chat_prefix_prompt.txt'" in env_text
    assert (
        "CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE="
        "'config/chat_tool_retry_prefix_prompt.txt'" in env_text
    )
    assert "CHAT_CUSTOM_1_FILE" not in env_text
    assert "CHAT_CUSTOM_2_FILE" not in env_text
    assert "BOT_TOKEN" not in env_text
    assert "DISCORD_TOKEN='legacy-token'" in env_text

    # 旧版明确配置值不得被新版默认值覆盖。
    assert "CHAT_MAX_TOOL_ROUNDS='7'" in env_text
    # 本轮新增配置项按新版实际默认值补全。
    assert "AGENT_MAX_VISIBLE_TOOLS='128'" in env_text

    assert (output / "config" / "chat_prefix_prompt.txt").read_text(
        encoding="utf-8"
    ) == PREFIX_PROMPT
    assert (output / "config" / "chat_tool_retry_prefix_prompt.txt").read_text(
        encoding="utf-8"
    ) == TOOL_RETRY_PREFIX_PROMPT
    assert (output / "config" / "chat_prompt.txt").read_text(
        encoding="utf-8"
    ) == SYSTEM_PROMPT
    assert (output / "config" / "custom_tool_prompt.txt").read_text(
        encoding="utf-8"
    ) == CUSTOM_TOOL_PROMPT
    assert (output / "config" / "summary_prompt.txt").read_text(
        encoding="utf-8"
    ) == SUMMARY_PROMPT
    assert not (output / "config" / "chat_custom_1.txt").exists()
    assert not (output / "config" / "chat_custom_2.txt").exists()

    report = (output / "migration-report.md").read_text(encoding="utf-8")
    assert "legacy-token" not in report
    assert "前导空白" not in report
    assert "CUSTOM_PROMPT_1 -> CHAT_PREFIX_PROMPT_FILE" in report

    # 旧配置与已有输出都不得被覆盖。
    again = _run(legacy, output, ROOT)
    assert again.returncode == 1
    assert "refusing overwrite" in again.stderr


def _fake_repo(target: Path, known_keys: str) -> Path:
    (target / "src" / "llm").mkdir(parents=True)
    (target / "src" / "__init__.py").write_text("", encoding="utf-8")
    (target / "src" / "llm" / "__init__.py").write_text("", encoding="utf-8")
    (target / "src" / "config.py").write_text(
        "_KNOWN_KEYS = frozenset(" + known_keys + ")\n\n\n"
        "def load_config(env=None, runtime_file=None, require_secrets=False):\n"
        "    raise AssertionError('schema check must run first')\n",
        encoding="utf-8",
    )
    (target / "src" / "llm" / "types.py").write_text(
        "def parse_scalar_mapping(raw):\n    return {}\n", encoding="utf-8"
    )
    return target


def test_migration_rejects_renamed_schema_only(tmp_path) -> None:
    legacy = tmp_path / "legacy"
    _write_legacy_repo(legacy)
    repo = _fake_repo(tmp_path / "repo", '{"DISCORD_TOKEN", "CHAT_CUSTOM_1_FILE"}')

    result = _run(legacy, tmp_path / "out", repo)
    assert result.returncode == 1
    assert "prefix-prompt rename" in result.stderr


def test_migration_rejects_mismatched_schema(tmp_path) -> None:
    legacy = tmp_path / "legacy"
    _write_legacy_repo(legacy)
    repo = _fake_repo(
        tmp_path / "repo", '{"DISCORD_TOKEN", "UNRELATED_NEW_KEY"}'
    )

    result = _run(legacy, tmp_path / "out", repo)
    assert result.returncode == 1
    assert "schema differs" in result.stderr
