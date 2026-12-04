"""思考结束标签兼容性的纯函数级回归测试。

覆盖 ``</think>`` 与 ``</thinking>`` 两种结束标记的正文分离语义，以及
Custom Tool Call 解析、``<||reply_end||>`` 控制字符和流式分片场景。
"""

from __future__ import annotations

import pytest

from src.chat.chat_src import compose_display_text
from src.core.thinking import THINKING_END_TAGS, extract_reply_body
from src.tools.custom_parser import parse_custom_tool


def test_supported_end_tags() -> None:
    assert THINKING_END_TAGS == ("</think>", "</thinking>")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 仅使用原有结束标记。
        ("思考内容</think>正文", "正文"),
        # 仅使用另一种结束标记。
        ("思考内容</thinking>正文", "正文"),
        # 两种结束标记混合出现，取文本位置最后的。
        ("前</thinking>中</think>正文", "正文"),
        ("前</think>中</thinking>正文", "正文"),
        # 同一结束标记重复出现，取最后一次。
        ("一</think>二</think>正文", "正文"),
        ("一</thinking>二</thinking>正文", "正文"),
        # 只有结束标记，没有开始标记。
        ("无开始标记</think>正文", "正文"),
        ("无开始标记</thinking>正文", "正文"),
        # 不存在任何受支持的标签，保持原文并去除首尾空白。
        ("纯正文", "纯正文"),
        ("  纯正文  ", "纯正文"),
        ("<thinking>未闭合的思考", "<thinking>未闭合的思考"),
        # 不支持的变体不得被当作结束标记。
        ("思考</think >正文", "思考</think >正文"),
        # 结束标记之后没有正文。
        ("只有思考</think>", ""),
        ("只有思考</thinking>\n   ", ""),
    ],
)
def test_extract_reply_body(text: str, expected: str) -> None:
    assert extract_reply_body(text) == expected


def test_multiline_thinking_and_multiline_body() -> None:
    text = (
        "第一行思考\n"
        "第二行思考</thinking>\n"
        "正文第一行\n"
        "正文第二行"
    )
    assert extract_reply_body(text) == "正文第一行\n正文第二行"


def test_end_tag_split_across_stream_chunks() -> None:
    """聚合后的文本过滤与标签在分片边界被切开无关。"""

    text = "多行思考\n第二行</thinking>\n\n正文第一行\n正文第二行"
    expected = "正文第一行\n正文第二行"
    for cut in range(len(text) + 1):
        chunks = (text[:cut], text[cut:])
        assert extract_reply_body("".join(chunks)) == expected


def test_custom_mode_trims_reply_end_before_thinking() -> None:
    """``<||reply_end||>`` 先截断，其后内容不再参与正文判断。"""

    raw = "前言</thinking>正文<||reply_end||>续写</thinking>不应显示"
    assert compose_display_text(raw, "custom") == "正文"


def test_custom_mode_without_reply_end() -> None:
    assert compose_display_text("前言</think>正文", "custom") == "正文"


def test_non_custom_mode_keeps_control_marker() -> None:
    """Native 与 Disabled 模式不解析 ``<||reply_end||>``，保持原有语义。"""

    assert compose_display_text("正文<||reply_end||>", "native") == (
        "正文<||reply_end||>"
    )
    assert compose_display_text("思考</think>", "disabled") == ""


@pytest.mark.parametrize("tag", ["</think>", "</thinking>"])
def test_custom_tool_parse_keeps_thinking_text(tag: str) -> None:
    """Agent 内部上下文保留思考文本，只由展示层过滤。"""

    text = (
        f"思考内容{tag}"
        '<custom_tool_call>name="echo", "text"="hi"</custom_tool_call>'
    )
    parsed = parse_custom_tool(text)

    assert parsed is not None
    assert parsed.error is None
    assert parsed.call is not None
    assert parsed.call.name == "echo"
    assert parsed.call.arguments == {"text": "hi"}
    assert parsed.model_text == text


@pytest.mark.parametrize("tag", ["</think>", "</thinking>"])
def test_custom_tool_result_round_trip_keeps_text(tag: str) -> None:
    """补全缺失闭合标记的既有行为不受标签类型影响。"""

    text = f"思考{tag}" '<custom_tool_call>name="echo", "text"="hi"'
    parsed = parse_custom_tool(text)

    assert parsed is not None
    assert parsed.error is None
    assert parsed.model_text == text + "</custom_tool_call>"
