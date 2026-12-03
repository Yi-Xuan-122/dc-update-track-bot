"""生成与校验 requirements.lock。

生成模式从 requirements.txt 的直接依赖出发，解析当前环境中已安装的
生产依赖闭包并写入固定版本。校验模式只读取文件与环境元数据。
"""

from __future__ import annotations

import re
import sys
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / "requirements.lock"

_LOCK_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s#]+)$")
_HEADER = (
    "# 本文件由 scripts/lock_requirements.py 生成，请勿手工编辑。\n"
    "# 重新生成: python scripts/lock_requirements.py\n"
    "# 校验: python scripts/lock_requirements.py --check\n"
    "# 版本取自通过 tests 与 pyright 的已安装环境，目标为 CPython 3.11。\n"
)


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _direct_requirements() -> list[str]:
    names: list[str] = []
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or text.startswith("-r"):
            continue
        names.append(Requirement(text).name)
    if not names:
        raise ValueError("requirements.txt 没有直接依赖")
    return names


def _marker_allows(requirement: Requirement) -> bool:
    if requirement.marker is None:
        return True
    try:
        return requirement.marker.evaluate({"extra": ""})
    except Exception:
        return False


def _production_closure() -> dict[str, str]:
    versions: dict[str, str] = {}
    stack = list(_direct_requirements())
    while stack:
        name = stack.pop()
        key = normalize_name(name)
        if key in versions:
            continue
        try:
            version = metadata.version(name)
        except metadata.PackageNotFoundError as exc:
            raise ValueError(f"当前环境未安装生产依赖: {name}") from exc
        versions[key] = version
        for raw in metadata.requires(name) or []:
            try:
                requirement = Requirement(raw)
            except Exception:
                continue
            if _marker_allows(requirement):
                stack.append(requirement.name)
    return versions


def _read_lock() -> dict[str, str]:
    lock: dict[str, str] = {}
    for line in LOCK_PATH.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        match = _LOCK_LINE.fullmatch(text)
        if match is None:
            raise ValueError(f"requirements.lock 存在非固定版本行: {text}")
        key = normalize_name(match.group(1))
        if key in lock:
            raise ValueError(f"requirements.lock 存在重复包: {key}")
        lock[key] = match.group(2)
    return lock


def check() -> list[str]:
    closure = _production_closure()
    lock = _read_lock()
    problems: list[str] = []
    for name in sorted(set(closure) - set(lock)):
        problems.append(f"锁定文件缺少闭包包: {name}")
    for name in sorted(set(lock) - set(closure)):
        problems.append(f"锁定文件包含不再需要的包: {name}")
    for name in sorted(set(closure) & set(lock)):
        if closure[name] != lock[name]:
            problems.append(
                f"版本不一致: {name} 环境 {closure[name]}，锁定 {lock[name]}"
            )
    return problems


def write() -> None:
    closure = _production_closure()
    lines = [_HEADER.rstrip("\n"), ""]
    lines.extend(f"{name}=={closure[name]}" for name in sorted(closure))
    LOCK_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    unknown = [arg for arg in args if arg != "--check"]
    if unknown:
        print(f"未知参数: {' '.join(unknown)}", file=sys.stderr)
        return 2
    try:
        if "--check" in args:
            problems = check()
            if problems:
                for problem in problems:
                    print(problem, file=sys.stderr)
                return 1
            print("requirements.lock 与当前环境一致。")
            return 0
        write()
        print("requirements.lock 已重新生成。")
        return 0
    except (OSError, ValueError) as exc:
        print(f"依赖锁定失败: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
