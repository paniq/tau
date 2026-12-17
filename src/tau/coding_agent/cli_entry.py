"""Port of cli/args.ts + main.ts + modes/print-mode.ts (CLI entry, print/JSON modes).

Interactive TUI mode is wired but uses a minimal line-based loop until the
fullscreen TUI port lands; non-TTY always selects print mode, matching
resolveAppMode().
"""

from __future__ import annotations

import json
import os
import sys
from typing import Optional

from ..ai.types import Model, now_ms
from .args import parse_args, print_help, is_valid_thinking_level
from .config import ENV_SESSION_DIR, VERSION, get_agent_dir, expand_tilde_path
from .paths import normalize_path, resolve_path
from .session_manager import SessionManager, find_most_recent_session
from .settings import SettingsManager
from .model_runtime import ModelRuntime

VALID_THINKING_LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
DEFAULT_THINKING_LEVEL = "medium"


def _resolve_cli_model(parsed, model_runtime: ModelRuntime):
    """Port of resolveCliModel: provider + model pattern with optional :thinking suffix."""
    warning = None
    error = None
    model = None
    thinking_level = None

    if parsed.provider and not parsed.model:
        error = f"--provider requires --model (for example: --provider {parsed.provider} --model <pattern>)"
        return {"model": None, "thinkingLevel": None, "warning": warning, "error": error}

    if parsed.model:
        text = parsed.model
        # Thinking suffix
        colon_index = text.rfind(":")
        if colon_index != -1:
            suffix = text[colon_index + 1:]
            if is_valid_thinking_level(suffix):
                text = text[:colon_index]
                thinking_level = suffix
        provider = parsed.provider
        if "/" in text and provider is None:
            provider, _, model_id = text.partition("/")
        else:
            model_id = text
        if provider:
            model = model_runtime.get_model(provider, model_id)
            if model is None:
                error = f'Model not found: {provider}/{model_id}'
        else:
            candidates = [m for m in model_runtime.get_models() if m.id == model_id]
            if len(candidates) == 1:
                model = candidates[0]
            elif len(candidates) > 1:
                providers = ", ".join(sorted({m.provider for m in candidates}))
                error = f'Ambiguous model "{model_id}": matches providers {providers}. Use provider/model.'
            else:
                error = f"Model not found: {model_id}"

    if parsed.thinking:
        thinking_level = parsed.thinking
    return {"model": model, "thinkingLevel": thinking_level, "warning": warning, "error": error}


def _create_session_manager(parsed, cwd: str, session_dir: Optional[str], settings_manager: SettingsManager):
    """Port of createSessionManager (non-interactive subset)."""
    if parsed.no_session or parsed.help or parsed.list_models is not None:
        return SessionManager.in_memory(cwd, {"id": parsed.session_id} if parsed.session_id else None)

    if parsed.fork:
        resolved = _resolve_session_path(parsed.fork, cwd, session_dir)
        if resolved is None:
            print(f"Error: No session found matching '{parsed.fork}'", file=sys.stderr)
            sys.exit(1)
        source = SessionManager.open(resolved)
        forked = source.create_branched_session(source.get_leaf_id())
        return SessionManager.open(forked or resolved, session_dir)

    if parsed.session:
        resolved = _resolve_session_path(parsed.session, cwd, session_dir)
        if resolved is None:
            print(f"Error: No session found matching '{parsed.session}'", file=sys.stderr)
            sys.exit(1)
        return SessionManager.open(resolved, session_dir)

    if parsed.resume:
        directory = session_dir
        from .session_manager import get_default_session_dir

        directory = directory or get_default_session_dir(cwd)
        most_recent = find_most_recent_session(directory, cwd)
        if not most_recent:
            print("No session selected", file=sys.stderr)
            sys.exit(0)
        return SessionManager.open(most_recent, session_dir)

    if parsed.continue_:
        from .session_manager import get_default_session_dir

        directory = session_dir or get_default_session_dir(cwd)
        most_recent = find_most_recent_session(directory, cwd)
        if most_recent:
            return SessionManager.open(most_recent, session_dir)
        return SessionManager.create(cwd, session_dir)

    if parsed.session_id:
        from .session_manager import get_default_session_dir

        directory = session_dir or get_default_session_dir(cwd)
        existing = SessionManager.find_by_id(cwd, parsed.session_id, session_dir)
        if existing:
            return SessionManager.open(existing, session_dir)
        return SessionManager.create(cwd, session_dir, {"id": parsed.session_id})

    from .session_manager import get_default_session_dir

    return SessionManager.create(cwd, session_dir)


def _resolve_session_path(arg: str, cwd: str, session_dir: Optional[str]):
    """Resolve a session path, exact id, or partial id."""
    from .session_manager import get_default_session_dir

    candidate = resolve_path(arg, cwd)
    if os.path.exists(candidate) and candidate.endswith(".jsonl"):
        return candidate
    directory = session_dir or get_default_session_dir(cwd)
    exact = SessionManager.find_by_id(cwd, arg, session_dir)
    if exact:
        return exact
    # Partial id match
    try:
        for name in os.listdir(directory):
            if name.endswith(".jsonl") and arg in name:
                return os.path.join(directory, name)
    except OSError:
        pass
    return None


def _build_initial_message(parsed, file_args):
    """Port of buildInitialMessage: stdin + @file text + first message."""
    parts = []
    if not sys.stdin.isatty():
        stdin_content = sys.stdin.read()
        if stdin_content:
            parts.append(stdin_content)
    for file_arg in file_args:
        try:
            with open(resolve_path(file_arg), "r", encoding="utf-8") as f:
                parts.append(f.read())
        except OSError as error:
            print(f"Warning: Could not read file {file_arg}: {error}", file=sys.stderr)
    if parsed.messages:
        parts.append(parsed.messages[0])
        parsed.messages.pop(0)
    return "".join(parts) if parts else None, parsed.messages


def run_print_mode(session, parsed, initial_message: Optional[str], messages: list) -> int:
    """Port of runPrintMode: text or json output."""
    mode = "json" if parsed.mode == "json" else "text"
    exit_code = 0

    if mode == "json":
        header = session.session_manager.get_header()
        if header:
            print(json.dumps(header), flush=True)
        session.subscribe(lambda event: print(json.dumps(_to_json_event(event)), flush=True))

    try:
        if initial_message:
            session.prompt(initial_message)
        for message in messages:
            session.prompt(message)
    except Exception as error:
        print(str(error), file=sys.stderr)
        return 1

    if mode == "text":
        last_message = session.messages[-1] if session.messages else None
        if last_message is not None and (last_message.role if not isinstance(last_message, dict) else last_message.get("role")) == "assistant":
            stop_reason = last_message.stop_reason if not isinstance(last_message, dict) else last_message.get("stopReason")
            error_message = last_message.error_message if not isinstance(last_message, dict) else last_message.get("errorMessage")
            if stop_reason in ("error", "aborted"):
                print(error_message or f"Request {stop_reason}", file=sys.stderr)
                exit_code = 1
            else:
                content = last_message.content if not isinstance(last_message, dict) else last_message.get("content", [])
                for block in content:
                    btype = block.type if not isinstance(block, dict) else block.get("type")
                    if btype == "text":
                        text = block.text if not isinstance(block, dict) else block.get("text", "")
                        print(text)
                if stop_reason == "length":
                    print("Response was truncated: the model reached its output token limit.", file=sys.stderr)
                    exit_code = 1
    return exit_code


def _to_json_event(event: dict) -> dict:
    """Port of modes/json-event.ts: agent events to JSONL-safe objects."""
    from ..ai.types import message_from_dict  # noqa: F401

    def _deep(value):
        if isinstance(value, dict):
            return {k: _deep(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_deep(v) for v in value]
        if hasattr(value, "to_dict"):
            return _deep(value.to_dict())
        return value

    def serialize(message):
        if message is None:
            return None
        return _deep(message)

    event_type = event.get("type")
    result = {"type": event_type}
    if "message" in event:
        result["message"] = serialize(event["message"])
    if "toolResults" in event:
        result["toolResults"] = [serialize(t) for t in event["toolResults"]]
    if "toolCallId" in event:
        result["toolCallId"] = event["toolCallId"]
    if "toolName" in event:
        result["toolName"] = event["toolName"]
    if "args" in event:
        result["args"] = event["args"]
    if "result" in event:
        result["result"] = _deep(event["result"])
    if "isError" in event:
        result["isError"] = event["isError"]
    if "durationMs" in event:
        result["durationMs"] = event["durationMs"]
    if "messages" in event:
        result["messages"] = [serialize(m) for m in event["messages"]]
        if "assistantMessageEvent" in event:
            result["assistantMessageEvent"] = _deep(event["assistantMessageEvent"])
    return result




def _run_interactive(session, settings_manager, initial_message, remaining_messages) -> int:
    from ..tui.app import InteractiveApp

    theme_name = settings_manager.get_theme() or "dark"
    show_thinking = settings_manager.show_thinking_block()
    app = InteractiveApp(session, theme_name=theme_name, show_thinking=show_thinking)

    if getattr(session, "extension_host", None) is not None:
        session.extension_host.attach_app(app)
    if getattr(session, "mcp", None) is not None:
        def _mcp_notify(message, level="info"):
            app.status_text = message
            app._mark_dirty()

        session.mcp._notify = _mcp_notify
    first = initial_message
    app.run(initial_message=first)
    # Queue any extra messages given on the command line after the first prompt.
    for message in remaining_messages:
        try:
            session.prompt(message)
        except Exception:
            pass
    if getattr(session, "extension_host", None) is not None:
        session.extension_host.fire_session_shutdown(reason="quit")
    return 0

def main(cli_args: Optional[list] = None) -> int:
    args = cli_args if cli_args is not None else sys.argv[1:]

    # --agent-dir applies before anything reads the agent dir.
    agent_dir_override = None
    filtered = []
    i = 0
    while i < len(args):
        if args[i] == "--agent-dir" and i + 1 < len(args):
            agent_dir_override = args[i + 1]
            i += 2
            continue
        filtered.append(args[i])
        i += 1
    if agent_dir_override:
        os.environ["TAU_CODING_AGENT_DIR"] = expand_tilde_path(agent_dir_override)

    if "--offline" in filtered or os.environ.get("TAU_OFFLINE", "").lower() in ("1", "true", "yes"):
        os.environ["TAU_OFFLINE"] = "1"

    parsed = parse_args(filtered)
    if parsed.diagnostics:
        for d in parsed.diagnostics:
            prefix = "Error" if d["type"] == "error" else "Warning"
            print(f"{prefix}: {d['message']}", file=sys.stderr)
        if any(d["type"] == "error" for d in parsed.diagnostics):
            return 1

    if parsed.version:
        print(VERSION)
        return 0

    if parsed.help:
        print_help()
        return 0

    if parsed.list_models is not None:
        return _list_models(parsed.list_models)

    cwd = os.getcwd()
    agent_dir = get_agent_dir()
    settings_manager = SettingsManager()
    model_runtime = ModelRuntime()
    if model_runtime.get_error():
        print(model_runtime.get_error(), file=sys.stderr)
        return 1

    session_dir = None
    if parsed.session_dir:
        session_dir = normalize_path(parsed.session_dir)
    elif os.environ.get(ENV_SESSION_DIR):
        session_dir = expand_tilde_path(os.environ[ENV_SESSION_DIR])
    elif settings_manager.get("sessionDir"):
        session_dir = normalize_path(settings_manager.get("sessionDir"))

    session_manager = _create_session_manager(parsed, cwd, session_dir, settings_manager)

    # Model resolution.
    resolved = _resolve_cli_model(parsed, model_runtime)
    if resolved["error"]:
        print(f"Error: {resolved['error']}", file=sys.stderr)
        return 1
    model = resolved["model"]
    thinking_level = resolved["thinkingLevel"]

    if model is None:
        # Restore from session, else settings default, else first available.
        context = session_manager.build_session_context()
        if context["model"]:
            model = model_runtime.get_model(context["model"]["provider"], context["model"]["modelId"])
        if model is None and settings_manager.get_default_provider() and settings_manager.get_default_model():
            model = model_runtime.get_model(settings_manager.get_default_provider(), settings_manager.get_default_model())
        if model is None:
            available = model_runtime.get_available_snapshot()
            if available:
                model = available[0]
        if model is None:
            print("Error: No model available. Configure providers in models.json or use --model.", file=sys.stderr)
            return 1
        if context["thinkingLevel"] != "off" and thinking_level is None:
            thinking_level = context["thinkingLevel"]

    from .agent_session import create_agent_session

    # Tool selection.
    tool_names = None
    if parsed.no_tools:
        tool_names = []
    elif parsed.tools:
        tool_names = parsed.tools
    elif parsed.exclude_tools:
        builtin_defaults = [] if parsed.no_builtin_tools else ["read", "bash", "edit", "write"]
        tool_names = [t for t in builtin_defaults if t not in parsed.exclude_tools]

    custom_system_prompt = parsed.system_prompt
    append_system_prompt_values = parsed.append_system_prompt


    # App mode: rpc not ported; json/print/interactive. Computed before the session so
    # the extension host knows whether dialog-capable UI is available.
    stdin_is_tty = sys.stdin.isatty()
    stdout_is_tty = sys.stdout.isatty()
    if parsed.mode == "json":
        app_mode = "json"
    elif parsed.print or not stdin_is_tty or not stdout_is_tty:
        app_mode = "print"
    else:
        app_mode = "interactive"
    session = create_agent_session(
        cwd=cwd,
        session_manager=session_manager,
        settings_manager=settings_manager,
        model_runtime=model_runtime,
        model=model,
        thinking_level=thinking_level,
        tool_names=tool_names,
        agent_dir=agent_dir,
        custom_system_prompt=custom_system_prompt,
        append_system_prompt=append_system_prompt_values,
        no_context_files=parsed.no_context_files,
        no_skills=parsed.no_skills,
        load_extensions=not parsed.no_extensions,
        no_builtin_tools=parsed.no_builtin_tools,
        no_role_prompt=parsed.no_role_prompt,
        skill_paths=parsed.skills,
        no_mcp=parsed.no_mcp,

        mode="tui" if app_mode == "interactive" else "print",
        has_ui=app_mode == "interactive",
    )

    if parsed.name:
        session.session_manager.append_session_info(parsed.name)

    initial_message, remaining_messages = _build_initial_message(parsed, parsed.file_args)


    if app_mode == "interactive":
        return _run_interactive(session, settings_manager, initial_message, remaining_messages)
    if getattr(session, "mcp", None) is not None:
        import sys as _sys

        def _mcp_notify(message, level="info"):
            print(f"tau: {message}", file=_sys.stderr)

        session.mcp._notify = _mcp_notify
    try:
        return run_print_mode(session, parsed, initial_message, remaining_messages)
    finally:
        if getattr(session, "mcp", None) is not None:
            session.mcp.close()


def _list_models(search) -> int:
    model_runtime = ModelRuntime()
    models = model_runtime.get_available_snapshot()
    if search and search is not True:
        models = [m for m in models if search.lower() in m.id.lower() or search.lower() in m.name.lower()]
    for model in models:
        print(f"{model.provider}/{model.id} ({model.name})")
    return 0


def cli_entry() -> None:
    sys.exit(main())