from __future__ import annotations

import pytest

from src.core.lifecycle import (
    ApplicationLifecycle,
    ApplicationState,
    HealthRegistry,
    LifecycleError,
    ModuleState,
)


def test_application_happy_path() -> None:
    lifecycle = ApplicationLifecycle()
    lifecycle.begin()
    lifecycle.mark_running()
    lifecycle.begin_stop()
    lifecycle.mark_stopped()
    assert lifecycle.state is ApplicationState.STOPPED


def test_application_invalid_transition() -> None:
    lifecycle = ApplicationLifecycle()
    lifecycle.begin()
    with pytest.raises(LifecycleError):
        lifecycle.mark_stopped()


def test_application_repeated_start_is_idempotent() -> None:
    lifecycle = ApplicationLifecycle()
    lifecycle.begin()
    lifecycle.begin()
    assert lifecycle.state is ApplicationState.INITIALIZING


def test_application_terminal_state_is_irreversible() -> None:
    lifecycle = ApplicationLifecycle()
    lifecycle.begin()
    lifecycle.mark_running()
    lifecycle.begin_stop()
    lifecycle.mark_stopped()
    with pytest.raises(LifecycleError):
        lifecycle.begin()


def test_application_failure_is_recorded_and_can_be_cleaned() -> None:
    lifecycle = ApplicationLifecycle()
    lifecycle.begin()
    lifecycle.fail("db_unavailable")
    assert lifecycle.failure_reason == "db_unavailable"
    lifecycle.begin_stop()
    lifecycle.mark_stopped()
    assert lifecycle.state is ApplicationState.STOPPED


def test_created_application_can_stop() -> None:
    lifecycle = ApplicationLifecycle()
    lifecycle.begin_stop()
    lifecycle.mark_stopped()
    assert lifecycle.state is ApplicationState.STOPPED


def test_module_state_transitions() -> None:
    registry = HealthRegistry()
    registry.register("database")
    registry.set_state("database", ModuleState.STARTING)
    registry.set_state("database", ModuleState.RUNNING)
    registry.record_success("database", {"pool_size": 10})
    registry.record_failure("database", "query_failed")
    assert registry.get("database").active_failures == 1
    registry.record_success("database")
    assert registry.get("database").active_failures == 0
    with pytest.raises(LifecycleError):
        registry.set_state("database", ModuleState.DISABLED)


def test_module_failed_can_restart() -> None:
    registry = HealthRegistry()
    registry.register("mcp")
    registry.set_state("mcp", ModuleState.STARTING)
    registry.set_state("mcp", ModuleState.FAILED, error_code="auth")
    registry.set_state("mcp", ModuleState.STARTING)
    assert registry.get("mcp").state is ModuleState.STARTING


def test_registry_capacity_is_bounded() -> None:
    registry = HealthRegistry(max_modules=1)
    registry.register("a")
    with pytest.raises(LifecycleError):
        registry.register("b")
    assert registry.last_rejection == "b"
    snapshot = registry.snapshot()
    assert snapshot["count"] == 1
    assert snapshot["max_modules"] == 1


def test_registry_rejects_unknown_module() -> None:
    registry = HealthRegistry()
    with pytest.raises(LifecycleError):
        registry.set_state("missing", ModuleState.RUNNING)
