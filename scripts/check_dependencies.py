"""依赖声明、锁定文件与 import 审计。

本脚本只读取仓库文件与当前 Python 环境元数据，不访问网络。
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

IMPORT_TO_DISTRIBUTION = {
    "PIL": "pillow",
    "aiomysql": "aiomysql",
    "discord": "discord-py",
    "dotenv": "python-dotenv",
    "httpx": "httpx",
    "httpx2": "httpx2",
    "jsonschema": "jsonschema",
    "mcp": "mcp",
    "psutil": "psutil",
    "trafilatura": "trafilatura",
}

_LOCK_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s#]+)$")
_REQUIREMENT_LINE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:[<>=!~][^#\s]*)?\s*(?:#.*)?$"
)


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _read_lines(path: Path) -> list[str]:
    if not path.is_file():
        raise ValueError(f"缺少文件: {path.name}")
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def check_lock() -> dict[str, str]:
    """读取并校验 requirements.lock，返回规范化名称到版本的映射。"""

    lock: dict[str, str] = {}
    for line in _read_lines(ROOT / "requirements.lock"):
        match = _LOCK_LINE.fullmatch(line)
        if match is None:
            raise ValueError(f"requirements.lock 存在非固定版本行: {line}")
        name = normalize_name(match.group(1))
        if name in lock:
            raise ValueError(f"requirements.lock 存在重复包: {name}")
        lock[name] = match.group(2)
    if not lock:
        raise ValueError("requirements.lock 为空")
    return lock


def _direct_requirements() -> list[str]:
    names: list[str] = []
    for line in _read_lines(ROOT / "requirements.txt"):
        match = _REQUIREMENT_LINE.fullmatch(line)
        if match is None:
            raise ValueError(f"requirements.txt 存在无法解析的行: {line}")
        names.append(normalize_name(match.group(1)))
    if not names:
        raise ValueError("requirements.txt 为空")
    return names


def check_manifests() -> None:
    """校验直接依赖均被锁定，且开发依赖复用同一锁定集合。"""

    lock = check_lock()
    missing = sorted(set(_direct_requirements()) - set(lock))
    if missing:
        raise ValueError(f"requirements.lock 缺少直接依赖: {', '.join(missing)}")
    dev_lines = _read_lines(ROOT / "requirements-dev.txt")
    if "-r requirements.lock" not in dev_lines:
        raise ValueError("requirements-dev.txt 未复用 requirements.lock")
    for line in dev_lines:
        if line.startswith("-r "):
            continue
        if _LOCK_LINE.fullmatch(line) is None:
            raise ValueError(f"开发依赖必须固定版本: {line}")


def _iter_imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                yield node.module.split(".")[0]


def check_imports(lock: dict[str, str]) -> None:
    """校验源码中的第三方顶层导入都已声明并锁定。"""

    stdlib = set(sys.stdlib_module_names) | {"__future__", "src"}
    paths = [ROOT / "main.py"] + sorted((ROOT / "src").rglob("*.py"))
    for path in paths:
        for module in _iter_imports(path):
            if module in stdlib or module.startswith("_"):
                continue
            distribution = IMPORT_TO_DISTRIBUTION.get(module)
            if distribution is None:
                raise ValueError(
                    f"{path.relative_to(ROOT)} 的导入 {module} 未登记发行包映射"
                )
            if normalize_name(distribution) not in lock:
                raise ValueError(
                    f"{path.relative_to(ROOT)} 依赖 {distribution} "
                    "未出现在 requirements.lock"
                )


def main() -> int:
    try:
        check_manifests()
        check_imports(check_lock())
    except (OSError, SyntaxError, ValueError) as exc:
        print(f"依赖检查失败: {exc}", file=sys.stderr)
        return 1
    print("依赖声明、锁定文件与 import 审计一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
