"""Port of src/insert.ts — anchored insert, built on the replace pipeline.

Insert replaces the anchor line with itself plus the new lines (before/after), so it
reuses exec_pipeline + commit_edit from tools/replace.py.
"""

from __future__ import annotations

from ..file_reader import read_norm_file
from ..hashline.hash import MAX_HASH_LINES
from ..hashline.parse import parse_hash_ref, parse_payload_text
from ..hashline.resolve import resolve_anchor_line, strip_anchor_row
from ..paths import to_cwd
from ..utils import is_rec, literal_escape_hints, split_lines
from ..prompts import load_p, load_guidelines
from ..edit_common import with_insert_prompts, DEFAULT_EDIT_FLAGS, queued_edit
from ..payload_contract import assert_insert_req, norm_req
from ..fs_write import resolve_in_cwd
from .. import anchor_registry
from .. import hash_store
from .replace import exec_pipeline, commit_edit

R_DESC = load_p("../tool-prompts/insert.md")
R_SNIPPET = load_p("../tool-prompts/insert-snippet.md")


def _insert_guide():
    return load_guidelines("../tool-prompts/insert-guidelines.md")


INSERT_SCHEMA_BASE = {
    "anchor": {"type": "string", "description": "5-char anchor of the line to insert next to."},
    "direction": {"type": "string", "enum": ["after", "before"], "description": '"after" or "before"'},
    "text": {
        "type": "string",
        "description": "The exact text to insert; an empty string inserts one blank line. Never include the anchor line.",
    },
}


def build_insert_tool_schema(require_path: bool):
    props = dict(INSERT_SCHEMA_BASE)
    required = ["anchor", "direction", "text"]
    if require_path:
        props = {"path": {"type": "string", "description": "Path to the file the anchor was served for."}, **props}
        required = ["path", *required]
    return {"type": "object", "properties": props, "required": required, "additionalProperties": True}


def reg_insert(api, flags=None):
    flags = flags or DEFAULT_EDIT_FLAGS
    prompted = with_insert_prompts({"description": R_DESC, "snippet": R_SNIPPET, "guidelines": _insert_guide()}, flags)
    parameters = build_insert_tool_schema(flags.get("requirePath", False))

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        cwd = (ctx or {}).get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        canonical = norm_req(params)
        assert_insert_req(canonical)
        literal_escapes = literal_escape_hints([canonical["text"]], "text")

        anchor = canonical["anchor"]
        owner = anchor_registry.owner_of(parse_hash_ref(strip_anchor_row(anchor.strip(), "anchor entry"))["hash"])
        target_path = canonical.get("path") if canonical.get("path") else (owner["path"] if owner else None)
        if target_path is None:
            raise ValueError("[E_STALE_ANCHOR] The anchor was not served in this session. Call read() first.")

        def work(absolute, resolved):

            from ..batch import batch_member_for, execute_batch_member

            member = batch_member_for(tool_call_id)
            if member is not None:
                return execute_batch_member(member, target_path, resolved, cwd, signal)
            store = hash_store.load_hash_store()
            norm = read_norm_file(target_path, cwd, {"signal": signal, "maxLines": MAX_HASH_LINES, "store": store})
            file_lines = split_lines(norm["normalized"])
            ref = parse_hash_ref(strip_anchor_row(anchor.strip(), "anchor entry"))
            line = resolve_anchor_line(ref, file_lines, norm["fileHashes"], norm["absolutePath"])
            anchor_line = file_lines[line - 1] if norm["normalized"] else None
            parsed = parse_payload_text("\n" if not canonical["text"] else canonical["text"])
            if anchor_line is None:
                edit_text = list(parsed["lines"])
            elif canonical["direction"] == "after":
                edit_text = [anchor_line, *parsed["lines"]]
            else:
                edit_text = [*parsed["lines"], anchor_line]
            pipe = exec_pipeline(
                target_path,
                {"remove_from": ref["hash"], "remove_to": ref["hash"], "text": edit_text},
                cwd,
                {"signal": signal},
            )
            return commit_edit(
                pipe, absolute, resolved, [ref["hash"], ref["hash"]], literal_escapes, signal,
                verb="inserted", noop_noun="Insertion",
                folded_anchor_lines=0 if anchor_line is None else 1,
            )

        return queued_edit(target_path, cwd, signal, work)

    return {
        "name": "insert",
        "label": "Insert",
        "description": prompted["description"],
        "promptSnippet": prompted["snippet"],
        "promptGuidelines": prompted["guidelines"],
        "parameters": parameters,
        "executionMode": "sequential",
        "execute": execute,
    }
