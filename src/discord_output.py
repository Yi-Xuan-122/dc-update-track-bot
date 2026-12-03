"""Discord 消息分块输出。

从旧 src/llm.py 抽离，避免 LLM Provider 依赖 Discord 展示逻辑。
"""

from __future__ import annotations

import re


def smart_split_message(text: str, max_length: int = 1900) -> list[str]:
    if not text:
        return []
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


def _split_large_code_block(code_block: str, max_length: int) -> list[str]:
    first_line_end = code_block.find("\n")
    if first_line_end == -1:
        return [
            code_block[index : index + max_length]
            for index in range(0, len(code_block), max_length)
        ]

    header = code_block[:first_line_end].strip()
    language = header.lstrip("`").strip()
    content = code_block[first_line_end + 1 : -3]

    sub_chunks: list[str] = []
    current_sub = header + "\n"
    footer_len = 5

    for line in content.split("\n"):
        line_with_nl = line + "\n"
        if len(current_sub) + len(line_with_nl) + footer_len > max_length:
            if not current_sub.endswith("\n"):
                current_sub += "\n"
            current_sub += "```"
            sub_chunks.append(current_sub)
            current_sub = f"```{language}\n"

            if len(current_sub) + len(line_with_nl) + footer_len > max_length:
                available_space = max_length - len(current_sub) - footer_len
                remaining_line = line_with_nl
                while len(remaining_line) > available_space:
                    part = remaining_line[:available_space]
                    remaining_line = remaining_line[available_space:]
                    current_sub += part + "```"
                    sub_chunks.append(current_sub)
                    current_sub = f"```{language}\n"
                    available_space = max_length - len(current_sub) - footer_len
                current_sub += remaining_line
            else:
                current_sub += line_with_nl
        else:
            current_sub += line_with_nl

    if current_sub.strip() != f"```{language}":
        stripped = current_sub.strip()
        if not stripped.endswith("```"):
            if not current_sub.endswith("\n") and not current_sub.endswith("```"):
                current_sub += "\n"
            if not current_sub.endswith("```"):
                current_sub += "```"
        sub_chunks.append(current_sub)

    return sub_chunks
