"""webtau: run a tau session behind an HTTP server.

Everything that is not about the browser is delegated to the console entry point's
own machinery: argument parsing, model resolution, session creation, extensions,
MCP. Only the front end differs.
"""

from __future__ import annotations

import os
import sys
from typing import Optional

from ..coding_agent.args import parse_args, print_help
from ..coding_agent.cli_entry import _create_session_manager, _resolve_cli_model
from ..coding_agent.config import ENV_SESSION_DIR, VERSION, expand_tilde_path, get_agent_dir
from ..coding_agent.paths import normalize_path
from ..coding_agent.model_runtime import ModelRuntime
from ..coding_agent.settings import SettingsManager
from .server import WebApp, run_server

USAGE = """webtau - tau in the browser

Usage:
  webtau [options]

Options:
  --host <addr>                Bind address (default 127.0.0.1)
  --port <port>                Port (default: a free port, printed at startup)
  --no-browser                 Do not open the URL in a browser
  --help, -h                   Show tau's options plus these

Model, session, tool, extension, and MCP flags are tau's own: --model,
--thinking, --continue, --session, --tools, --no-mcp, --no-extensions, ...

With no session flag, the most recent session for this directory resumes
automatically; --no-session stays ephemeral, --session-id pins a known id.

The server has no authentication. Binding anything other than loopback exposes
an agent that can run commands in this directory to the network."""


def _web_option(parsed, name: str) -> Optional[str]:
    value = parsed.unknown_flags.get(name)
    if isinstance(value, bool):
        return None
    return value


def main(cli_args: Optional[list] = None) -> int:
    args = cli_args if cli_args is not None else sys.argv[1:]

    for index, arg in enumerate(args):
        if arg == "--agent-dir" and index + 1 < len(args):
            os.environ["TAU_CODING_AGENT_DIR"] = expand_tilde_path(args[index + 1])
            break
    parsed = parse_args(args)
    if parsed.help:
        print(USAGE)
        print()
        print_help()
        return 0
    if parsed.version:
        print(VERSION)
        return 0
    if parsed.diagnostics:
        for diagnostic in parsed.diagnostics:
            print(f"{diagnostic['type'].title()}: {diagnostic['message']}", file=sys.stderr)
        if any(d["type"] == "error" for d in parsed.diagnostics):
            return 1

    host = _web_option(parsed, "host") or os.environ.get("WEBTAU_HOST") or "127.0.0.1"
    port_text = _web_option(parsed, "port") or os.environ.get("WEBTAU_PORT")
    try:
        port = int(port_text) if port_text else 0
    except ValueError:
        print(f"Error: invalid --port {port_text!r}", file=sys.stderr)
        return 1

    settings_manager = SettingsManager()
    model_runtime = ModelRuntime()
    if model_runtime.get_error():
        print(model_runtime.get_error(), file=sys.stderr)
        return 1

    cwd = os.getcwd()
    if parsed.session_dir:
        session_dir = normalize_path(parsed.session_dir)
    elif os.environ.get(ENV_SESSION_DIR):
        session_dir = expand_tilde_path(os.environ[ENV_SESSION_DIR])
    elif settings_manager.get("sessionDir"):
        session_dir = normalize_path(settings_manager.get("sessionDir"))
    else:
        session_dir = None

    session_flags = (parsed.session, parsed.resume, parsed.continue_, parsed.fork, parsed.session_id, parsed.no_session)
    if not any(session_flags) and not parsed.help and parsed.list_models is None:
        # No session flags: pick up where the last webtau session in this directory left off.
        from ..coding_agent.session_manager import SessionManager, find_most_recent_session, get_default_session_dir

        directory = session_dir or get_default_session_dir(cwd)
        most_recent = find_most_recent_session(directory, cwd)
        if most_recent:
            session_manager = SessionManager.open(most_recent, session_dir)
        else:
            session_manager = SessionManager.create(cwd, session_dir)
    else:
        session_manager = _create_session_manager(parsed, cwd, session_dir, settings_manager)
    resolved = _resolve_cli_model(parsed, model_runtime)
    if resolved["error"]:
        print(f"Error: {resolved['error']}", file=sys.stderr)
        return 1
    model = resolved["model"]
    thinking_level = resolved["thinkingLevel"]

    if model is None:
        context = session_manager.build_session_context()
        if context["model"]:
            model = model_runtime.get_model(context["model"]["provider"], context["model"]["modelId"])
        if model is None and settings_manager.get_default_provider() and settings_manager.get_default_model():
            model = model_runtime.get_model(settings_manager.get_default_provider(), settings_manager.get_default_model())
        if model is None:
            available = model_runtime.get_available_snapshot()
            model = available[0] if available else None
        if model is None:
            print("Error: No model available. Configure providers in models.json or use --model.", file=sys.stderr)
            return 1
        # An empty session reports "off"; only a recorded level beats the settings default.
        if thinking_level is None and context["thinkingLevel"] != "off":
            thinking_level = context["thinkingLevel"]

    if parsed.no_tools:
        tool_names: Optional[list] = []
    elif parsed.tools:
        tool_names = parsed.tools
    elif parsed.exclude_tools:
        defaults = [] if parsed.no_builtin_tools else ["read", "bash", "edit", "write"]
        tool_names = [t for t in defaults if t not in parsed.exclude_tools]
    else:
        tool_names = None

    from ..coding_agent.agent_session import create_agent_session
    from ..coding_agent.session_manager import get_default_session_dir

    def _mcp_notify(message, level="info"):
        print(f"tau: {message}", file=sys.stderr)

    def _make_session(session_manager):
        created = create_agent_session(
            cwd=cwd,
            session_manager=session_manager,
            settings_manager=settings_manager,
            model_runtime=model_runtime,
            model=model,
            thinking_level=thinking_level,
            tool_names=tool_names,
            agent_dir=get_agent_dir(),
            custom_system_prompt=parsed.system_prompt,
            append_system_prompt=parsed.append_system_prompt,
            no_context_files=parsed.no_context_files,
            no_skills=parsed.no_skills,
            load_extensions=not parsed.no_extensions,
            no_builtin_tools=parsed.no_builtin_tools,
            no_role_prompt=parsed.no_role_prompt,
            skill_paths=parsed.skills,
            no_mcp=parsed.no_mcp,
            mode="web",
            has_ui=True,
        )
        if getattr(created, "mcp", None) is not None:
            created.mcp._notify = _mcp_notify
        return created

    session = _make_session(session_manager)
    if parsed.name:
        session.session_manager.append_session_info(parsed.name)

    effective_session_dir = session_dir or get_default_session_dir(cwd)
    app = WebApp(session, model_runtime=model_runtime, host=host, port=port,
                 session_factory=_make_session, session_dir=effective_session_dir)
    try:
        run_server(app, open_in_browser=not parsed.unknown_flags.get("no-browser", False))
    finally:
        current = getattr(app, "session", session)
        if getattr(current, "mcp", None) is not None:
            current.mcp.close()
        if getattr(current, "extension_host", None) is not None:
            current.extension_host.fire_session_shutdown(reason="quit")
        current.dispose()
    return 0


