# tau-py

A from-scratch Python port of the Tau coding agent (original: `@duangle/tau-coding-agent`
1.9.0). Goal: a behaviorally identical `tau` you can run instead of the Node original,
with as few external dependencies as possible — this port uses **only the Python standard
library**.

## Installed

This port is installed as the system `tau`: `~/.tau/agent/bin/tau` now execs
`~/tau-py/.venv/bin/tau`. The original Node launcher is preserved as
`~/.tau/agent/bin/tau-node` (run it directly, or restore the original `tau` with
`cp ~/.tau/agent/bin/tau-node ~/.tau/agent/bin/tau`). `~/bin/tau` is a symlink to the
launcher, so it follows automatically.

## Status

This is a working port of Tau's core, verified end-to-end against a live OpenAI-compatible
llama.cpp server. It is **not yet a 100% feature-for-feature clone**; see "Gaps" below.

What works:
- **Agent loop** — streaming assistant responses, reasoning/thinking blocks, parallel tool
  execution, steering and follow-up queues, abort.
- **Tools** — `read`, `write`, `edit`, `bash`, `grep`, `find`, `ls`, with the original's
  truncation limits, output accumulation, and per-file mutation queue.
- **Sessions** — JSONL session files in the original's tree format (`id`/`parentId`, v3),
  resume (`--continue`, `--session`, `--session-id`), forking, the same entry types
  (`message`, `model_change`, `thinking_level_change`, `system` prompt sections, ...).
- **Models** — `models.json` provider registry, `--model provider/id[:thinking]`,
  `--provider`, thinking-level maps and clamping. Only the `openai-completions` API is wired
  (this machine's setup); other provider APIs are not ported.
- **CLI** — `tau -p "prompt"` (text), `--mode json` (JSONL events), interactive fullscreen
  TUI, `--help`, `--version`, `--list-models`, `--agent-dir`, `--session-dir`, `--no-session`,
  `--thinking`, `--tools`/`--exclude-tools`, `--append-system-prompt`, `--name`.
- **System prompt** — the original's sectioned prompt (preamble, tools, rules, docs, cwd,
  project context from `AGENTS.md`/`CLAUDE.md`, `APPEND_SYSTEM.md` addendum), with the same
  tool snippets and guidelines.
- **TUI** — alternate-screen renderer, scrollable streaming transcript, multi-line editor,
  footer status bar (cwd, model, thinking level, token totals), slash commands, and the
  shipped dark/light themes (OKHSL colors converted to 24-bit ANSI).

## Running it

```bash
cd ~/tau-py
python3 -m venv .venv
.venv/bin/pip install -e .          # installs the `tau` console script
.venv/bin/tau --help
```

Run it interactively from any project directory:

```bash
.venv/bin/tau --model local-llama-cpp/llama-cpp-ti
```

or non-interactively:

```bash
.venv/bin/tau -p "Summarize this repository"
```

It reads the same `~/.tau/agent/` config as the original (`models.json`, `settings.json`,
`auth.json`), so your existing provider setup applies. Use `--agent-dir <dir>` to point at a
different config directory.

## Layout

```
src/tau/
  ai/            port of @duangle/tau-ai (messages, streaming, openai-completions, SSE,
                 streaming-JSON salvage parser, schema validation w/ coercion, usage, uuidv7)
  agent_core/    port of @duangle/tau-agent-core (agent loop, Agent class)
  coding_agent/  port of @duangle/tau-coding-agent (session manager, tools, model runtime,
                 settings, system prompt, CLI, interactive TUI glue)
  tui/           terminal UI (render loop, editor, key parsing, themes, OKHSL color math)
reference/       the original TypeScript sources, extracted from the shipped sourcemaps.
                 This is the 1:1 reference every module was ported against.
tools/           extract_sources.py — regenerates reference/ from the installed release.
```

## Gaps (not 1:1 with the original)

- **Extensions**: your `settings.json` lists TypeScript extensions (`emote-audio-pi`,
  `compact-tool-calls`, `pi-hashline-edit-pro`). This port cannot load TS extensions; a
  Python extension system would be required. The base `edit` tool is exact-text replacement
  (the original's default, before the hashline extension).
- **Compaction**: enabled in your settings but not implemented. With a 1M-token context
  window it rarely triggers, but very long sessions will eventually need it.
- **Skills / MCP servers / prompt templates**: discovery and loading not implemented.
- **RPC mode** (`--mode rpc`, the TypeScript SDK): not implemented.
- **TUI extras**: autocomplete overlays, in-app search, mouse selection/copy-on-select,
  LaTeX, terminal image graphics, the full keybinding/undo/kill-ring editor, and animated
  loaders are not ported. Slash commands cover the common model/thinking/name/session actions.
- **Session tree**: `/tree` navigation, branching, and fork/clone UX are not implemented;
  `--continue` and `--session` cover the common flows.
- **Providers**: only `openai-completions` is wired. Anthropic / Google / Bedrock / OAuth
  subscription providers are not ported.
- **Misc**: version check, self-update, package manager, bug-report, and session share are
  not ported.

## Verification performed

- Streaming + reasoning + tool-call argument salvage against llama.cpp on `:8080`.
- Full tool-use turns (write/read/edit/bash/grep/find/ls) in print mode.
- Session resume and JSON event mode.
- Session file shape compared against real original tau sessions.
- Interactive TUI driven through a pseudo-terminal: prompt echo, streamed reply, a tool-use
  turn that created a file, and clean exit on `/quit`.