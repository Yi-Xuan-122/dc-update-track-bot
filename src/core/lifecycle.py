"""应用与模块生命周期。

状态转换必须显式合法；重复的启动/停止意图不产生重复转换。
健康状态由各所有者主动上报，不从日志推断。
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


class LifecycleError(RuntimeError):
    pass


class ApplicationState(str, Enum):
    CREATED = "created"
    INITIALIZING = "initializing"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


APP_TRANSITIONS: Mapping[ApplicationState, frozenset[ApplicationState]] = {
    ApplicationState.CREATED: frozenset(
        {ApplicationState.INITIALIZING, ApplicationState.STOPPING}
    ),
    ApplicationState.INITIALIZING: frozenset(
        {ApplicationState.RUNNING, ApplicationState.STOPPING, ApplicationState.FAILED}
    ),
    ApplicationState.RUNNING: frozenset(
        {ApplicationState.STOPPING, ApplicationState.FAILED}
    ),
    ApplicationState.STOPPING: frozenset(
        {ApplicationState.STOPPED, ApplicationState.FAILED}
    ),
    ApplicationState.FAILED: frozenset({ApplicationState.STOPPING}),
    ApplicationState.STOPPED: frozenset(),
}


@dataclass
class ApplicationLifecycle:
    """进程级生命周期持有者。

    transition 对相同目标幂等；终态 STOPPED 不可离开。
    """

    clock: Callable[[], datetime.datetime] = utc_now
    state: ApplicationState = ApplicationState.CREATED
    changed_at: datetime.datetime = field(default_factory=utc_now)
    failure_reason: str | None = None

    def can_transition(self, target: ApplicationState) -> bool:
        if target is self.state:
            return True
        return target in APP_TRANSITIONS[self.state]

    def transition(self, target: ApplicationState, reason: str | None = None) -> None:
        if target is self.state:
            return
        if not self.can_transition(target):
            raise LifecycleError(
                f"非法应用状态转换: {self.state.value} -> {target.value}"
            )
        self.state = target
        self.changed_at = self.clock()
        if target is ApplicationState.FAILED:
            self.failure_reason = reason or "unspecified"

    def begin(self) -> None:
        self.transition(ApplicationState.INITIALIZING)

    def mark_running(self) -> None:
        self.transition(ApplicationState.RUNNING)

    def begin_stop(self) -> None:
        if self.state is ApplicationState.STOPPED:
            return
        self.transition(ApplicationState.STOPPING)

    def mark_stopped(self) -> None:
        self.transition(ApplicationState.STOPPED)

    def fail(self, reason: str) -> None:
        if self.state is ApplicationState.STOPPED:
            raise LifecycleError("已停止的应用不能进入失败状态")
        self.transition(ApplicationState.FAILED, reason)

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "changed_at": self.changed_at.isoformat(),
            "failure_reason": self.failure_reason,
        }


class ModuleState(str, Enum):
    DISABLED = "disabled"
    STARTING = "starting"
    RUNNING = "running"
    DEGRADED = "degraded"
    FAILED = "failed"
    STOPPING = "stopping"
    STOPPED = "stopped"


MODULE_TRANSITIONS: Mapping[ModuleState, frozenset[ModuleState]] = {
    ModuleState.DISABLED: frozenset({ModuleState.STARTING}),
    ModuleState.STARTING: frozenset(
        {ModuleState.RUNNING, ModuleState.FAILED, ModuleState.STOPPING}
    ),
    ModuleState.RUNNING: frozenset(
        {ModuleState.DEGRADED, ModuleState.FAILED, ModuleState.STOPPING}
    ),
    ModuleState.DEGRADED: frozenset(
        {ModuleState.RUNNING, ModuleState.FAILED, ModuleState.STOPPING}
    ),
    ModuleState.FAILED: frozenset({ModuleState.STARTING, ModuleState.STOPPING}),
    ModuleState.STOPPING: frozenset({ModuleState.STOPPED, ModuleState.FAILED}),
    ModuleState.STOPPED: frozenset({ModuleState.STARTING, ModuleState.DISABLED}),
}


@dataclass
class ModuleHealth:
    name: str
    state: ModuleState = ModuleState.STOPPED
    last_success_at: datetime.datetime | None = None
    last_failure_at: datetime.datetime | None = None
    error_code: str | None = None
    active_failures: int = 0
    details: dict[str, Any] = field(default_factory=dict)

    def snapshot(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "state": self.state.value,
            "last_success_at": _iso(self.last_success_at),
            "last_failure_at": _iso(self.last_failure_at),
            "error_code": self.error_code,
            "active_failures": self.active_failures,
            "details": dict(self.details),
        }


def _iso(value: datetime.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class HealthRegistry:
    """有界模块健康登记表。

    注册数量达到上限后拒绝新模块，避免无界增长；拒绝会记录在
    last_rejection 中，供 /admin health 展示。
    """

    def __init__(
        self,
        max_modules: int = 128,
        clock: Callable[[], datetime.datetime] = utc_now,
    ) -> None:
        if max_modules <= 0:
            raise ValueError("max_modules 必须为正整数")
        self.max_modules = max_modules
        self.clock = clock
        self._modules: dict[str, ModuleHealth] = {}
        self.last_rejection: str | None = None

    def register(self, name: str, state: ModuleState = ModuleState.STOPPED) -> ModuleHealth:
        existing = self._modules.get(name)
        if existing is not None:
            return existing
        if len(self._modules) >= self.max_modules:
            self.last_rejection = name
            raise LifecycleError(f"健康登记表已满，拒绝注册模块: {name}")
        health = ModuleHealth(name=name, state=state)
        self._modules[name] = health
        return health

    def get(self, name: str) -> ModuleHealth:
        try:
            return self._modules[name]
        except KeyError as exc:
            raise LifecycleError(f"未注册的模块: {name}") from exc

    def set_state(
        self,
        name: str,
        target: ModuleState,
        *,
        error_code: str | None = None,
    ) -> None:
        health = self.get(name)
        if target is health.state:
            if error_code is not None:
                health.error_code = error_code
            return
        if target not in MODULE_TRANSITIONS[health.state]:
            raise LifecycleError(
                f"非法模块状态转换: {name} {health.state.value} -> {target.value}"
            )
        health.state = target
        health.error_code = error_code

    def record_success(self, name: str, details: Mapping[str, Any] | None = None) -> None:
        health = self.get(name)
        health.last_success_at = self.clock()
        health.active_failures = 0
        health.error_code = None
        if details:
            health.details.update(details)

    def record_failure(
        self,
        name: str,
        error_code: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        health = self.get(name)
        health.last_failure_at = self.clock()
        health.active_failures += 1
        health.error_code = error_code
        if details:
            health.details.update(details)

    def snapshot(self) -> dict[str, Any]:
        return {
            "modules": {name: item.snapshot() for name, item in self._modules.items()},
            "rejected": self.last_rejection,
            "count": len(self._modules),
            "max_modules": self.max_modules,
        }
