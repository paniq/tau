# NOTES.md — project brief for ~/tau

Evergreen only: what the project is, how to verify it, decisions already made, and the
current direction. No progress history. `README.md` is the public doc; `PLAN.md` (local only, gitignored) holds
active feature plans, which are retired when their feature lands.

## 1. What this is

A coding agent that lives in the terminal: streaming agent loop with reasoning blocks,
parallel tool execution, steering/follow-up queues, sessions (JSONL tree format), skills,
MCP, Python extensions, and a fullscreen TUI.

- **Language:** Python, **standard library only** — never `pip install` a runtime dep.
  `ruff` is a dev-only extra.
- **Repo:** `~/tau`, branch `main`, remote `origin` = `git@github.com:paniq/tau.git`.
- **Package:** `src/tau/` with `ai/`, `agent_core/`, `coding_agent/`, `tui/`, `mcp/`,
  `extensions/`. Editable-installed into `.venv/`.
- **Installed as the system `tau`:** the launcher is tracked in the repo at
  `tools/launcher/tau` and installed with `tools/launcher/install.sh` (copies it to
  `~/.tau/agent/bin/tau`, writes the `~/.tau/agent/port-tau` pointer file with this
  checkout's venv path). Resolution order: `$TAU_PORT_TAU`, else the pointer file, else
  the Node fallback. `~/bin/tau` symlinks the launcher. The original Node build is
  preserved as `~/.tau/agent/bin/tau-node` (rollback:
  `cp ~/.tau/agent/bin/tau-node ~/.tau/agent/bin/tau`).

### Layout

```
src/tau/
  ai/            model APIs: messages, streaming, SSE, openai-completions, usage,
                 schema validation, estimate.py, progress.py
  agent_core/    the agent loop and tool dispatch
  coding_agent/  sessions, tools, model runtime, settings, system prompt, skills,
                 tool_search, mcp_integration, CLI entry/args
  tui/           render loop, editor, key parser, themes, markdown, tree, latex,
                 kitty graphics layer
  mcp/           MCP client: JSON-RPC, stdio + streamable-HTTP transports, config
extensions/
  hashline-edit-pro/   anchored edit tools ported from the TS original
tools/
  pty_capture.py, screen_emul.py, tui_compare.py   PTY verification harness
  mcp_smoke_server.py                              smoke-test MCP server
tests/         stdlib unittest suite
reference/     the original TypeScript (785 files), gitignored, kept for lookup
```

## 2. Current direction

The port is **detached from the original**. The TUI-fidelity task is closed: startup,
footer, conversation rendering, overlays, tree, markdown, LaTeX, images, kitty keyboard
and graphics all match the node build closely enough (verified by PTY capture diffs).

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
- TUI: `tools/pty_capture.py` drives a real PTY and reconstructs the screen;
  `tools/tui_compare.py --from-session` replays a session through both builds.
  Compare against `tau-node` when a change should be visible there.
- Test server: `local-llama-cpp` at `http://localhost:8080/v1` (model id `llama-cpp-ti`).
  The settings default `remote-llama-cpp` at `:8081` is down, so tests must pass
  `--model local-llama-cpp/llama-cpp-ti`.
- Real-terminal client behavior (mouse selection, SGR mouse sequences, clipboard): serve
  the TUI through `ttyd` and drive it with playwright. ttyd's web front end is xterm.js,
  which speaks the same escape protocols a native terminal does, so the input path is real
  end to end:
  `ttyd -p 7682 -i 127.0.0.1 -W bash -lc 'cd <proj> && exec tau'`, then chromium opens
  `http://127.0.0.1:7682/` and `page.mouse` / `page.keyboard` / `page.screenshot()` drive
  and capture it. ttyd and playwright are already installed; no system changes needed.
  **Not for kitty graphics:** this ttyd build's bundled xterm.js has no image addon, so
  kitty image escapes render as nothing (a raw transmit+placement shows no image in a
  screenshot). Verify image placement against a real kitty terminal instead.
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
- Intentional TUI divergences: ctrl+c copies the editor selection (clear is ctrl+a +
  backspace), ctrl+d exits when idle and empty, slash-menu Enter completes and runs in one
  keystroke (Tab completes only), mouse selection uses a lighter blue than theme
  selectedBg, borders draw at full width where the reference uses 119/120.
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
  both — `_get_field` in `tui/app.py` and the `_block_type`/`_block_get` helpers in
  `ai/api/openai_completions.py` are the pattern.
- **Render loop:** full redraw each frame; write lines with `\x1b[K` + `\r\n` (no trailing
  newline on the last), then `\x1b[J` to clear stale content below, then position the
  cursor. Never `\x1b[J` first — that erases the frame. Truncation is ANSI-aware
  (`_truncate_to_width`). The prompt runs in a worker thread; session events set a dirty
  flag and the render loop redraws. Keep that architecture.
- **Kitty graphics are floating overlays.** An image is not clipped to the text grid, so
  the renderer must clip each placement to the transcript viewport itself: `_kitty_place`
  crops with the kitty source-rectangle keys (y/h in pixels, r in display rows) and
  `_viewport_image_placements` maps each image to the frame rows it shows. Frames are
  wrapped in synchronized output (`?2026h`/`?2026l`) so the per-frame placement delete and
  re-place never flash. Placement rides the cursor position (`C=1` keeps it there), so a
  placement escape must be emitted while the cursor sits on the image's first visible row.
- **Commit early and often.** `reference/` and `PLAN.md` are gitignored and absent from
  all history; nothing in them may appear in commits.
- The venv is editable-installed: source edits take effect on the next `tau` invocation.

## 6. Known gaps (current state, not a backlog)

- MCP servers without an explicit `"exposure": "direct"` in `mcp.json` do not declare
  their tools up front; the model finds them with `tool_search` (node-faithful semantics).
- No codemode script runner, so `tool_search` is the only route to non-direct tools.
- The node build refreshes model catalogs in the background; the port does not.
- `/settings` shows the seven settings the port has; the reference lists 34, the rest
  belonging to unimplemented features.