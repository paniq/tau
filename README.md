# tau

A coding agent that reads and edits code, runs commands, and keeps session history.
It runs in the browser by default; one-shot print and JSON modes cover scripting.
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
with this checkout's venv path. The launcher also honors `$TAU_PORT_TAU`.

## Running

`tau` opens the web front end in your browser, from any project directory:

```bash
.venv/bin/tau --model local-llama-cpp/llama-cpp-ti
```

`webtau` is the same server under a second name, and adds `--no-browser` (print the URL
instead of opening one) and `--port <port>`:

```bash
.venv/bin/webtau --no-browser
.venv/bin/tau --port 8080 --model local-llama-cpp/llama-cpp-ti
```

To script it, run headless with `-p`/`--print` or `--mode json`; a piped stdin/stdout
selects headless too:

```bash
.venv/bin/tau -p "Summarize this repository"
.venv/bin/tau --mode json -p "List the files in src/"
```

`webtau` runs the same session — same flags for model, thinking, sessions, tools,
extensions, and MCP — behind an HTTP server: a JSON API plus a server-sent-events
stream that the single-page client renders as a transcript. Tool calls appear as
collapsible cards with their arguments and results, thinking as a collapsed block,
and the header carries model, thinking level, a `tools n/m` menu, and the context meter.
Prompting while a run is in flight queues a steering message; the stop button (or Esc)
interrupts it.

The server binds to `127.0.0.1` and has no authentication: anything bound elsewhere
is an unauthenticated agent with a shell in the current directory.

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
  `read` returns images, which the browser UI displays inline.
- **Extensions** — Python extensions load from `settings.json` `packages` (a line prefixed
  with `#` is commented out). `extensions/hashline-edit-pro` ships with the repo: anchored
  `read`/`replace`/`replace_match`/`insert`/`copy`/`move`/`grep`/`undo_last_change`, where
  every line carries a stable 5-character anchor, edits are rejected on a stale or ambiguous
  anchor rather than fuzzy-matched. Results carry the anchored diff.
- **Sessions** — JSONL session files in a tree format (`id`/`parentId`), resume
  (`--continue`, `--session`), forking, and compaction (`/compact`, plus automatic
  compaction near the context window limit).
- **Skills** — discovered from `~/.tau/agent/skills`, `<cwd>/.tau/skills`,
  `<cwd>/.agents/skills`, and `~/.agents/skills`, and injected into the system prompt.
  Project-local skill directories are gated on a per-project trust decision (`/trust`).
- **Web UI** — the browser client (`tau` / `webtau`): a streaming transcript with
  collapsible tool cards and thinking blocks, image attachments (button, paste, or drop),
  session switching, slash-command and filesystem-path completion in the input, and
  syntax-highlighted code. Dark and light themes follow the system preference.
- **Markdown** — headings, nested and ordered lists, tables, blockquotes, fenced code with
  syntax highlighting, and links.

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
- **Web interface** — a prototype. No image paste or file attachments, no slash-command
  completion, and no session tree: the browser shows one linear transcript for the session
  it opened, extension tools render raw arguments and results instead of their previews,
  and there is no authentication or multi-user state.

## Tests

Standard library only, no test dependencies:

```bash
.venv/bin/python -m unittest discover -s tests -t .
```

The suite covers the hashline-edit-pro extension (anchor assignment, edit application,
every tool end to end against temporary files, batching, the write hook
and model gating), the session tree, the session store,
tool output limits, MCP framing and config, the web front end (event fan-out, the state
snapshot, and the HTTP surface driven against a scripted model), and the extension runtime.
Extension tests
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
  mcp/           MCP client: JSON-RPC, stdio and streamable-HTTP transports, config
  web/           webtau: HTTP server, SSE event hub, and the single-page browser client
docs/            documentation (extensions.md: writing Python extensions)
extensions/      hashline-edit-pro, ported from the TypeScript original
tests/           unittest suite (see above)
tools/           development helpers: LLM probe/relay, tool audit, MCP smoke server,
                 and launcher/ (the system-tau launcher and its install script)
reference/       the superseded TypeScript original, kept for lookup only (gitignored;
                 never a spec for this build)
```
