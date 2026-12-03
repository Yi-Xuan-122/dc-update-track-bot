"""依赖声明、锁定文件与 import 审计的一致性测试。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, filename: str) -> ModuleType:
    path = ROOT / "scripts" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载脚本: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = _load_script("check_dependencies", "check_dependencies.py")
locker = _load_script("lock_requirements", "lock_requirements.py")


def test_manifests_are_consistent() -> None:
    checker.check_manifests()


def test_lock_covers_direct_dependencies() -> None:
    lock = checker.check_lock()
    assert "discord-py" in lock
    assert "mcp" in lock


def test_third_party_imports_are_declared() -> None:
    checker.check_imports(checker.check_lock())


def test_lock_matches_installed_environment() -> None:
    assert locker.main(["--check"]) == 0
