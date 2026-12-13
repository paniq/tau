"""Port of src/structured.ts — structured result payloads for tool outputs.

The node build attaches a machine-readable ``structuredContent`` to each tool result
(read/grep/edit/undo) so programmatic callers get typed data instead of re-parsing the
model-facing text. This module ports the runtime helpers; the typebox output schemas are
omitted because the port does not consume ``output_schema``.

Note: in the port ``structured_content`` is transient — it is exposed to the ``tool_result``
extension hook but is not persisted onto the session ``ToolResultMessage`` (matching node,
where only codemode consumes it).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - annotation only
    from tau.agent_core.agent_loop import AgentToolResult

from .hashline.alphabet import HASH_CLASS
from .hashline.hash import HASH_SEP
from .utils import io_error_code

_LIVE_DIFF_ROW_RE = re.compile(rf"^[+ ]({HASH_CLASS})│(.*)$")
_DIFF_TRUNCATION_MARKER = "[diff truncated at"
_ERROR_CODE_RE = re.compile(r"\[([EWH]_[A-Z0-9_]+)\]")

EDIT_VERBS = {
    "replace": "replaced",
    "replace_match": "replaced",
    "insert": "inserted",
    "copy": "copied",
    "move": "moved",
    "replaced": "replaced",
    "inserted": "inserted",
    "copied": "copied",
    "moved": "moved",
    "undone": "undone",
    "edited": "edited",
}


def anchored_line(line: int, text: str, anchor: str) -> dict:
    return {"line": line, "text": text, "anchor": anchor, "rendered": f"{anchor}{HASH_SEP}{text}"}


def anchored_lines_from_diff(diff: str, line_numbers=None) -> list:
    rows = diff.split("\n")
    lines: list = []
    seen = set()
    for index, row in enumerate(rows):
        match = _LIVE_DIFF_ROW_RE.match(row)
        if not match:
            continue
        anchor = match.group(1)
        line = line_numbers[index] if line_numbers is not None and index < len(line_numbers) else None
        if anchor in seen or not isinstance(line, int) or isinstance(line, bool):
            continue
        seen.add(anchor)
        lines.append(anchored_line(line, match.group(2), anchor))
    return lines


def diff_anchors_omitted(diff: str) -> bool:
    return _DIFF_TRUNCATION_MARKER in diff


def to_edit_verb(verb):
    if verb is None:
        return "replaced"
    return EDIT_VERBS.get(verb, "replaced")


def message_of(error) -> str:
    return str(error)


def structured_error(error) -> dict:
    message = message_of(error)
    match = _ERROR_CODE_RE.search(message)
    code = match.group(1) if match else (io_error_code(error) or "E_TOOL")
    return {"ok": False, "kind": "error", "error": {"code": code, "message": message}}


def structured_failure(error, details) -> "AgentToolResult":
    """Build an error tool result carrying the structured error payload (node: structuredFailure)."""
    from tau.agent_core.agent_loop import AgentToolResult
    from tau.ai.types import TextContent

    structured_content = structured_error(error)
    return AgentToolResult(
        content=[TextContent(text=structured_content["error"]["message"])],
        details=details,
        structured_content=structured_content,
        is_error=True,
    )


def with_structured_errors(signal, details, run):
    """Run ``run`` (returning an AgentToolResult); on failure return a structured error result.

    Mirrors node's ``withStructuredErrors``: an abort signal re-raises, anything else becomes
    a ``structured_failure`` so the error code survives in ``structured_content``.
    """
    try:
        return run()
    except Exception as error:  # noqa: BLE001 - mirrors node's catch-all
        if signal is not None and getattr(signal, "aborted", False):
            raise
        return structured_failure(error, details)


def with_structured_text(content, text):
    if content is None:
        return None
    if not isinstance(content, dict):
        return content
    return {**content, "text": text}
