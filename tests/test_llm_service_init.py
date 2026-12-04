"""LLMService 构造阶段的静态预检与资源创建顺序。"""

from __future__ import annotations

import pytest

from src.config import LLMSettings
from src.llm.service import LLMService
from src.llm.types import LLMConfigError


def test_invalid_settings_are_rejected_before_transport_creation(
    monkeypatch,
) -> None:
    created: list[object] = []

    def fake_transport(*args, **kwargs):
        created.append((args, kwargs))
        raise AssertionError("预检失败时不得创建 Transport")

    monkeypatch.setattr("src.llm.service.Transport", fake_transport)

    with pytest.raises(LLMConfigError):
        LLMService(
            LLMSettings(
                format="openai",
                model="test-model",
                body_argument="- stream: false",
            )
        )

    assert created == []
