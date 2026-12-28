# NOTES.md — project brief for ~/tau

Evergreen only: what the project is, how to verify it, decisions already made, and the
current direction. No progress history. `README.md` is the public doc; `PLAN.md` (local only, gitignored) holds
active feature plans, which are retired when their feature lands.

## 1. What this is

A coding agent that runs in the browser: streaming agent loop with reasoning blocks,
parallel tool execution, steering/follow-up queues, sessions (JSONL tree format), skills,
MCP, and Python extensions.

- **Language:** Python, **standard library only** — never `pip install` a runtime dep.
  `ruff` is a dev-only extra.
- **Repo:** `~/tau`, branch `main`, remote `origin` = `git@github.com:paniq/tau.git`.
- **Package:** `src/tau/` with `ai/`, `agent_core/`, `coding_agent/`, `mcp/`,
  `extensions/`. Editable-installed into `.venv/`.
- **Installed as the system `tau`:** the launcher is tracked in the repo at
  `tools/launcher/tau` and installed with `tools/launcher/install.sh` (copies it to
  `~/.tau/agent/bin/tau`, writes the `~/.tau/agent/port-tau` pointer file with this
  checkout's venv path). Resolution order: `$TAU_PORT_TAU`, else the pointer file.
  `~/bin/tau` symlinks the launcher. The Node build and its managed install have been
  removed from this machine; `reference/` is the only remaining copy of the original.

### Layout

```
src/tau/
  ai/            model APIs: messages, streaming, SSE, openai-completions, usage,
                 schema validation, estimate.py, progress.py
  agent_core/    the agent loop and tool dispatch
  coding_agent/  sessions, tools, model runtime, settings, system prompt, skills,
                 tool_search, mcp_integration, CLI entry/args
  mcp/           MCP client: JSON-RPC, stdio + streamable-HTTP transports, config
  web/           webtau: HTTP server (stdlib), SSE event hub, single-page browser client
extensions/
  hashline-edit-pro/   anchored edit tools ported from the TS original
tools/
  mcp_smoke_server.py                              smoke-test MCP server
tests/         stdlib unittest suite
reference/     the original TypeScript (785 files), gitignored, kept for lookup
```

## 2. Current direction

The port is **detached from the original**. The terminal interface is gone: webtau (the
browser client, which `tau` launches by default) is the only front end.

From here the port grows its **own features**; fidelity to tau-node is no longer a goal,
only a baseline not to regress. `reference/` stays on disk (gitignored) for as long as it
remains useful for lookup — do not delete it without asking.

New features are planned in `PLAN.md`, one plan per feature.

## 3. How to verify

- Tests: `.venv/bin/python -m unittest discover -s tests -t .` (~1s).
- Lint: `.venv/bin/ruff check src extensions tests` (config in `pyproject.toml`; F401 and
  friends are deliberately ignored — see the comments there).
- Non-interactive sanity: `tau --model local-llama-cpp/llama-cpp-ti -p "say OK"` and
  `--mode json`. These modes are faithful to the original; don't break them.
- Test server: `local-llama-cpp` at `http://localhost:8080/v1` (model id `llama-cpp-ti`).
  The settings default `remote-llama-cpp` at `:8081` is down, so tests must pass
  `--model local-llama-cpp/llama-cpp-ti`.
- Do not reach for XTEST, xdotool, Xvfb or ImageMagick `import`: synthetic X input never
  reaches mutter on this machine, and the XWayland root cannot be screenshotted either.

## 4. Decisions already made (do not re-litigate without being asked)

- **Providers:** only `openai-completions` is wired. Anthropic/Google/Bedrock/OAuth are
  not needed and won't be done.
- **TS extensions:** not executed, by decision. The three TypeScript packages in the
  user's `settings.json` appear in startup output for display only. Python extensions run.
- **Not ported, by decision:** RPC mode / SDK, prompt-template discovery, login dialogs,
  version check / self-update, session sharing, the editor kill-ring, branch summaries
  (and the `session_before_tree` extension event that gates them), MCP OAuth sign-in, the
  stateless MCP protocol revision, extension-registered MCP servers.
- **Anchor values** in hashline-edit-pro differ from the node build (mint cursor vs
  xxh32 of the line). Uniqueness and stability hold; the user does not care.
- **Version** is 0.1 (startup shows `v0.1`), not the node build's 1.9.0.
- **Docs source of truth:** the system prompt's docs section points only at docs bundled
  with this repo (README.md, `docs/`, resolved from the install location via
  `TAU_PACKAGE_DIR` or walking up to the package root). It never points at the node
  release, which is flagged as superseded in the prompt. `reference/README.md` and the
  README layout carry the same caveat; extension authorship is documented in
  `docs/extensions.md`.

## 5. Constraints & gotchas

- **Stdlib only.** No YAML/image libs/curses; frontmatter and image headers are parsed
  by hand.
- **Dict-vs-dataclass messages:** session-replayed messages are dicts (camelCase), freshly
  streamed ones are dataclasses (snake_case). Anything touching message content must handle
  both — the `_block_type`/`_block_get` helpers in `ai/api/openai_completions.py` are the
  pattern.
- **Commit early and often.** `reference/` and `PLAN.md` are gitignored and absent from
  all history; nothing in them may appear in commits.
- The venv is editable-installed: source edits take effect on the next `tau` invocation.

## 2a. The web front end (`webtau`)

The only front end: `tau` delegates to it by default, so the two share session, model, and
flags. `src/tau/web/` holds `server.py` (stdlib
`ThreadingHTTPServer`: JSON API plus SSE), `hub.py` (event fan-out with a replay ring and
per-subscriber coalescing of streaming deltas), `state.py` (the snapshot a fresh tab
renders), `serialize.py` (dataclasses → JSON), `cli_entry.py`, and `static/` (one HTML
shell, one stylesheet, one script, plus a vendored highlight.js for code fences — no
build step). With no session flag the server resumes the most recent session for the
directory; the browser can attach images (button, paste, drop), switch or start sessions
from a header menu, and gets slash-command and filesystem-path completion in the input.
A stats line above the composer shows elapsed time and streamed-token rate during a run.

Two rules worth keeping: nothing crosses the HTTP boundary unless it went through
`jsonable`, and the client is event-driven — `message_end` appends, `message_update`
replaces the provisional bubble, `tool_execution_*` update the card for that call id.
`/api/state` is the rebuild path for a fresh tab or a reconnect past the ring.

It binds loopback and has no auth. Do not add a `--host 0.0.0.0` convenience without a
token: that would expose a shell in the working directory to the network.

Three traps this prototype already fell into, so they are not repeated:

- **Never infer the HTTP verb from the body.** `api("/api/abort")` with no body became a
  GET and answered `no route`, so the stop button and Esc silently did nothing. The client
  now has `apiGet`/`apiPost`; mutations always send POST with `{}` at worst.
- **An empty session reports `thinkingLevel: "off"`.** Copying the console's model
  resolution without its `!= "off"` guard pinned every new webtau session to "off" and
  never reached `defaultThinkingLevel` in settings.json.
- **The loop emits a system patch message every turn** (tool loadout changes). It is
  filtered out of `/api/state` but arrives over the event stream too, so the client has to
  drop `role === "system"` as well or a stray SYSTEM row appears above each prompt.

## 6. Known gaps (current state, not a backlog)

- MCP servers without an explicit `"exposure": "direct"` in `mcp.json` do not declare
  their tools up front; the model finds them with `tool_search` (node-faithful semantics).
- No codemode script runner, so `tool_search` is the only route to non-direct tools.
- The node build refreshes model catalogs in the background; the port does not.
- `/settings` shows the seven settings the port has; the reference lists 34, the rest
  belonging to unimplemented features.