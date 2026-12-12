"""Port of tau-coding-agent/src/core/messages.ts: custom message types and conversion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Union

COMPACTION_SUMMARY_PREFIX = """The conversation history before this point was compacted into the following summary:

<summary>
"""
COMPACTION_SUMMARY_SUFFIX = """
</summary>"""
BRANCH_SUMMARY_PREFIX = """The following is a summary of a branch that this conversation came back from:

<summary>
"""
BRANCH_SUMMARY_SUFFIX = """</summary>"""


@dataclass
class BashExecutionMessage:
    role: str = "bashExecution"
    command: str = ""
    output: str = ""
    exit_code: Optional[int] = None
    cancelled: bool = False
    truncated: bool = False
    full_output_path: Optional[str] = None
    full_output_error: Optional[str] = None
    timestamp: int = 0
    exclude_from_context: Optional[bool] = None

    def to_dict(self) -> dict:
        d = {
            "role": self.role,
            "command": self.command,
            "output": self.output,
            "exitCode": self.exit_code,
            "cancelled": self.cancelled,
            "truncated": self.truncated,
            "timestamp": self.timestamp,
        }
        if self.full_output_path is not None:
            d["fullOutputPath"] = self.full_output_path
        if self.full_output_error is not None:
            d["fullOutputError"] = self.full_output_error
        if self.exclude_from_context is not None:
            d["excludeFromContext"] = self.exclude_from_context
        return d


@dataclass
class CustomMessage:
    role: str = "custom"
    custom_type: str = ""
    content: Union[str, list] = ""
    display: bool = False
    details: Any = None
    timestamp: int = 0

    def to_dict(self) -> dict:
        d = {
            "role": self.role,
            "customType": self.custom_type,
            "content": self.content,
            "display": self.display,
            "timestamp": self.timestamp,
        }
        if self.details is not None:
            d["details"] = self.details
        return d


@dataclass
class BranchSummaryMessage:
    role: str = "branchSummary"
    summary: str = ""
    from_id: Optional[str] = None
    timestamp: int = 0

    def to_dict(self) -> dict:
        return {"role": self.role, "summary": self.summary, "fromId": self.from_id, "timestamp": self.timestamp}


@dataclass
class CompactionSummaryMessage:
    role: str = "compactionSummary"
    summary: str = ""
    tokens_before: int = 0
    timestamp: int = 0

    def to_dict(self) -> dict:
        return {"role": self.role, "summary": self.summary, "tokensBefore": self.tokens_before, "timestamp": self.timestamp}


def _iso_to_ms(timestamp: str) -> int:
    from datetime import datetime, timezone

    try:
        return int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def bash_execution_to_text(msg: BashExecutionMessage) -> str:
    text = f"Ran `{msg.command}`\n"
    if msg.output:
        text += f"```\n{msg.output}\n```"
    else:
        text += "(no output)"
    if msg.cancelled:
        text += "\n\n(command cancelled)"
    elif msg.exit_code is not None and msg.exit_code != 0:
        text += f"\n\nCommand exited with code {msg.exit_code}"
    if msg.truncated:
        text += f"\n\n[{bash_truncation_note(msg)}]"
    return text


def bash_truncation_note(msg) -> str:
    full_output_path = msg.full_output_path if isinstance(msg, dict) else msg.full_output_path
    full_output_error = msg.full_output_error if isinstance(msg, dict) else msg.full_output_error
    if full_output_path:
        return f"Output truncated. Full output: {full_output_path}"
    if full_output_error:
        return f"Output truncated. Could not save the full output: {full_output_error}"
    return "Output truncated"


def create_branch_summary_message(summary: str, from_id: str, timestamp: str) -> BranchSummaryMessage:
    return BranchSummaryMessage(summary=summary, from_id=from_id, timestamp=_iso_to_ms(timestamp))


def create_compaction_summary_message(summary: str, tokens_before: int, timestamp: str) -> CompactionSummaryMessage:
    return CompactionSummaryMessage(summary=summary, tokens_before=tokens_before, timestamp=_iso_to_ms(timestamp))


def create_custom_message(custom_type: str, content, display: bool, details, timestamp: str) -> CustomMessage:
    return CustomMessage(custom_type=custom_type, content=content, display=display, details=details, timestamp=_iso_to_ms(timestamp))


def convert_to_llm(messages) -> list:
    """Port of convertToLlm: AgentMessage[] -> LLM Messages (custom roles become user messages)."""
    from ..ai.types import TextContent

    result = []
    for m in messages:
        role = m.role if not isinstance(m, dict) else m.get("role")
        if role == "bashExecution":
            exclude = m.exclude_from_context if not isinstance(m, dict) else m.get("excludeFromContext")
            if exclude:
                continue
            bash_msg = m if isinstance(m, BashExecutionMessage) else BashExecutionMessage(**{
                "command": m.get("command", ""), "output": m.get("output", ""),
                "exit_code": m.get("exitCode"), "cancelled": m.get("cancelled", False),
                "truncated": m.get("truncated", False), "full_output_path": m.get("fullOutputPath"),
                "full_output_error": m.get("fullOutputError"), "timestamp": m.get("timestamp", 0),
                "exclude_from_context": m.get("excludeFromContext"),
            })
            result.append({"role": "user", "content": [TextContent(text=bash_execution_to_text(bash_msg))], "timestamp": bash_msg.timestamp})
        elif role == "custom":
            custom = m if isinstance(m, CustomMessage) else CustomMessage(
                custom_type=m.get("customType", ""), content=m.get("content", ""),
                display=m.get("display", False), details=m.get("details"), timestamp=m.get("timestamp", 0),
            )
            content = [TextContent(text=custom.content)] if isinstance(custom.content, str) else custom.content
            result.append({"role": "user", "content": content, "timestamp": custom.timestamp})
        elif role == "branchSummary":
            result.append(
                {
                    "role": "user",
                    "content": [TextContent(text=BRANCH_SUMMARY_PREFIX + m.summary + BRANCH_SUMMARY_SUFFIX)],
                    "timestamp": m.timestamp if not isinstance(m, dict) else m.get("timestamp", 0),
                }
            )
        elif role == "compactionSummary":
            result.append(
                {
                    "role": "user",
                    "content": [
                        TextContent(
                            text=COMPACTION_SUMMARY_PREFIX + m.summary + COMPACTION_SUMMARY_SUFFIX
                        )
                    ],
                    "timestamp": m.timestamp if not isinstance(m, dict) else m.get("timestamp", 0),
                }
            )
        elif role in ("system", "user", "assistant", "toolResult"):
            result.append(m)
    return result