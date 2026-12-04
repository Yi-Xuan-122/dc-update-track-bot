"""日志脱敏。

所有进入日志的文本先经过本模块处理。规则只覆盖可判定的模式，
调用方仍不得主动记录密钥、完整对话、图片内容或托管奖品正文。
"""

from __future__ import annotations

import re

_MAX_TEXT_LENGTH = 16 * 1024

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer 凭据必须整体替换；只替换 Bearer 会残留后续 token。
    (
        re.compile(
            r"(?i)\b(authorization|api[-_]?key|access[-_]?token|refresh[-_]?token|"
            r"password|secret|token)\b(\s*[:=]\s*)bearer\s+[^\s,;\"']+"
        ),
        r"\1\2***",
    ),
    (
        re.compile(
            r"(?i)\b(authorization|api[-_]?key|access[-_]?token|refresh[-_]?token|"
            r"password|secret|token)\b(\s*[:=]\s*)([^\s,;\"']+)"
        ),
        r"\1\2***",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer ***"),
    (
        re.compile(r"(?i)\bdata:[a-z0-9.+/-]+;base64,[A-Za-z0-9+/=]+"),
        "data:***",
    ),
    (
        re.compile(
            r"\b[A-Za-z0-9_-]{20,30}\.[A-Za-z0-9_-]{6,10}\.[A-Za-z0-9_-]{25,40}\b"
        ),
        "***",
    ),
    (
        re.compile(r"(?i)(https?://)([^/\s:@]+):([^/\s@]+)@"),
        r"\1***:***@",
    ),
)


def redact(text: str, max_length: int = _MAX_TEXT_LENGTH) -> str:
    """返回脱敏并限长后的文本。

    截断只作用于普通文本；结构化数据不得依赖本函数达到安全目的。
    """

    if not text:
        return ""
    result = text
    for pattern, replacement in _RULES:
        result = pattern.sub(replacement, result)
    if len(result) > max_length:
        result = result[:max_length] + "...(truncated)"
    return result


def safe_url(url: str) -> str:
    """移除 URL 中的 userinfo、query 与 fragment，仅保留 scheme/host/path。"""

    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            return "***"
        host = parts.hostname or ""
        if parts.port is not None:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except (ValueError, TypeError):
        return "***"
