"""验证解释器退出阶段不会再次等待阻塞的日志 Handler。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_SCRIPT = r"""
import logging
import threading

from src.core.logging import LoggingConfig, LoggingRuntime


class BlockingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        return None

    def flush(self) -> None:
        self.acquire()
        try:
            self.entered.set()
            threading.Event().wait(60)
        finally:
            self.release()

    def close(self) -> None:
        return None


runtime = LoggingRuntime(
    LoggingConfig(stdout_enabled=False, flush_timeout=0.2)
)
runtime.start()
runtime._handlers = [BlockingHandler()]
runtime.shutdown()
print("shutdown-returned")
"""


def test_interpreter_exit_does_not_wait_for_blocked_handler() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "shutdown-returned" in result.stdout
