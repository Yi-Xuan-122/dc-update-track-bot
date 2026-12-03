"""Custom 工具标记的严格解析。"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from src.chat.tool_src.tool_base import ToolLexer, ToolParser
from src.llm.types import ToolCall

_PATTERN = re.compile(
    r"<custom_tool_call>(.*?)(?:</custom_tool_call>|$)", re.DOTALL
)
_MAX_TEXT_BYTES = 64 * 1024
_MAX_TOKENS = 4096


@dataclass(frozen=True)
class CustomToolParse:
    call: ToolCall | None
    model_text: str
    error: str | None = None


def parse_custom_tool(text: str) -> CustomToolParse | None:
    # 先判断是否存在工具标记；没有标记的长文本是普通回复，
    # 不能误报为工具调用语法错误。
    match = _PATTERN.search(text)
    if match is None:
        return None
    if len(text.encode("utf-8")) > _MAX_TEXT_BYTES:
        return CustomToolParse(None, text, "工具调用文本超过上限")
    content = match.group(1).strip()
    model_text = (
        text
        if "</custom_tool_call>" in text
        else text + "</custom_tool_call>"
    )
    try:
        tokens = ToolLexer(content).tokenize()
        if len(tokens) > _MAX_TOKENS:
            raise ValueError("工具调用 token 数超过上限")
        parsed = ToolParser(tokens, content).parse()
        name = parsed.get("name")
        arguments = parsed.get("args")
        if not isinstance(name, str) or not name:
            raise ValueError("工具名称无效")
        if not isinstance(arguments, dict):
            raise ValueError("工具参数必须是对象")
        return CustomToolParse(
            ToolCall(
                id=f"custom-{uuid.uuid4().hex}",
                name=name,
                arguments=arguments,
            ),
            model_text,
        )
    except Exception as exc:
        return CustomToolParse(None, model_text, str(exc)[:500])
