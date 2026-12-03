"""错误分类。

分类用于重试策略、日志聚合与告警，不替代具体异常类型。
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Mapping


class ErrorCategory(str, Enum):
    CONFIG = "config"
    STARTUP = "startup"
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    PROTOCOL = "protocol"
    AUTHORIZATION = "authorization"
    BUDGET = "budget"
    OUTCOME_UNKNOWN = "outcome_unknown"
    INTERNAL = "internal"


class AppError(Exception):
    """应用错误基类。

    context 只能存放可安全记录的结构化字段，调用方不得放入密钥、
    完整对话、图片内容或托管奖品正文。
    """

    category: ErrorCategory = ErrorCategory.INTERNAL
    retryable: bool = False
    default_code: str = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        self.context = dict(context or {})

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category.value,
            "retryable": self.retryable,
            "message": self.message,
            "context": dict(self.context),
        }


class ConfigError(AppError):
    category = ErrorCategory.CONFIG
    default_code = "config_invalid"


class StartupError(AppError):
    category = ErrorCategory.STARTUP
    default_code = "startup_failed"


class TransientError(AppError):
    category = ErrorCategory.TRANSIENT
    retryable = True
    default_code = "transient_failure"


class PermanentError(AppError):
    category = ErrorCategory.PERMANENT
    default_code = "permanent_failure"


class ProtocolError(AppError):
    category = ErrorCategory.PROTOCOL
    default_code = "protocol_error"


class AuthorizationError(AppError):
    category = ErrorCategory.AUTHORIZATION
    default_code = "access_denied"


class BudgetExceeded(AppError):
    category = ErrorCategory.BUDGET
    default_code = "budget_exceeded"


class OutcomeUnknown(AppError):
    """外部副作用结果不确定。

    该错误明确不可重试，调用方必须先核实持久化事实或外部状态。
    """

    category = ErrorCategory.OUTCOME_UNKNOWN
    retryable = False
    default_code = "outcome_unknown"


_TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
)


def classify_exception(exc: BaseException) -> tuple[ErrorCategory, bool]:
    """返回错误分类与是否可重试。

    仅覆盖进程内可判定的情况；外部协议错误由各适配层在捕获时
    转换为带明确分类的 AppError，不在本函数内猜测。
    """

    if isinstance(exc, AppError):
        return exc.category, exc.retryable
    if isinstance(exc, _TRANSIENT_EXCEPTIONS):
        return ErrorCategory.TRANSIENT, True
    return ErrorCategory.INTERNAL, False
