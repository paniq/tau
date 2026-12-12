"""Port of tau-ai/src/utils/text.ts."""

from __future__ import annotations

from typing import Union


def content_text(content, separator: str = "\n") -> str:
    if isinstance(content, str):
        return content
    texts = []
    for block in content:
        btype = block["type"] if isinstance(block, dict) else block.type
        if btype == "text":
            texts.append(block["text"] if isinstance(block, dict) else block.text)
    return separator.join(texts)

def get_system_message_text(message) -> str:
    content = message.content if not isinstance(message, dict) else message.get("content", "")
    sections = message.sections if not isinstance(message, dict) else message.get("sections")
    parts = [content_text(content)]
    for text in (sections or {}).values():
        if text is not None:
            parts.append(text)
    return "\n\n".join(part for part in parts if len(part) > 0)


def render_system_message_update(message) -> str:
    content = message.content if not isinstance(message, dict) else message.get("content", "")
    sections = message.sections if not isinstance(message, dict) else message.get("sections")
    parts: list[str] = []
    text = content_text(content)
    if len(text) > 0:
        parts.append(text)
    for name, value in (sections or {}).items():
        if value is None:
            parts.append(f'Removed system prompt section "{name}".')
        else:
            parts.append(f'Updated system prompt section "{name}":\n\n{value}')
    return "\n\n".join(parts)