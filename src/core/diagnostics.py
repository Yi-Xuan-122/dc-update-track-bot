"""有界、脱敏的诊断字段提取。"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

_MAX_CHAIN = 4
_MAX_HOST = 253
_MAX_SUMMARY = 160


def safe_hostname(url: str) -> str:
    """只返回 URL 主机名，不包含路径、查询参数或 userinfo。"""

    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host.lower()[:_MAX_HOST]


def exception_chain_types(exc: BaseException | None, limit: int = _MAX_CHAIN) -> str:
    """返回有限的异常类型链，不读取任何异常消息。"""

    if exc is None:
        return ""
    names: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and len(names) < limit:
        marker = id(current)
        if marker in seen:
            break
        seen.add(marker)
        names.append(type(current).__name__)
        nested = current.__cause__ or current.__context__
        current = nested if isinstance(nested, BaseException) else None
    return " <- ".join(names)


def llm_error_fields(exc: BaseException) -> dict[str, Any]:
    """提取 LLMError 兼容的安全字段。"""

    return {
        "error_code": getattr(exc, "category", None),
        "http_status": getattr(exc, "status", None),
        "retryable": getattr(exc, "retryable", None),
        "stage": getattr(exc, "stage", None),
        "reason": getattr(exc, "reason", None),
    }


def bounded_summary(text: str, limit: int = _MAX_SUMMARY) -> str:
    """压缩空白并截断，仅用于应用自身构造的可信错误消息。"""

    compact = " ".join(str(text).split())
    return compact[:limit]


def was_logged(exc: BaseException) -> bool:
    """返回该异常是否已经由底层模块输出过 Warning。

    图片失败可能在 Media、LLM 与 Agent 三层被观察到。用异常对象上的
    临时标记保证同一次失败只产生一条 Warning，避免诊断日志被重复写入。
    """

    return bool(getattr(exc, "_dcbot_logged", False))


def mark_logged(exc: BaseException) -> None:
    """标记异常已经输出过 Warning。"""

    try:
        setattr(exc, "_dcbot_logged", True)
    except (AttributeError, TypeError):
        return
