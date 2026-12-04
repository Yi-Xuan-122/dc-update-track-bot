"""Provider 静态预检边界回归测试。

覆盖 Endpoint（端口、主机、控制字符、模型替换、旧版 `#` 语义）与
Header（控制字符、编码、认证头、固定头冲突、流式差异）。预检不得
发起 DNS 查询、网络探测或实际 API 请求。
"""

from __future__ import annotations

import pytest

from src.config import LLMSettings, load_config
from src.config_reload import prepare_reload
from src.core.errors import ConfigError
from src.llm.providers import validate_provider_settings
from src.llm.providers.base import resolve_endpoint
from src.llm.types import LLMConfigError

FORMATS = ("openai", "gemini", "anthropic")

BASE_ENV = {
    "DISCORD_TOKEN": "offline-token",
    "TARGET_GUILD_IDS": "100",
    "ADMIN_IDS": "1",
    "ALLOWED_CHANNELS": "10",
    "LLM_ALLOW_CHANNELS": "10",
    "MYSQL_USER": "bot",
    "MYSQL_PASSWORD": "pw",
    "MYSQL_DATABASE": "bot",
    "LLM_CHAT_SETUP": "0",
    "SUMMARY_SETUP": "0",
    "LOTTERY_SETUP": "1",
    "BASE_URL": "https://example.invalid/v1",
    "MODEL": "offline-model",
    "LLM_API_KEY": "offline-key",
}


def settings(**overrides: object) -> LLMSettings:
    values: dict[str, object] = {
        "format": "openai",
        "base_url": "https://api.example.com",
        "model": "gpt-4o",
    }
    values.update(overrides)
    return LLMSettings(**values)  # type: ignore[arg-type]


def reject(config: LLMSettings, reason: str) -> LLMConfigError:
    with pytest.raises(LLMConfigError) as info:
        validate_provider_settings(config)
    assert info.value.stage == "config_preflight"
    assert info.value.reason == reason
    return info.value


@pytest.mark.parametrize("format_name", FORMATS)
def test_non_numeric_port_is_rejected(format_name: str) -> None:
    error = reject(
        settings(format=format_name, base_url="https://api.example.com:abc"),
        "endpoint_invalid",
    )
    assert error.field == "BASE_URL"


@pytest.mark.parametrize("format_name", FORMATS)
@pytest.mark.parametrize("port", ["0", "65536", "99999"])
def test_out_of_range_port_is_rejected(format_name: str, port: str) -> None:
    reject(
        settings(
            format=format_name,
            base_url=f"https://api.example.com:{port}",
        ),
        "endpoint_port_invalid",
    )


@pytest.mark.parametrize("format_name", FORMATS)
def test_missing_hostname_is_rejected(format_name: str) -> None:
    reject(
        settings(format=format_name, base_url="https://:443"),
        "endpoint_host_missing",
    )


@pytest.mark.parametrize("format_name", FORMATS)
@pytest.mark.parametrize(
    "base_url",
    [
        "http://127.0.0.1:8080",
        "http://[::1]:8080",
        "http://192.168.10.5:8000",
        "http://10.0.0.7",
        "http://llm_server:8000",
        "http://localhost:11434",
        "https://api.example.com/v1",
    ],
)
def test_legal_hosts_are_accepted(format_name: str, base_url: str) -> None:
    validate_provider_settings(settings(format=format_name, base_url=base_url))


@pytest.mark.parametrize("format_name", FORMATS)
def test_custom_endpoint_with_model_placeholder_is_accepted(
    format_name: str,
) -> None:
    validate_provider_settings(
        settings(
            format=format_name,
            base_url="",
            endpoint="https://proxy.example.com/{model}/chat",
        )
    )


@pytest.mark.parametrize("format_name", FORMATS)
def test_endpoint_control_character_is_rejected(format_name: str) -> None:
    reject(
        settings(
            format=format_name,
            base_url="",
            endpoint="https://proxy.example.com/\x00chat",
        ),
        "endpoint_invalid",
    )


def test_exact_endpoint_hash_keeps_legacy_semantics() -> None:
    config = settings(base_url="https://proxy.example.com/exact/chat#")
    validate_provider_settings(config)
    assert (
        resolve_endpoint(
            config,
            "https://api.openai.com",
            config.model,
            "/v1/chat/completions",
        )
        == "https://proxy.example.com/exact/chat"
    )


def test_exact_endpoint_expands_model_placeholder() -> None:
    config = settings(
        model="gpt-4o#", base_url="https://proxy.example.com/{model}/chat#"
    )
    validate_provider_settings(config)
    assert (
        resolve_endpoint(
            config,
            "https://api.openai.com",
            "gpt-4o",
            "/v1/chat/completions",
        )
        == "https://proxy.example.com/gpt-4o/chat"
    )


def test_model_is_checked_after_normalization() -> None:
    reject(settings(model="#"), "model_empty")


def test_model_with_control_character_is_rejected() -> None:
    reject(settings(model="gpt\n4o"), "model_invalid")


def test_header_value_with_nul_is_rejected() -> None:
    error = reject(
        settings(additional_header="- X-Test: a\x00b"),
        "header_value_invalid",
    )
    assert error.field == "X-Test"


def test_header_value_must_be_ascii() -> None:
    reject(
        settings(additional_header="- X-Test: \u4e2d\u6587"),
        "header_value_invalid",
    )


def test_api_key_with_control_character_is_rejected() -> None:
    error = reject(
        settings(api_key="key\nvalue"),
        "header_value_invalid",
    )
    assert error.field == "API_KEY"
    assert "key" not in error.message


def test_legal_custom_headers_are_accepted() -> None:
    validate_provider_settings(
        settings(
            additional_header=(
                "- X-Request-Source: dcbot\n"
                "- X-Trace: a\tb\n"
                "- X-Numeric: 3"
            )
        )
    )


@pytest.mark.parametrize(
    ("format_name", "header"),
    [
        ("openai", "- Authorization: Bearer other"),
        ("anthropic", "- x-api-key: other"),
        ("gemini", "- x-goog-api-key: other"),
        ("anthropic", "- anthropic-version: 1999-01-01"),
    ],
)
def test_auth_header_conflicts_are_rejected(
    format_name: str, header: str
) -> None:
    error = reject(
        settings(
            format=format_name, api_key="top-secret", additional_header=header
        ),
        "protected_header_conflict",
    )
    assert "top-secret" not in error.message


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "value", ["application/json", "text/event-stream"]
)
def test_accept_override_conflicts_in_some_stream_mode(
    stream: bool, value: str
) -> None:
    reject(
        settings(
            stream=stream, additional_header=f"- Accept: {value}"
        ),
        "protected_header_conflict",
    )


def test_matching_content_type_header_is_accepted() -> None:
    validate_provider_settings(
        settings(additional_header="- Content-Type: application/json")
    )


def test_invalid_candidate_endpoint_is_not_published() -> None:
    from src.config import get_config, set_config

    current = load_config(
        env=dict(BASE_ENV), runtime_file=None, require_secrets=True
    )
    set_config(current)

    bad_env = dict(BASE_ENV)
    bad_env["BASE_URL"] = "https://example.invalid:99999/v1"
    with pytest.raises(ConfigError):
        prepare_reload(
            current,
            env=bad_env,
            runtime_file=None,
            require_secrets=True,
        )

    assert get_config() is current
