from __future__ import annotations

from io import BytesIO
from typing import Any, Dict

import pytest
from PIL import Image

from src.chat.tool_src.tool_base import BaseTool
from src.llm.media import _verify_image
from src.llm.types import ImagePart, LLMError
from src.tools.custom_parser import parse_custom_tool
from src.tools.models import (
    ToolContext,
    ToolPolicy,
    ToolResultRecord,
    ToolStatus,
)
from src.tools.registry import ToolRegistrationError, ToolRegistry, _coerce_output


class EchoTool(BaseTool):
    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "echo text"

    @property
    def parameters(self) -> Dict[str, Any]:
        return {"text": {"type": "STRING"}}

    @property
    def required_parameters(self):
        return ["text"]

    async def execute(self, text: str, **kwargs) -> dict:
        return {"echo": text}


class AdminTool(EchoTool):
    @property
    def name(self) -> str:
        return "admin_tool"

    @property
    def requires_admin(self) -> bool:
        return True


class CallerTool(EchoTool):
    @property
    def name(self) -> str:
        return "caller_tool"

    @property
    def authority(self) -> str:
        return "CALLER_AUTHORITY"

    @property
    def required_permissions(self):
        return ["manage_guild"]


class BadSchemaTool(EchoTool):
    @property
    def name(self) -> str:
        return "bad_schema"

    @property
    def parameters(self):
        return {"x": {"type": 123}}


def context(
    admin: bool = False, permissions: frozenset[str] = frozenset()
) -> ToolContext:
    return ToolContext(
        agent_id="a",
        user_id=1,
        guild_id=2,
        channel_id=3,
        trigger_message_id=4,
        is_admin=admin,
        guild_permissions=permissions,
    )


def test_local_schema_required_and_optional() -> None:
    registry = ToolRegistry()
    registry.register_local(EchoTool())
    definition = registry.visible(context())[0]
    assert definition.input_schema["type"] == "object"
    assert definition.input_schema["required"] == ["text"]
    assert definition.input_schema["properties"]["text"]["type"] == "string"


def test_name_conflict_is_rejected() -> None:
    registry = ToolRegistry()
    registry.register_local(EchoTool())
    with pytest.raises(ToolRegistrationError):
        registry.register_local(EchoTool())


def test_admin_visibility_and_authority() -> None:
    registry = ToolRegistry()
    registry.register_local(AdminTool())
    assert registry.visible(context(False)) == ()
    assert len(registry.visible(context(True))) == 1


def test_caller_authority_uses_guild_permissions() -> None:
    registry = ToolRegistry()
    registry.register_local(CallerTool())
    assert registry.visible(context(False)) == ()
    assert registry.visible(
        context(False, frozenset({"manage_guild"}))
    )


def test_validation_reports_missing_required() -> None:
    registry = ToolRegistry()
    registry.register_local(EchoTool())
    registration = registry.resolve("echo")
    assert registration is not None
    assert registry.validate_arguments(registration, {"text": "x"}) is None
    assert registry.validate_arguments(registration, {}) is not None


def test_invalid_schema_is_rejected() -> None:
    registry = ToolRegistry()
    with pytest.raises(ToolRegistrationError):
        registry.register_local(BadSchemaTool())


def test_custom_parser_accepts_string_array_and_number() -> None:
    parsed = parse_custom_tool(
        '<custom_tool_call>name="echo", "text"="hi", '
        '"items"=["a", 1], "ok"=true</custom_tool_call>'
    )
    assert parsed is not None
    assert parsed.error is None
    assert parsed.call is not None
    assert parsed.call.name == "echo"
    assert parsed.call.arguments == {"text": "hi", "items": ["a", 1], "ok": True}
    assert parsed.model_text.endswith("</custom_tool_call>")


def test_custom_parser_reports_syntax_error() -> None:
    parsed = parse_custom_tool("<custom_tool_call>bad</custom_tool_call>")
    assert parsed is not None
    assert parsed.call is None
    assert parsed.error


def test_long_plain_reply_is_not_tool_error() -> None:
    assert parse_custom_tool("x" * 70000) is None


def test_custom_parser_rejects_ambiguous_arguments() -> None:
    for text in (
        '<custom_tool_call>name="echo", "x"=-</custom_tool_call>',
        '<custom_tool_call>name="echo", "x"="unterminated</custom_tool_call>',
        '<custom_tool_call>name="echo", "x"=1, "x"=2</custom_tool_call>',
        '<custom_tool_call>name="echo", "x"="a\\q"</custom_tool_call>',
    ):
        parsed = parse_custom_tool(text)
        assert parsed is not None
        assert parsed.call is None
        assert parsed.error


def test_tool_policy_defaults() -> None:
    policy = ToolPolicy()
    assert policy.effect.value == "READ_ONLY"
    assert policy.authority.value == "AGENT_AUTHORITY"


def test_structured_image_output_is_extracted() -> None:
    image = ImagePart(data=b"\x89PNG\r\n", mime_type="image/png")
    output = _coerce_output({"value": 1, "_tool_images": [image]})
    assert output.images == (image,)
    structured = output.structured
    assert isinstance(structured, dict)
    assert "_tool_images" not in structured
    assert structured == {"value": 1}


def test_image_decode_verification() -> None:
    buffer = BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format="PNG")
    _verify_image(buffer.getvalue(), "image/png")
    with pytest.raises(LLMError):
        _verify_image(b"not-an-image", "image/png")


def test_tool_result_preserves_provider_call_id() -> None:
    record = ToolResultRecord(
        call_id="internal-1",
        name="lookup",
        status=ToolStatus.SUCCESS,
        content="ok",
        provider_id="native-1",
    )
    result = record.to_llm_result()
    assert result.call_id == "internal-1"
    assert result.provider_id == "native-1"
