# tau

A coding agent that lives in your terminal. It reads and edits code, runs commands, and
keeps session history, with a fullscreen interactive UI plus one-shot print and JSON modes.
Written in Python with **no runtime dependencies** — standard library only.

## Install

```bash
git clone git@github.com:paniq/tau.git
cd tau
python3 -m venv .venv
.venv/bin/pip install -e .        # installs the `tau` console script
.venv/bin/tau --help
```
Optionally make it the system `tau`: run `tools/launcher/install.sh`, which installs
the launcher to `~/.tau/agent/bin/tau` and writes a `~/.tau/agent/port-tau` pointer file
with this checkout's venv path. The launcher also honors `$TAU_PORT_TAU` and falls back
to the preserved Node build.

## Running

Interactive, from any project directory:

```bash
.venv/bin/tau --model local-llama-cpp/llama-cpp-ti
```

One-shot, or as a stream of JSONL events for scripting:

```bash
.venv/bin/tau -p "Summarize this repository"
.venv/bin/tau --mode json -p "List the files in src/"
```

## Configuration

State lives in `~/.tau/agent/`: `models.json` (provider registry), `settings.json`
(themes, editor behavior, compaction, extension `packages`), `mcp.json` (MCP servers), and
`auth.json` (credentials). Point elsewhere with `--agent-dir <dir>`. Useful flags:
`--model provider/id[:thinking]`, `--provider`, `--thinking <level>`, `--tools` /
`--exclude-tools`, `--append-system-prompt <file>`, `--name`, `--list-models`,
`--session-dir`, `--no-session`, `--continue`, `--session <id>`, `--fork <path|id>`.

## What it does

- **Agent loop** — streaming responses with reasoning blocks, parallel tool execution,
  steering and follow-up queues, interrupt.
- **Tools** — `read`, `write`, `edit`, `bash`, `grep`, `find`, `ls`, with output
  truncation, accumulation, and a per-file mutation queue. `edit` shows a unified diff;
  `read` renders images in terminals with kitty graphics.
- **Extensions** — Python extensions load from `settings.json` `packages` (a line prefixed
  with `#` is commented out). `extensions/hashline-edit-pro` ships with the repo: anchored
  `read`/`replace`/`replace_match`/`insert`/`copy`/`move`/`grep`/`undo_last_change`, where
  every line carries a stable 5-character anchor, edits are rejected on a stale or ambiguous
  anchor rather than fuzzy-matched, and the TUI shows a live diff preview plus the anchored
  result.
- **Sessions** — JSONL session files in a tree format (`id`/`parentId`), resume
  (`--continue`, `--session`), forking, branch navigation (`/tree`: branch connectors,
  folding, filters, in-tree search, labels), and compaction (`/compact`, plus automatic
  compaction near the context window limit).
- **Skills** — discovered from `~/.tau/agent/skills`, `<cwd>/.tau/skills`,
  `<cwd>/.agents/skills`, and `~/.agents/skills`, and injected into the system prompt.
  Project-local skill directories are gated on a per-project trust decision (`/trust`).
- **TUI** — slash-command completion with fuzzy and filesystem-path matching, in-app
  search, mouse text selection with copy-on-select, LaTeX math, mermaid diagrams (rendered
  through node when available), model/thinking/settings overlays, queued follow-up
  messages (`alt+enter`), bash mode (`!cmd`), clipboard copy/paste (pasted images land as
  temp-file paths), `/attach` for queueing files with the next prompt, and
  dark/light themes. The kitty keyboard protocol is requested on startup, so modified keys
  such as shift+return arrive distinctly where the terminal supports it.
- **Markdown** — headings, nested and ordered lists, tables, blockquotes, fenced code with
  syntax highlighting, and links as terminal hyperlinks.

## Limitations

- **Providers** — only the `openai-completions` API is wired. Anthropic, Google, Bedrock,
  and OAuth-subscription providers are not.
- **Extensions** — TypeScript extensions listed in `settings.json` are not executed; they
  appear in startup output for display only. Python extensions run.
- **MCP** — stdio and streamable-HTTP servers from `mcp.json` connect in the background and
  their tools register as `mcp__<server>__<tool>`; servers offering resources also get the
  `list_mcp_resources` / `list_mcp_resource_templates` / `read_mcp_resource` tools.
  Server tools follow the node build's exposures: `direct` tools are declared to the model
  immediately, while `codemode` and `deferred` tools stay undeclared and are found with the
  `tool_search` tool (BM25 ranking), which activates the matches for the next model call.
  `/mcp` shows server status. Not ported: OAuth sign-in for HTTP servers (a 401 fails the
  server with a message), the experimental stateless protocol revision, and server
  registration from extensions. There is no codemode script runner, so `tool_search` is the
  only way to reach non-direct tools.
- **Not implemented** — RPC mode / TypeScript SDK, prompt templates, login
  dialogs, version check / self-update, session sharing.

## Tests

Standard library only, no test dependencies:

```bash
.venv/bin/python -m unittest discover -s tests -t .
```

The suite covers the hashline-edit-pro extension (anchor assignment, edit application,
every tool end to end against temporary files, the renderers, batching, the write hook
and model gating), the session tree, the session store, the TUI editor and key decoder,
tool output limits, MCP framing and config, and the extension runtime. Extension tests
point `TAU_HASHLINE_DIR` at a temporary directory and the session tests point
`TAU_CODING_AGENT_DIR` at one too, so neither touches your real state.

Linting is optional and dev-only:

```bash
.venv/bin/ruff check src extensions tests
```

The configuration in `pyproject.toml` selects the rules that catch real mistakes
(undefined names, syntax errors, bugbear) and skips the style rules the ported code
does not follow.

## Layout

```
src/tau/
  ai/            model APIs: messages, streaming, SSE, openai-completions,
                 usage accounting, schema validation with coercion
  agent_core/    the agent loop and tool dispatch
  coding_agent/  sessions, tools, model runtime, settings, system prompt, CLI
  extensions/    the Python extension runtime (see docs/extensions.md)
  tui/           terminal UI: render loop, editor, key parsing, themes, color math
  mcp/           MCP client: JSON-RPC, stdio and streamable-HTTP transports, config
docs/            documentation (extensions.md: writing Python extensions)
extensions/      hashline-edit-pro, ported from the TypeScript original
tests/           unittest suite (see above)
tools/           development helpers: PTY capture, the port-vs-node screen diff, and
                 launcher/ (the system-tau launcher and its install script)
reference/       the superseded TypeScript original, kept for lookup only (gitignored;
                 never a spec for this build)
```
