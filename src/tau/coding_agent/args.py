"""Port of cli/args.ts: CLI argument parsing and help display."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Optional

VALID_THINKING_LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]

RESUME_FLAGS = {
    "--tools", "-t", "--exclude-tools", "-xt", "--no-tools", "-nt", "--no-builtin-tools", "-nbt",
    "--extension", "-e", "--no-extensions", "-ne", "--no-mcp", "--skill", "--no-skills", "-ns",
    "--prompt-template", "--no-prompt-templates", "-np", "--theme", "--no-themes", "--no-context-files",
    "-nc", "--system-prompt", "--append-system-prompt", "--approve", "-a", "--no-approve", "-na", "--models",
}


def is_valid_thinking_level(level: str) -> bool:
    return level in VALID_THINKING_LEVELS


@dataclass
class Args:
    provider: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    system_prompt: Optional[str] = None
    append_system_prompt: Optional[list] = None
    thinking: Optional[str] = None
    continue_: bool = False
    resume: bool = False
    help: bool = False
    version: bool = False
    mode: Optional[str] = None
    name: Optional[str] = None
    no_session: bool = False
    session: Optional[str] = None
    session_id: Optional[str] = None
    fork: Optional[str] = None
    session_dir: Optional[str] = None
    models: Optional[list] = None
    tools: Optional[list] = None
    exclude_tools: Optional[list] = None
    no_tools: bool = False
    no_builtin_tools: bool = False
    extensions: Optional[list] = None
    no_extensions: bool = False
    no_mcp: bool = False
    print: bool = False
    export: Optional[str] = None
    no_skills: bool = False
    skills: Optional[list] = None
    prompt_templates: Optional[list] = None
    no_prompt_templates: bool = False
    themes: Optional[list] = None
    use_theme: Optional[str] = None
    no_themes: bool = False
    no_context_files: bool = False
    no_role_prompt: bool = False
    list_models: Optional[object] = None
    offline: bool = False
    tui_mode: Optional[str] = None
    verbose: bool = False
    project_trust_override: Optional[bool] = None
    messages: list = field(default_factory=list)
    file_args: list = field(default_factory=list)
    unknown_flags: dict = field(default_factory=dict)
    resume_flags: list = field(default_factory=list)
    diagnostics: list = field(default_factory=list)


def parse_args(args: list) -> Args:
    result = Args()
    i = 0
    while i < len(args):
        arg = args[i]
        flag_start = i

        if arg == "--":
            for positional in args[i + 1:]:
                if positional.startswith("@"):
                    result.file_args.append(positional[1:])
                else:
                    result.messages.append(positional)
            break
        elif arg in ("--help", "-h"):
            result.help = True
        elif arg in ("--version", "-v"):
            result.version = True
        elif arg == "--mode":
            mode = args[i + 1] if i + 1 < len(args) else None
            if mode is None or mode.startswith("-"):
                result.diagnostics.append({"type": "error", "message": "--mode requires text, json, or rpc"})
                i += 1
                continue
            i += 1
            if mode not in ("text", "json", "rpc"):
                result.diagnostics.append(
                    {"type": "error", "message": f'Invalid mode "{mode}". Valid values: text, json, rpc'}
                )
                continue
            result.mode = mode
        elif arg in ("--continue", "-c"):
            result.continue_ = True
        elif arg in ("--resume", "-r"):
            result.resume = True
        elif arg == "--provider" and i + 1 < len(args):
            i += 1
            result.provider = args[i]
        elif arg == "--model" and i + 1 < len(args):
            i += 1
            result.model = args[i]
        elif arg == "--api-key" and i + 1 < len(args):
            i += 1
            result.api_key = args[i]
        elif arg == "--system-prompt" and i + 1 < len(args):
            i += 1
            result.system_prompt = args[i]
        elif arg == "--append-system-prompt" and i + 1 < len(args):
            i += 1
            result.append_system_prompt = result.append_system_prompt or []
            result.append_system_prompt.append(args[i])
        elif arg in ("--name", "-n"):
            if i + 1 < len(args):
                i += 1
                result.name = args[i]
            else:
                result.diagnostics.append({"type": "error", "message": "--name requires a value"})
        elif arg == "--no-session":
            result.no_session = True
        elif arg == "--session" and i + 1 < len(args):
            i += 1
            result.session = args[i]
        elif arg == "--session-id" and i + 1 < len(args):
            i += 1
            result.session_id = args[i]
        elif arg == "--fork" and i + 1 < len(args):
            i += 1
            result.fork = args[i]
        elif arg == "--session-dir" and i + 1 < len(args):
            i += 1
            result.session_dir = args[i]
        elif arg == "--models" and i + 1 < len(args):
            i += 1
            result.models = [s.strip() for s in args[i].split(",") if s.strip()]
        elif arg in ("--no-tools", "-nt"):
            result.no_tools = True
        elif arg in ("--no-builtin-tools", "-nbt"):
            result.no_builtin_tools = True
        elif arg in ("--tools", "-t") and i + 1 < len(args):
            i += 1
            result.tools = [s.strip() for s in args[i].split(",") if s.strip()]
        elif arg in ("--exclude-tools", "-xt") and i + 1 < len(args):
            i += 1
            result.exclude_tools = [s.strip() for s in args[i].split(",") if s.strip()]
        elif arg == "--thinking" and i + 1 < len(args):
            i += 1
            level = args[i]
            if is_valid_thinking_level(level):
                result.thinking = level
            else:
                result.diagnostics.append(
                    {
                        "type": "warning",
                        "message": f'Invalid thinking level "{level}". Valid values: {", ".join(VALID_THINKING_LEVELS)}',
                    }
                )
        elif arg in ("--print", "-p"):
            result.print = True
            nxt = args[i + 1] if i + 1 < len(args) else None
            if nxt is not None and not nxt.startswith("@") and (not nxt.startswith("-") or nxt.startswith("---")):
                result.messages.append(nxt)
                i += 1
        elif arg == "--export" and i + 1 < len(args):
            i += 1
            result.export = args[i]
        elif arg in ("--extension", "-e") and i + 1 < len(args):
            i += 1
            result.extensions = result.extensions or []
            result.extensions.append(args[i])
        elif arg in ("--no-extensions", "-ne"):
            result.no_extensions = True
        elif arg == "--no-mcp":
            result.no_mcp = True
        elif arg == "--skill" and i + 1 < len(args):
            i += 1
            result.skills = result.skills or []
            result.skills.append(args[i])
        elif arg == "--prompt-template" and i + 1 < len(args):
            i += 1
            result.prompt_templates = result.prompt_templates or []
            result.prompt_templates.append(args[i])
        elif arg == "--theme" and i + 1 < len(args):
            i += 1
            result.themes = result.themes or []
            result.themes.append(args[i])
        elif arg == "--use-theme":
            theme_name = args[i + 1] if i + 1 < len(args) else None
            if theme_name is None or theme_name.startswith("-"):
                result.diagnostics.append({"type": "error", "message": "--use-theme requires a theme name"})
            else:
                result.use_theme = theme_name
                i += 1
        elif arg in ("--no-skills", "-ns"):
            result.no_skills = True
        elif arg in ("--no-prompt-templates", "-np"):
            result.no_prompt_templates = True
        elif arg == "--no-themes":
            result.no_themes = True
        elif arg in ("--no-context-files", "-nc"):
            result.no_context_files = True
        elif arg in ("--no-role-prompt", "-nrp"):
            result.no_role_prompt = True
        elif arg == "--list-models":
            if i + 1 < len(args) and not args[i + 1].startswith("-") and not args[i + 1].startswith("@"):
                i += 1
                result.list_models = args[i]
            else:
                result.list_models = True
        elif arg == "--tui-mode":
            mode = args[i + 1] if i + 1 < len(args) else None
            if mode in ("regular", "fullscreen"):
                result.tui_mode = mode
                i += 1
            elif mode is None or mode.startswith("-"):
                result.diagnostics.append({"type": "error", "message": "--tui-mode requires regular or fullscreen"})
            else:
                i += 1
                result.diagnostics.append(
                    {"type": "error", "message": f'Invalid TUI mode "{mode}". Valid values: regular, fullscreen'}
                )
        elif arg == "--verbose":
            result.verbose = True
        elif arg in ("--approve", "-a"):
            result.project_trust_override = True
        elif arg in ("--no-approve", "-na"):
            result.project_trust_override = False
        elif arg == "--offline":
            result.offline = True
        elif arg.startswith("@"):
            result.file_args.append(arg[1:])
        elif arg.startswith("--"):
            eq_index = arg.find("=")
            if eq_index != -1:
                result.unknown_flags[arg[2:eq_index]] = arg[eq_index + 1:]
            else:
                flag_name = arg[2:]
                nxt = args[i + 1] if i + 1 < len(args) else None
                if nxt is not None and not nxt.startswith("-") and not nxt.startswith("@"):
                    result.unknown_flags[flag_name] = nxt
                    i += 1
                else:
                    result.unknown_flags[flag_name] = True
        elif arg.startswith("-") and not arg.startswith("--"):
            result.diagnostics.append({"type": "error", "message": f"Unknown option: {arg}"})
        elif not arg.startswith("-"):
            result.messages.append(arg)

        if arg in RESUME_FLAGS:
            result.resume_flags.extend(args[flag_start:i + 1])
        i += 1

    return result


def _bold(text: str) -> str:
    if sys.stdout.isatty():
        return f"\x1b[1m{text}\x1b[22m"
    return text


def print_help() -> None:
    app_name = "tau"
    print(
        f"""{_bold(app_name)} - AI coding assistant with read, bash, edit, write tools

{_bold("Usage:")}
  {app_name} [options] [--] [@files...] [messages...]

{_bold("Options:")}
  --provider <name>              Provider to search for --model (requires --model)
  --model <pattern>              Model pattern or ID (supports "provider/id" and optional ":<thinking>")
  --api-key <key>                API key (defaults to env vars)
  --system-prompt <text>         System prompt (default: coding assistant prompt)
  --append-system-prompt <text>  Append text or file contents to the system prompt (can be used multiple times)
  --mode <mode>                  Output mode: text (default), json, or rpc
  --print, -p                    Non-interactive mode: process prompt and exit
  --continue, -c                 Continue the most recent session for the current directory
  --resume, -r                   Pick a session to resume
  --session <path|id>            Open a session by file path or full/partial ID
  --session-id <id>              Use the current directory's existing session with the ID, creating it otherwise
  --fork <path|id>               Fork a session by file path or full/partial ID into the current directory
  --session-dir <dir>            Directory for session storage and lookup
  --no-session                   Don't save session (ephemeral)
  --name, -n <name>              Set session display name
  --models <patterns>            Comma-separated model patterns for Ctrl+P cycling
  --no-tools, -nt                Disable all tools by default (built-in and extension)
  --no-builtin-tools, -nbt       Disable built-in tools by default but keep extension/custom tools enabled
  --tools, -t <tools>            Comma-separated allowlist of tool names or patterns (*) to enable
  --exclude-tools, -xt <tools>   Comma-separated denylist of tool names or patterns (*) to disable
  --thinking <level>             Set thinking level: off, minimal, low, medium, high, xhigh, max
  --extension, -e <path>         Load an extension file or builtin:<name> (can be used multiple times)
  --no-extensions, -ne           Disable extension discovery and built-in extensions
  --no-mcp                       Disable built-in MCP support: no servers connect and no MCP tools
  --skill <path>                 Load a skill file or directory (can be used multiple times)
  --no-skills, -ns               Disable skills discovery and loading
  --prompt-template <path>       Load a prompt template file or directory (can be used multiple times)
  --no-prompt-templates, -np     Disable prompt template discovery and loading
  --theme <path>                 Load a theme file or directory (can be used multiple times)
  --use-theme <name[/name]>      Set the initial interactive theme for this run
  --no-themes                    Disable theme discovery and loading
  --no-context-files, -nc        Disable AGENTS.md, CLAUDE.md, and APPEND_SYSTEM.md loading
  --no-role-prompt, -nrp         Omit the default preamble, generic rules, and docs sections
  --export <file> [output]       Export session file to HTML and exit
  --list-models [search]         List available models (with optional fuzzy search)
  --verbose                      Force verbose startup (overrides quietStartup setting)
  --tui-mode <mode>              TUI mode: fullscreen (default) or regular
  --approve, -a                  Trust project-local files for this run
  --no-approve, -na              Ignore project-local files for this run
  --offline                      Disable startup network operations (same as TAU_OFFLINE=1)
  --                             End option parsing; treat remaining arguments as messages/files
  --help, -h                     Show this help
  --version, -v                  Show version number

{_bold("Examples:")}
  # Interactive mode
  {app_name}

  # Non-interactive mode (process and exit)
  {app_name} -p "List all .ts files in src/"

  # Continue previous session
  {app_name} --continue "What did we discuss?"

  # Use different model
  {app_name} --provider openai --model gpt-4o-mini "Help me refactor this code"

{_bold("Built-in Tool Names:")}
  read       - Read file contents
  bash       - Execute bash commands
  edit       - Edit files with find/replace
  write      - Write files (creates/overwrites)
  grep       - Search file contents (read-only, off by default)
  find       - Find files by glob pattern (read-only, off by default)
  ls         - List directory contents (read-only, off by default)"""
    )