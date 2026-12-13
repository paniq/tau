"""hashline-edit-pro — Python port of pi-hashline-edit-pro for tau.

Entry point. ``activate(api)`` registers the anchored read/replace/insert/undo tools,
the /clear-anchors and /hashline-config commands, and the session/tool hooks: remove the
built-in ``edit``, auto-read a file after ``write``, group same-file edits into one batch,
and apply model gating (fall back to the vanilla read/grep and drop the anchored tools on
models matched by ``disableOnModels``).

Ported from https://github.com/YuGiMob/pi-hashline-edit-pro (see CREDITS.md).
"""

from __future__ import annotations

from .config import read_config, read_config_with_status, get_undo_retention_days
from .edit_common import current_edit_flags, edit_tool_enabled
from .tools.read import reg_read
from .tools.replace import reg_replace
from .tools.replace_match import reg_replace_match
from .tools.copy_move import reg_copy, reg_move
from .tools.grep import reg_grep
from .write_hook import served_hash_echo_denial
from .auto_read_all import build_auto_read_all_injection, auto_read_all_budget
from .constants import AUTO_READ_ALL_CUSTOM_TYPE
from .batch import plan_assistant_message, register_default_planners, finalize_turn
from .renderers import (
    render_edit_call,
    render_edit_result,
    render_grep_call,
    render_grep_result,
    render_read_call,
    render_read_result,
)
from .preview import PREVIEWS
from .tools.insert import reg_insert
from .tools.undo import reg_undo, clear_undo
from .model_gate import ANCHOR_TOOL_NAMES, model_disabled
from . import anchor_registry
from . import hash_store
from .fs_write import resolve_in_cwd
from .paths import to_cwd
from .served import serve_rows


def _ctx_get(ctx, key):
    if isinstance(ctx, dict):
        return ctx.get(key)
    return getattr(ctx, key, None)


def _auto_read_notice(path: str, cwd: str, mode: str):
    """Build the post-write auto-read notice (anchored preview, or a line-count summary)."""
    from .file_reader import read_norm_file
    from .hashline.hash import MAX_HASH_LINES
    from .utils import split_lines

    norm = read_norm_file(path, cwd, {"maxLines": MAX_HASH_LINES, "store": hash_store.load_hash_store()})
    if mode == "summary":
        line_count = len(split_lines(norm["normalized"]))
        noun = "line" if line_count == 1 else "lines"
        return (
            f"\n\n--- Auto-read (hashline anchors) ---\n{line_count} {noun} written. "
            "No anchors are served after a write: read the range you want to edit."
        )
    from .tools.read import fmt_read_preview

    preview = fmt_read_preview(norm["normalized"], {}, norm["fileHashes"], norm["absolutePath"])
    file_lines = split_lines(norm["normalized"])
    serve_rows(norm["absolutePath"], norm["fileHashes"], file_lines, preview["servedHashes"])
    reclaim = anchor_registry.format_anchor_reclaim_notice(anchor_registry.take_reclaimed_paths())
    text = f"\n\n--- Auto-read (hashline anchors) ---\n{preview['text']}"
    if reclaim:
        text += f"\n\n{reclaim}"
    return text


def _with_renderers(defn):
    """Attach extension-provided TUI renderers so tau's TUI consults them (approach (a))."""
    name = defn.get("name")
    if name in ("replace", "replace_match", "insert", "copy", "move", "undo_last_change"):
        defn["renderCall"] = lambda args, theme, context=None, _t=name: render_edit_call(_t, args, theme, context)
        defn["renderResult"] = render_edit_result
    elif name == "read":
        defn["renderCall"] = render_read_call
        defn["renderResult"] = render_read_result
    elif name == "grep":
        defn["renderCall"] = render_grep_call
        defn["renderResult"] = render_grep_result
    preview_fn = PREVIEWS.get(name)
    if preview_fn is not None:
        defn["preview"] = preview_fn
    return defn


def _vanilla_read_def(cwd):
    """Built-in (non-anchored) read tool definition, used when a model is gated."""
    from tau.coding_agent.tools.read import create_read_tool, READ_TOOL_SYSTEM_PROMPT_CONTRIBUTION

    tool = create_read_tool(cwd)
    return {
        "name": tool.name,
        "label": getattr(tool, "label", "read"),
        "description": tool.description,
        "parameters": tool.parameters,
        "execute": tool.execute,
        "promptSnippet": READ_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"],
        "promptGuidelines": READ_TOOL_SYSTEM_PROMPT_CONTRIBUTION["guidelines"],
        "outputSchema": getattr(tool, "output_schema", None),
        "executionMode": getattr(tool, "execution_mode", None),
    }


def _vanilla_grep_def(cwd):
    """Built-in (non-anchored) grep tool definition, used when grep is disabled or gated."""
    from tau.coding_agent.tools.grep import create_grep_tool, GREP_TOOL_SYSTEM_PROMPT_CONTRIBUTION

    tool = create_grep_tool(cwd)
    return {
        "name": tool.name,
        "label": getattr(tool, "label", "grep"),
        "description": tool.description,
        "parameters": tool.parameters,
        "execute": tool.execute,
        "promptSnippet": GREP_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"],
        "promptGuidelines": GREP_TOOL_SYSTEM_PROMPT_CONTRIBUTION["guidelines"],
        "outputSchema": getattr(tool, "output_schema", None),
        "executionMode": getattr(tool, "execution_mode", None),
    }


def _config_enables_tool(tool, config):
    if tool == "grep":
        return config.get("anchorGrepEnabled") is True
    return edit_tool_enabled(tool, {
        "replaceMatchEnabled": config.get("replaceMatchEnabled") is not False,
        "copyMoveEnabled": config.get("copyMoveEnabled") is not False,
    })


def activate(api):
    flags = current_edit_flags()
    register_default_planners()

    for register in (reg_read, reg_replace, reg_replace_match, reg_insert, reg_copy, reg_move, reg_grep, reg_undo):
        api.register_tool(_with_renderers(register(api, flags)))

    # -- model-gating state (port of index.ts syncModelGate) -----------------------
    gate = {
        "disable_on_models": [],
        "read_on_disabled_models": "vanilla",
        "grep_enabled": True,
        "read_flavor": "anchored",
        "read_flavor_cwd": None,
        "grep_flavor": "anchored",
        "grep_flavor_cwd": None,
        "base_anchor_tools": set(),
        "gate_applied": False,
    }

    def _refresh_edit_tools():
        current_flags = current_edit_flags()
        if gate["read_flavor"] != "vanilla":
            api.register_tool(_with_renderers(reg_read(api, current_flags)))
        api.register_tool(_with_renderers(reg_replace(api, current_flags)))
        api.register_tool(_with_renderers(reg_replace_match(api, current_flags)))
        api.register_tool(_with_renderers(reg_insert(api, current_flags)))
        api.register_tool(_with_renderers(reg_copy(api, current_flags)))
        api.register_tool(_with_renderers(reg_move(api, current_flags)))
        if gate["grep_flavor"] == "vanilla" and gate["grep_flavor_cwd"] is not None:
            api.register_tool(_vanilla_grep_def(gate["grep_flavor_cwd"]))
        else:
            api.register_tool(_with_renderers(reg_grep(api, current_flags)))
        api.register_tool(_with_renderers(reg_undo(api, current_flags)))

    def sync_model_gate(model, cwd):
        disable_on = gate["disable_on_models"]
        gated = bool(disable_on) and model_disabled(model, disable_on)
        # read flavor: gated + "vanilla" -> built-in read; otherwise restore anchored.
        if gated and gate["read_on_disabled_models"] == "vanilla":
            if gate["read_flavor"] != "vanilla" or gate["read_flavor_cwd"] != cwd:
                api.register_tool(_vanilla_read_def(cwd))
                gate["read_flavor"] = "vanilla"
                gate["read_flavor_cwd"] = cwd
        elif gate["read_flavor"] == "vanilla":
            gate["read_flavor"] = "anchored"
            gate["read_flavor_cwd"] = None
            _refresh_edit_tools()
        # grep flavor: anchored only when enabled and not gated.
        grep_flavor_wanted = "anchored" if (gate["grep_enabled"] and not gated) else "vanilla"
        if grep_flavor_wanted == "vanilla":
            if gate["grep_flavor"] != "vanilla" or gate["grep_flavor_cwd"] != cwd:
                api.register_tool(_vanilla_grep_def(cwd))
                gate["grep_flavor"] = "vanilla"
                gate["grep_flavor_cwd"] = cwd
        elif gate["grep_flavor"] == "vanilla":
            gate["grep_flavor"] = "anchored"
            gate["grep_flavor_cwd"] = None
            _refresh_edit_tools()
        # active tool set
        if gated:
            active = [t for t in api.get_active_tools() if t != "edit"]
            gated_tools = [t for t in ANCHOR_TOOL_NAMES if t != "grep" and (gate["read_on_disabled_models"] != "vanilla" or t != "read")]
            api.set_active_tools([t for t in active if t not in gated_tools])
            gate["gate_applied"] = True
            return
        if not gate["gate_applied"]:
            current = api.get_active_tools()
            without_edit = [t for t in current if t != "edit"]
            if len(without_edit) != len(current):
                api.set_active_tools(without_edit)
            return
        gate["gate_applied"] = False
        config = read_config()
        enabled = [t for t in ANCHOR_TOOL_NAMES if t == "read" or (t in gate["base_anchor_tools"] and _config_enables_tool(t, config))]
        active = [t for t in api.get_active_tools() if t != "edit"]
        base = [t for t in active if t != "grep"] if "grep" in enabled else active
        api.set_active_tools(list(dict.fromkeys(base + enabled)))

    def on_session_start(event, ctx):
        cwd = _ctx_get(ctx, "cwd")
        active = api.get_active_tools()
        gate["base_anchor_tools"] = {t for t in ANCHOR_TOOL_NAMES if t in active}
        api.set_active_tools([name for name in active if name != "edit"])
        # Prune the hash store: drop anchors for missing files + expired undo records.
        try:
            store = hash_store.load_hash_store()
            missing = hash_store.prune_missing(store)
            if missing:
                anchor_registry.free_anchors_for_paths(missing)
            hash_store.prune_expired_undo(store, get_undo_retention_days())
        except Exception:
            pass
        status = read_config_with_status()
        config = status["config"]
        if status.get("corrupted") and getattr(ctx, "has_ui", False):
            ctx.ui.notify("Hashline config was corrupt and was reset to defaults", "warning")
        gate["disable_on_models"] = config.get("disableOnModels") or []
        gate["read_on_disabled_models"] = config.get("readOnDisabledModels") or "vanilla"
        gate["grep_enabled"] = config.get("anchorGrepEnabled") is True
        gate["grep_flavor"] = "anchored" if gate["grep_enabled"] else "vanilla"
        gate["grep_flavor_cwd"] = None if gate["grep_enabled"] else cwd
        _refresh_edit_tools()
        # Drop config-disabled edit tools (node keeps grep + configEnablesTool tools).
        api.set_active_tools([t for t in api.get_active_tools() if t == "grep" or _config_enables_tool(t, config)])
        sync_model_gate(_ctx_get(ctx, "model"), cwd)

    def on_tool_result(event, ctx):
        if event.get("isError") or event.get("toolName") != "write":
            return
        cwd = _ctx_get(ctx, "cwd")
        gated = model_disabled(_ctx_get(ctx, "model"), gate["disable_on_models"])
        data = event.get("input") or {}
        path = data.get("path")
        # After any successful write, the file's anchors + undo record are stale.
        if isinstance(path, str):
            try:
                resolved = resolve_in_cwd(to_cwd(path, cwd), cwd)["resolved"]
                anchor_registry.free_anchors(resolved)
                clear_undo(resolved)
            except Exception:
                pass
        config = read_config()
        mode = config.get("autoReadWrite") or "full"
        if mode == "off" or gated:
            return
        if not isinstance(path, str):
            return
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
        if model_disabled(_ctx_get(ctx, "model"), gate["disable_on_models"]):
            return
        data = event.get("input") or {}
        path = data.get("path")
        content = data.get("content")
        if not isinstance(path, str) or not isinstance(content, str):
            return
        cwd = _ctx_get(ctx, "cwd")
        try:
            reason = served_hash_echo_denial(path, content, cwd)
        except Exception:
            return
        if reason:
            return {"block": True, "reason": reason}

    api.on("tool_call", on_tool_call)

    def on_before_agent_start(event, ctx):
        cwd = _ctx_get(ctx, "cwd")
        model = _ctx_get(ctx, "model")
        sync_model_gate(model, cwd)
        if model_disabled(model, gate["disable_on_models"]):
            return
        config = read_config()
        mode = config.get("autoReadAll") or "off"
        if mode == "off":
            return
        # Inject at most once per session.
        try:
            session_manager = _ctx_get(ctx, "sessionManager")
            if session_manager is not None:
                for entry in session_manager.get_entries():
                    if entry.get("type") == "custom_message" and entry.get("customType") == AUTO_READ_ALL_CUSTOM_TYPE:
                        return
        except Exception:
            pass
        ignore = config.get("autoReadAllIgnore") or []
        require_git = config.get("autoReadAllRequireGit", True)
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

    def on_model_select(event, ctx):
        sync_model_gate(event.get("model"), _ctx_get(ctx, "cwd"))

    api.on("model_select", on_model_select)

    def on_message_end(event, ctx):
        # Group multiple same-file edits in this assistant message into one batch commit.
        message = event.get("message")
        cwd = _ctx_get(ctx, "cwd")
        try:
            plan_assistant_message(message, cwd)
        except Exception:
            pass

    api.on("message_end", on_message_end)

    def on_turn_end(event, ctx):
        ids = []
        for result in (event.get("toolResults") or []):
            if isinstance(result, dict):
                tid = result.get("toolCallId")
            else:
                tid = getattr(result, "tool_call_id", None)
            if isinstance(tid, str):
                ids.append(tid)
        try:
            finalize_turn(ids)
        except Exception:
            pass

    api.on("turn_end", on_turn_end)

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
