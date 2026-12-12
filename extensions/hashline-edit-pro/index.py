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
from .auto_read_all import build_auto_read_all_injection, auto_read_all_budget
from .constants import AUTO_READ_ALL_CUSTOM_TYPE
from .batch import plan_assistant_message, register_default_planners, finalize_turn
from .renderers import render_edit_call, render_edit_result, render_read_result, render_grep_result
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


def _with_renderers(defn):
    """Attach extension-provided TUI renderers so tau's TUI consults them (approach (a))."""
    name = defn.get("name")
    if name in ("replace", "replace_match", "insert", "copy", "move", "undo_last_change"):
        defn["renderCall"] = lambda args, theme, _t=name: render_edit_call(_t, args, theme)
        defn["renderResult"] = render_edit_result
    elif name == "read":
        defn["renderResult"] = render_read_result
    elif name == "grep":
        defn["renderResult"] = render_grep_result
    return defn


def activate(api):
    flags = current_edit_flags()
    register_default_planners()

    for register in (reg_read, reg_replace, reg_replace_match, reg_insert, reg_copy, reg_move, reg_grep, reg_undo):
        api.register_tool(_with_renderers(register(api, flags)))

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

    def on_before_agent_start(event, ctx):
        config = read_config()
        mode = config.get("autoReadAll") or "off"
        if mode == "off":
            return
        cwd = ctx.get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        # Inject at most once per session.
        try:
            session_manager = ctx.get("sessionManager")
            if session_manager is not None:
                for entry in session_manager.get_entries():
                    if entry.get("type") == "custom_message" and entry.get("customType") == AUTO_READ_ALL_CUSTOM_TYPE:
                        return
        except Exception:
            pass
        ignore = config.get("autoReadAllIgnore") or []
        require_git = config.get("autoReadAllRequireGit", True)
        model = ctx.get("model")
        budget = auto_read_all_budget(model, mode)
        try:
            injection = build_auto_read_all_injection(cwd, budget, mode, ignore, require_git)
        except Exception:
            return
        if not injection:
            return
        ctx.ui.notify(f"Auto-read all: attached {injection['files']} file(s)", "info")
        return {"message": {"customType": AUTO_READ_ALL_CUSTOM_TYPE, "content": injection["text"], "display": False}}

    api.on("before_agent_start", on_before_agent_start)

    def on_message_end(event, ctx):
        # Group multiple same-file edits in this assistant message into one batch commit.
        message = event.get("message")
        cwd = ctx.get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        try:
            plan_assistant_message(message, cwd)
        except Exception:
            pass

    api.on("message_end", on_message_end)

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
