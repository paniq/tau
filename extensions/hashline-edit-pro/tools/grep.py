"""Port of src/grep.ts — anchored grep.

Searches with ripgrep (which respects .gitignore and skips .git/binary files), then
re-reads each hit file to attach stable anchors and context, returning
`lineNumber:│ anchor│content` hit rows (`lineNumber-│` for context) that are already
served for direct editing.
"""

from __future__ import annotations

import json
import os
import subprocess

from ..constants import MAX_GREP_LINE_BYTES
from ..file_reader import read_norm_file
from ..hashline.hash import MAX_HASH_LINES
from ..hashline.resolve import fmt_row
from ..paths import to_cwd, to_display_path
from ..utils import abort_if, make_prepare_arguments, vis_lines
from ..prompts import load_p, load_guidelines
from ..edit_common import DEFAULT_EDIT_FLAGS
from .. import anchor_registry
from .. import hash_store
from ..served import serve_rows

R_DESC = load_p("../tool-prompts/grep.md")
R_SNIPPET = load_p("../tool-prompts/grep-snippet.md")


def _guide():
    return load_guidelines("../tool-prompts/grep-guidelines.md")


GREP_KS = {"pattern", "path", "glob", "context", "ignoreCase", "literal", "limit"}


def assert_grep_req(request) -> None:
    from ..utils import is_rec, reject_unknown_fields

    if not is_rec(request):
        raise ValueError("[E_BAD_SHAPE] Grep request must be an object.")
    reject_unknown_fields(request, GREP_KS, "Grep request")
    if not isinstance(request.get("pattern"), str):
        raise ValueError('[E_BAD_SHAPE] Grep request requires a "pattern" string.')
    if request.get("path") is not None and not isinstance(request["path"], str):
        raise ValueError('[E_BAD_SHAPE] Grep request field "path" must be a string when provided.')
    if request.get("glob") is not None and not isinstance(request["glob"], str):
        raise ValueError('[E_BAD_SHAPE] Grep request field "glob" must be a string when provided.')
    context = request.get("context")
    if context is not None and (not isinstance(context, int) or isinstance(context, bool) or context < 0):
        raise ValueError('[E_BAD_SHAPE] Grep request field "context" must be a non-negative integer.')


GREP_SCHEMA = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "Search pattern (regex or literal string)"},
        "path": {"type": "string", "description": "File or directory to search in (defaults to the working directory)"},
        "glob": {"type": "string", "description": "Only search files matching this glob (e.g. *.ts or src/**/*.py)"},
        "context": {"type": "integer", "minimum": 0, "description": "Lines of context before and after each match"},
        "ignoreCase": {"type": "boolean", "description": "Case-insensitive search"},
        "literal": {"type": "boolean", "description": "Treat pattern as literal text instead of regex"},
        "limit": {"type": "integer", "minimum": 1, "description": "Maximum number of matches to return (default 100)"},
    },
    "required": ["pattern"],
}

def _resolve_rg_path():
    try:
        from tau.coding_agent.tools_manager import ensure_tool

        found = ensure_tool("rg")
        if found:
            return found
    except Exception:
        pass
    import shutil

    return shutil.which("rg")

def _run_rg(rg_path, pattern, base, req, rg_cwd):
    args = [rg_path, "--json", "--line-number", "--no-heading"]
    if req.get("literal"):
        args.append("--fixed-strings")
    if req.get("ignoreCase"):
        args.append("--ignore-case")
    if req.get("glob"):
        args += ["--glob", req["glob"]]
    args += [pattern, base]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, cwd=rg_cwd, errors="replace")
    except OSError as error:
        raise ValueError(f"[E_ACCESS] Cannot run ripgrep: {error}")
    matches = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") != "match":
            continue
        data = event.get("data", {})
        path_text = (data.get("path") or {}).get("text")
        line_number = data.get("line_number")
        if not path_text or line_number is None:
            continue
        abs_path = path_text if os.path.isabs(path_text) else os.path.join(rg_cwd, path_text)
        abs_path = os.path.realpath(abs_path)
        matches.setdefault(abs_path, []).append(line_number)
    return matches


def _clip_line(line: str, max_bytes: int = MAX_GREP_LINE_BYTES) -> str:
    encoded = line.encode("utf-8")
    if len(encoded) <= max_bytes:
        return line
    return encoded[:max_bytes].decode("utf-8", errors="ignore") + "..."


def reg_grep(api, flags=None):
    flags = flags or DEFAULT_EDIT_FLAGS
    from ..edit_common import with_grep_prompts

    prompted = with_grep_prompts({"description": R_DESC, "snippet": R_SNIPPET, "guidelines": _guide()}, flags)

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        from tau.agent_core.agent_loop import AgentToolResult
        from tau.ai.types import TextContent

        cwd = (ctx or {}).get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        canonical = params
        assert_grep_req(canonical)
        context_lines = canonical.get("context") or 0
        limit = canonical.get("limit") or 100
        base = to_cwd(canonical["path"], cwd) if canonical.get("path") else cwd
        abort_if(signal)
        if not os.path.exists(base):
            raise ValueError(f"[E_NOT_FOUND] File not found: {canonical.get('path') or cwd}")

        rg_path = _resolve_rg_path()
        if rg_path is None:
            raise ValueError("[E_ACCESS] ripgrep is not available; cannot grep.")
        matches = _run_rg(rg_path, canonical["pattern"], base, canonical, cwd)

        sorted_paths = sorted(matches.keys())
        out_rows = []
        kept_matches = 0
        truncated = False
        store = hash_store.load_hash_store()

        for abs_path in sorted_paths:
            if kept_matches >= limit:
                truncated = True
                break
            line_numbers = sorted(set(matches[abs_path]))
            try:
                norm = read_norm_file(abs_path, cwd, {"signal": signal, "maxLines": MAX_HASH_LINES, "store": store, "noPersist": False})
            except Exception:
                continue
            lines = vis_lines(norm["normalized"])
            hashes = norm["fileHashes"]
            display = to_display_path(cwd, abs_path)
            shown = set()
            for ln in line_numbers:
                idx = ln - 1
                for j in range(max(0, idx - context_lines), min(len(lines), idx + context_lines + 1)):
                    shown.add(j)
            out_rows.append(f"=== {display} ===")
            shown_hashes = []
            for idx in sorted(shown):
                if idx >= len(hashes):
                    continue
                is_match = (idx + 1) in line_numbers
                sep = ":" if is_match else "-"
                content = _clip_line(lines[idx])
                out_rows.append(f"{idx + 1}{sep}│{hashes[idx]}│{content}")
                shown_hashes.append(hashes[idx])
            # Context rows are served too, not just matches: every row grep prints is
            # editable, so an agent may legitimately target a context anchor.
            if shown_hashes:
                try:
                    serve_rows(abs_path, hashes, lines, shown_hashes)
                except Exception:
                    pass
            kept_matches += len(line_numbers)

        text = "\n".join(out_rows) if out_rows else "No matches."
        if truncated:
            text += "\n\n[More matches not shown; raise limit or narrow pattern/path.]"
        return AgentToolResult(content=[TextContent(text=text)], details={"matches": kept_matches})

    return {
        "name": "grep",
        "label": "Grep",
        "description": prompted["description"],
        "promptSnippet": prompted["snippet"],
        "promptGuidelines": prompted["guidelines"],
        "prepareArguments": make_prepare_arguments(),
        "parameters": GREP_SCHEMA,
        "executionMode": "sequential",
        "execute": execute,
    }
