"""hashline-edit-pro — Python port of pi-hashline-edit-pro for tau.

Entry point. ``activate(api)`` registers the anchored read/replace/insert/undo tools,
the /clear-anchors and /hashline-config commands, and the session + tool-result hooks
(remove the built-in ``edit``, auto-read a file after ``write``).

Ported from https://github.com/YuGiMob/pi-hashline-edit-pro (see CREDITS.md).
"""

from __future__ import annotations

from .config import read_config
from .edit_common import current_edit_flags
from .tools.read import reg_read
from .tools.replace import reg_replace
from .tools.replace_match import reg_replace_match
from .tools.copy_move import reg_copy, reg_move
from .tools.grep import reg_grep
from .write_hook import served_hash_echo_denial
from .tools.insert import reg_insert
from .tools.undo import reg_undo, clear_undo
from . import anchor_registry


def _auto_read_notice(path: str, cwd: str, mode: str):
    """Build the post-write auto-read notice (anchored preview, or a line-count summary)."""
    from .file_reader import read_norm_file
    from .hashline.hash import MAX_HASH_LINES
    from .hash_store import load_hash_store
    from .utils import split_lines

    norm = read_norm_file(path, cwd, {"maxLines": MAX_HASH_LINES, "store": load_hash_store()})
    if mode == "summary":
        line_count = len(split_lines(norm["normalized"]))
        noun = "line" if line_count == 1 else "lines"
        return (
            f"\n\n--- Auto-read (hashline anchors) ---\n{line_count} {noun} written. "
            "No anchors are served after a write: read the range you want to edit."
        )
    from .tools.read import fmt_read_preview

    preview = fmt_read_preview(norm["normalized"], {}, norm["fileHashes"], norm["absolutePath"])
    return f"\n\n--- Auto-read (hashline anchors) ---\n{preview['text']}"


def activate(api):
    flags = current_edit_flags()

    for register in (reg_read, reg_replace, reg_replace_match, reg_insert, reg_copy, reg_move, reg_grep, reg_undo):
        api.register_tool(register(api, flags))

    def on_session_start(event, ctx):
        active = api.get_active_tools()
        if "edit" in active:
            api.set_active_tools([name for name in active if name != "edit"])

    def on_tool_result(event, ctx):
        if event.get("isError") or event.get("toolName") != "write":
            return
        config = read_config()
        if config.get("autoRead") is False:
            return
        mode = config.get("autoReadWrite") or "full"
        if mode == "off":
            return
        data = event.get("input") or {}
        path = data.get("path")
        if not isinstance(path, str):
            return
        cwd = ctx.get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        try:
            notice = _auto_read_notice(path, cwd, mode)
        except Exception:
            return
        from tau.ai.types import TextContent

        content = list(event.get("content") or [])
        content.append(TextContent(text=notice))
        return {"content": content}

    api.on("session_start", on_session_start)
    api.on("tool_result", on_tool_result)

    def on_tool_call(event, ctx):
        if event.get("toolName") != "write":
            return
        data = event.get("input") or {}
        path = data.get("path")
        content = data.get("content")
        if not isinstance(path, str) or not isinstance(content, str):
            return
        cwd = ctx.get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        try:
            reason = served_hash_echo_denial(path, content, cwd)
        except Exception:
            return
        if reason:
            return {"block": True, "reason": reason}

    api.on("tool_call", on_tool_call)

    def clear_anchors_handler(args, ctx):
        anchor_registry.clear_registry()
        ctx.ui.notify("Anchor claims cleared for this session", "info")

    api.register_command("clear-anchors", {
        "description": "Clear this session's anchor claims (anchors are re-claimed on the next read)",
        "handler": clear_anchors_handler,
    })

    def config_handler(args, ctx):
        config = read_config()
        summary = ", ".join(f"{key}={value}" for key, value in sorted(config.items()))
        ctx.ui.notify(f"hashline config: {summary}", "info")

    api.register_command("hashline-config", {
        "description": "Show the hashline settings (auto-read, grep, copy/move, replace_match, path, strict input)",
        "handler": config_handler,
    })
