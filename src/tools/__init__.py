"""工具运行时导出。"""

from typing import Any, TYPE_CHECKING

from src.tools.models import (
       Authority,
    Effect,
    ToolContext,
    ToolDefinition,
    ToolPolicy,
    ToolResultRecord,
    ToolSnapshot,
    ToolSource,
    ToolStatus,
)
from src.tools.registry import ToolRegistrationError, ToolRegistry

if TYPE_CHECKING:
    from src.tools.runtime import ToolRuntime


def __getattr__(name: str) -> Any:
    if name == "ToolRuntime":
        from src.tools.runtime import ToolRuntime

        return ToolRuntime
    raise AttributeError(name)

__all__ = [  # pyright: ignore[reportUnsupportedDunderAll]
    "Authority",
    "Effect",
    "ToolContext",
    "ToolDefinition",
    "ToolPolicy",
    "ToolRegistrationError",
    "ToolRegistry",
    "ToolResultRecord",
    "ToolRuntime",
    "ToolSnapshot",
    "ToolSource",
    "ToolStatus",
]
