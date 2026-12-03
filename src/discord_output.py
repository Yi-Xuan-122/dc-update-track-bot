"""Discord 消息分块输出。

从旧 src/llm.py 抽离，避免 LLM Provider 依赖 Discord 展示逻辑。
"""

from __future__ import annotations

import re


def smart_split_message(text: str, max_length: int = 1900) -> list[str]:
    if not text:
        return []
    if max_length <= 0:
        # 非法上限下直接返回原文，保证分块循环不会失去正向进展。
        return [text]
    if len(text) <= max_length:
        return [text]

    chunks: list[str] = []
    current_chunk = ""
    parts = re.split(r"(```[\s\S]*?```)", text)

    for part in parts:
        if not part:
            continue
        is_code_block = part.startswith("```") and part.endswith("```")
        part_len = len(part)

        if is_code_block:
            if part_len > max_length:
                if current_chunk:
                    chunks.append(current_chunk)
                    current_chunk = ""
                chunks.extend(_split_large_code_block(part, max_length))
            else:
                if len(current_chunk) + part_len > max_length:
                    if current_chunk:
                        chunks.append(current_chunk)
                    current_chunk = part
                else:
                    current_chunk += part
            continue

        if len(current_chunk) + part_len <= max_length:
            current_chunk += part
            continue

        lines = part.split("\n")
        for index, line in enumerate(lines):
            line_text = line + ("\n" if index < len(lines) - 1 else "")
            if len(current_chunk) + len(line_text) > max_length:
                if current_chunk:
                    chunks.append(current_chunk)
                    current_chunk = ""
                if len(line_text) > max_length:
                    while len(line_text) > max_length:
                        chunks.append(line_text[:max_length])
                        line_text = line_text[max_length:]
                    current_chunk = line_text
                else:
                    current_chunk = line_text
            else:
                current_chunk += line_text

    if current_chunk:
        chunks.append(current_chunk)
    return chunks


def _split_plain_text(text: str, max_length: int) -> list[str]:
    if max_length <= 0:
        return [text]
    return [
        text[index : index + max_length]
        for index in range(0, len(text), max_length)
    ]


def _close_code_block(text: str) -> str:
    if not text.endswith("\n"):
        text += "\n"
    return text + "```"


def _split_large_code_block(code_block: str, max_length: int) -> list[str]:
    if max_length <= 0:
        return [code_block]
    first_line_end = code_block.find("\n")
    if first_line_end == -1:
        return _split_plain_text(code_block, max_length)

    header = code_block[:first_line_end].strip()
    language = header.lstrip("`").strip()
    content = code_block[first_line_end + 1 : -3]
    reopen = f"```{language}\n"
    footer_len = len("\n```")
    empty_markers = {header, reopen.strip()}

    # 代码块头部和尾部本身已经放不下一个字符时，整个代码块降级
    # 为普通文本分块，避免可用容量为零或负数。
    if len(reopen) + footer_len + 1 > max_length:
        return _split_plain_text(code_block, max_length)

    sub_chunks: list[str] = []
    current = header + "\n"

    for line in content.split("\n"):
        line_with_nl = line + "\n"
        if len(current) + len(line_with_nl) + footer_len <= max_length:
            current += line_with_nl
            continue
        if current.strip() not in empty_markers:
            sub_chunks.append(_close_code_block(current))
        current = reopen
        available = max_length - len(current) - footer_len
        remaining = line_with_nl
        while remaining and len(remaining) > available:
            if available <= 0:
                sub_chunks.extend(_split_plain_text(remaining, max_length))
                remaining = ""
                break
            part = remaining[:available]
            remaining = remaining[available:]
            sub_chunks.append(current + part + "\n```")
            current = reopen
            available = max_length - len(current) - footer_len
        if remaining:
            current += remaining

    if current.strip() not in empty_markers:
        sub_chunks.append(_close_code_block(current))
    return sub_chunks
