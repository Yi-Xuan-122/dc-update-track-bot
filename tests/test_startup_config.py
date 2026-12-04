"""启动阶段配置发布回归测试。"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

import main as main_module
from src import config as config_module
from src.config import AppConfig
from src.core.errors import ConfigError


class _FakeRuntime:
    def __init__(self, config: object) -> None:
        self.config = config
        self.started = False

    def start(self) -> None:
        self.started = True

    def shutdown(self) -> None:
        pass


def test_main_publishes_config_before_bot_construction(monkeypatch) -> None:
    snapshot = AppConfig()
    seen: list[AppConfig] = []

    class FakeBot:
        def __init__(self, config: AppConfig) -> None:
            seen.append(config_module.get_config())

        def run(self, token: str, log_handler: object = None) -> None:
            seen.append(config_module.get_config())

    fake_bot_app = ModuleType("src.bot_app")
    setattr(fake_bot_app, "MyBot", FakeBot)

    monkeypatch.setattr(config_module, "_current", None)
    monkeypatch.setattr(config_module, "load_config", lambda: snapshot)
    monkeypatch.setattr("src.core.logging.LoggingRuntime", _FakeRuntime)
    monkeypatch.setitem(sys.modules, "src.bot_app", fake_bot_app)

    assert main_module.main() == 0
    assert seen == [snapshot, snapshot]


def test_get_config_rejects_unpublished_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(config_module, "_current", None)

    with pytest.raises(ConfigError, match="配置尚未初始化"):
        config_module.get_config()


def test_load_config_does_not_publish(monkeypatch) -> None:
    monkeypatch.setattr(config_module, "_current", None)

    config_module.load_config(env={}, runtime_file=None, require_secrets=False)

    assert config_module._current is None


def test_invalid_config_keeps_snapshot_unpublished(monkeypatch) -> None:
    monkeypatch.setattr(config_module, "_current", None)

    def fail() -> AppConfig:
        raise ConfigError("bad")

    monkeypatch.setattr(config_module, "load_config", fail)

    assert main_module.main() == 2
    assert config_module._current is None
