# Writing tau extensions (Python)

This document describes the extension API of the Python tau build. It is the source of
truth for extension authorship. A superseded Node-based build of tau may exist elsewhere
on this machine (for example under `~/.tau/agent/install/`); its docs, TypeScript
examples, and source describe a different API and must not be used as a spec.

An extension is a Python module that defines an `activate(api)` function. tau imports it
at startup and calls `activate(api)` with an `ExtensionAPI` handle (see
`src/tau/extensions/api.py`). Extensions can register tools, slash commands, and event
handlers, and they can inspect or modify agent state through the context object.

Runtime source, in load order of importance:

- `src/tau/extensions/loader.py` — discovery and import
- `src/tau/extensions/api.py` — the `ExtensionAPI` handle
- `src/tau/extensions/host.py` — how registrations and events reach the session and TUI
- `src/tau/extensions/context.py` — the context object handlers receive
- `extensions/hashline-edit-pro/` — a complete, working example

## Discovery and loading

tau collects extension entry points from three places, in this order:

1. Project-local: `<cwd>/.tau/extensions/`
2. Global: `<agentDir>/extensions/` (normally `~/.tau/agent/extensions/`)
3. Configured packages: entries in the `packages` list of `settings.json`

A `packages` entry is a path string (or `{"source": "<path>"}`). Relative paths resolve
against the agent directory. An entry starting with `#` is skipped (JSON has no
comments, so this is how you disable an extension without deleting it).

A directory entry resolves to one of:

- `index.py` if present (the directory is imported as a proper Python package, so
  submodules and intra-package imports work),
- otherwise the `extensions` list in a `tau-extension.json` manifest inside it,
- otherwise every top-level `*.py` file in it.

A bare `.py` file entry is imported as a standalone module. Entries that do not exist or
are not Python (for example TypeScript files) are skipped silently. A broken extension —
one that fails to import or whose `activate()` raises — prints a line to stderr and does
not stop tau.

The entry module is activated via `activate(api)`; `setup(api)` is accepted as an alias.

## The ExtensionAPI handle

`activate(api)` receives an object with:

- `name` — the module name tau assigned to the extension.
- `on(event, handler)` — subscribe to an event; returns an unsubscribe function. The
  handler is called as `handler(event_dict, ctx)`. See Events below.
- `register_tool(definition)` — register a tool. See Tools below.
- `register_command(name, options)` — register a slash command. `options` has
  `description` and `handler(args, ctx)`.
- `get_active_tools()` / `set_active_tools(names)` — read or replace the list of tool
  names currently offered to the model.
- `notify(message, level="info")` — show a status message in the TUI. `level` of
  `"warning"` or `"error"` also reaches stderr in non-interactive mode.
- `get_flag(name)` — value of a flag registered by an extension.

## Tools

`register_tool` accepts a dict or an object with these fields (camelCase and snake_case
both work):

| Field | Meaning |
| --- | --- |
| `name` | tool name (required) |
| `description` | description shown to the model |
| `parameters` | JSON Schema dict for the tool's arguments |
| `label` | short display label (defaults to `name`) |
| `promptSnippet` | tool-specific system prompt text; extensions contribute snippets, not guideline bullets |
| `promptGuidelines` | guideline bullets (usually omitted; see the comment in `host.py` about prompt shape) |
| `prepareArguments` | optional argument-preparation hook |
| `outputSchema` | optional output schema |
| `executionMode` | execution mode string |
| `defaultActive` | whether the tool is offered immediately (default `true`) |
| `execute` | the implementation (required) |
| `renderCall`, `renderResult`, `renderShell` | optional TUI renderers for the call line, result, and shell form |
| `preview` | optional `(args, ctx, signal) -> {"diff"|"path"|"error"}` function the TUI runs while arguments stream in |

`execute` is called as:

```python
def execute(tool_call_id, params, signal, on_update, ctx):
    ...
```

It must return an `AgentToolResult` (raising an exception turns into an error result):

```python
from tau.agent_core.agent_loop import AgentToolResult
from tau.ai.types import TextContent

return AgentToolResult(content=[TextContent(text="...")], details=None)
```

Extension tools always receive the rich `ExtensionContext` (below) as `ctx`, regardless
of what built-in tools get. Working examples: `extensions/hashline-edit-pro/tools/`.

## Events

Subscribe with `api.on(event, handler)`. Events fall into three groups:

Lifecycle, fired by the host:

- `session_start` (`{"reason": ...}`)
- `before_agent_start` — a handler may return `{"message": {...}}` to prepend a custom
  message to the run, and/or `{"systemPrompt": "..."}` to override the system prompt
- `model_select` (`{"model": ...}`)
- `session_shutdown` (`{"reason": ...}`)

Agent loop events, forwarded from the session: `agent_start`, `turn_start`, `turn_end`,
`message_start`, `message_end`, `tool_execution_start`, `tool_execution_update`,
`tool_execution_end`, `agent_end`.

Tool interception:

- `tool_call` — fired before a tool runs with `{"type", "toolName", "input"}`. A handler
  returning `{"block": true, "reason": "..."}` stops the call.
- `tool_result` — fired after a tool runs with `{"type", "toolName", "toolCallId",
  "input", "content", "details", "isError", "structuredContent"}`. A handler may return
  a dict with any of `content`, `details`, `structuredContent`, `isError` to replace
  parts of the result before the model sees it.

## The context object

Event handlers and tool executions receive an `ExtensionContext`. It is dict-like
(`ctx.get("cwd")`) and attribute-accessible (`ctx.cwd`) at the same time. Dict keys:
`cwd`, `model`, `sessionManager`, `thinkingLevel`. Everything else is a plain attribute:

- `ctx.ui.notify(message, level)` — status message
- `ctx.ui.custom(factory, options)` — open a custom TUI overlay built by
  `factory(app, theme, done)`; `done` closes it
- `ctx.is_idle()` — whether the agent is not streaming
- `ctx.abort()` — interrupt the current run
- `ctx.has_pending_messages()` — whether follow-up messages are queued
- `ctx.get_system_prompt()` — the current system prompt string
- `ctx.shutdown()` — request tau to exit
- `ctx.signal` — the agent loop's cancellation signal
- `ctx.hasUI` / `ctx.has_ui` — whether the TUI is attached
- `ctx.mode` — `"interactive"` or `"print"`

A fresh context is built for every dispatch, so values such as `model` never go stale.

## Minimal example

```python
# my-ext/index.py
from tau.agent_core.agent_loop import AgentToolResult
from tau.ai.types import TextContent


def activate(api):
    def execute(tool_call_id, params, signal, on_update, ctx):
        return AgentToolResult(content=[TextContent(text=f"cwd is {ctx['cwd']}")])

    api.register_tool({
        "name": "where_am_i",
        "description": "Print the current working directory.",
        "parameters": {"type": "object", "properties": {}},
        "promptSnippet": "Use where_am_i to learn the working directory.",
        "execute": execute,
    })
```

Enable it by adding `"/absolute/path/to/my-ext"` (or a path relative to the agent
directory) to `packages` in `settings.json`, or by dropping the directory into
`~/.tau/agent/extensions/`.

## Notes and limits

- TypeScript extensions listed in `settings.json` are not executed. They appear in
  startup output for display only. Only Python extensions run.
- Extensions cannot register MCP servers (not implemented).
- Tests for the runtime live in `tests/test_extensions.py` and
  `tests/test_extension_behavior.py`; the hashline suite in `tests/` exercises a large
  extension end to end.