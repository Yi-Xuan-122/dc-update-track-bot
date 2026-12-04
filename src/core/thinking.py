"""正文中的思考标签分离。

本模块只处理模型正文里的文本标签，不涉及 Provider 原生的结构化
reasoning/thinking 字段；原生字段仍由 src/llm 的类型定义与各 Provider
实现维护，不得与正文标签混用。
"""

from __future__ import annotations

# 不同 Provider、模型与 Assistant Prefix Prompt 使用的思考结束标记，
# 语义均为“思考结束，其后是正式正文”。
THINKING_END_TAGS: tuple[str, ...] = ("</think>", "</thinking>")


def extract_reply_body(text: str) -> str:
    """返回最后一个思考结束标记之后的正文。

    没有受支持的结束标记时返回去除首尾空白的原文。存在多个结束标记
    时，无论标记类型是否相同，都以文本位置最后出现的一个为准，保持
    ``rsplit(..., 1)`` 的既有语义。开始标记不参与判断，因此不要求开始
    标记与结束标记同名。
    """

    start = -1
    width = 0
    for tag in THINKING_END_TAGS:
        position = text.rfind(tag)
        if position > start:
            start = position
            width = len(tag)
    if start < 0:
        return text.strip()
    return text[start + width :].strip()
