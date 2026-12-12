"""Port of src/payload-contract.ts — request validation + schemas for edit tools."""

from __future__ import annotations

from .utils import is_rec, normalize_request, reject_unknown_fields, assert_no_nul
from .constants import TEXT_ENDING_NOTE, TEXT_NOT_STRING_MSG, NEW_CONTENT_NOT_STRING_MSG
from .normalize import to_lf

TEXT_SCHEMA = {
    "type": "string",
    "description": f'The exact text to write in place of the removed range. "" deletes the range. {TEXT_ENDING_NOTE}',
}
REMOVE_FROM_SCHEMA = {"type": "string", "description": "5-char anchor of the FIRST line to remove."}
REMOVE_TO_SCHEMA = {"type": "string", "description": "5-char anchor of the LAST line to remove."}
PATH_REQUIRED_SCHEMA = {
    "type": "string",
    "description": "Path to the file the anchors were served for; required and must match anchor ownership.",
}

ROOT_KS = {"path", "remove_from", "remove_to", "text"}
REPLACE_MATCH_SHAPE_KEYS = ["match", "replacement", "old_string", "new_string"]


def _replace_match_field_hint(request: dict):
    if any(key in request for key in REPLACE_MATCH_SHAPE_KEYS):
        return (
            'This looks like a replace_match request: to change part of a line, call replace_match with '
            '"replace_from", "replace_to", "match", and "replacement"; replace takes "remove_from", "remove_to", and "text".'
        )
    return None


def assert_req(request) -> None:
    if not is_rec(request):
        raise ValueError("[E_BAD_SHAPE] Edit request must be an object.")
    reject_unknown_fields(request, ROOT_KS, "Edit request", _replace_match_field_hint(request))
    if request.get("path") is not None and not isinstance(request["path"], str):
        raise ValueError('[E_BAD_SHAPE] Edit request field "path" must be a string when provided.')
    if not isinstance(request.get("remove_from"), str) or not isinstance(request.get("remove_to"), str):
        raise ValueError(
            '[E_BAD_SHAPE] Edit request requires "remove_from" and "remove_to" anchor strings and a "text" '
            "string with the exact text to write."
        )
    if not isinstance(request.get("text"), str):
        raise ValueError(NEW_CONTENT_NOT_STRING_MSG)
    assert_no_nul([request["text"]])


def norm_req(args, pair=None):
    return normalize_request(args, pair)


def build_edit_tool_schema(require_path: bool):
    props = {
        "remove_from": REMOVE_FROM_SCHEMA,
        "remove_to": REMOVE_TO_SCHEMA,
        "text": TEXT_SCHEMA,
    }
    required = ["remove_from", "remove_to", "text"]
    if require_path:
        props = {"path": PATH_REQUIRED_SCHEMA, **props}
        required = ["path", *required]
    return {"type": "object", "properties": props, "required": required, "additionalProperties": True}


def build_replace_match_tool_schema(require_path: bool):
    props = {
        "replace_from": {"type": "string", "description": "5-char anchor of the FIRST line of the range searched."},
        "replace_to": {
            "type": "string",
            "description": "5-char anchor of the LAST line of the range searched; same as replace_from for a single line.",
        },
        "match": {
            "type": "string",
            "description": (
                "The exact text to find inside the selected lines, copied from the served row: only the fragment "
                "that changes, never text that replacement leaves unchanged. It must stay within one line and hold "
                "text. Every occurrence inside the range is replaced; the text around each match is left untouched. "
                "An occurrence whose edge touches an identifier character is refused with [E_MATCH_NOT_ISOLATED] "
                "unless allowEmbeddedMatch is true."
            ),
        },
        "replacement": {
            "type": "string",
            "description": (
                "The exact replacement for every matched occurrence within the range. \"\" deletes the matches. "
                "The text around each match is kept byte-for-byte."
            ),
        },
        "allowEmbeddedMatch": {
            "type": "boolean",
            "description": "Replace inside a larger identifier too; set when replacing a fragment inside an identifier is intended.",
        },
    }
    required = ["replace_from", "replace_to", "match", "replacement"]
    if require_path:
        props = {"path": PATH_REQUIRED_SCHEMA, **props}
        required = ["path", *required]
    return {"type": "object", "properties": props, "required": required, "additionalProperties": True}


def build_transfer_tool_schema(require_path: bool):
    props = {
        "source_from": {"type": "string", "description": "5-char anchor of the FIRST line of the block to copy/move."},
        "source_to": {"type": "string", "description": "5-char anchor of the LAST line of the block; same as source_from for a single line."},
        "anchor": {"type": "string", "description": "5-char anchor of the destination line the block is placed next to."},
        "direction": {"type": "string", "enum": ["before", "after"], "description": '"before" or "after" (the anchor is the destination line).'},
    }
    required = ["source_from", "source_to", "anchor", "direction"]
    if require_path:
        props = {"path": PATH_REQUIRED_SCHEMA, **props}
        required = ["path", *required]
    return {"type": "object", "properties": props, "required": required, "additionalProperties": True}


# -- insert / transfer / replace_match request validation --------------------------

INSERT_KS = {"path", "anchor", "direction", "text"}


def assert_insert_req(request) -> None:
    if not is_rec(request):
        raise ValueError("[E_BAD_SHAPE] Insert request must be an object.")
    reject_unknown_fields(request, INSERT_KS, "Insert request")
    if request.get("path") is not None and not isinstance(request["path"], str):
        raise ValueError('[E_BAD_SHAPE] Insert request field "path" must be a string when provided.')
    if not isinstance(request.get("anchor"), str) or not request["anchor"]:
        raise ValueError('[E_BAD_SHAPE] Insert request requires an "anchor" string (5-char anchor from read output).')
    if request.get("direction") not in ("before", "after"):
        raise ValueError('[E_BAD_SHAPE] Insert request "direction" must be "before" or "after".')
    if not isinstance(request.get("text"), str):
        raise ValueError(TEXT_NOT_STRING_MSG)
    assert_no_nul([request["text"]])


TRANSFER_KEYS = {"path", "source_from", "source_to", "anchor", "direction"}


def assert_transfer_req(request) -> None:
    if not is_rec(request):
        raise ValueError("[E_BAD_SHAPE] Copy/move request must be an object.")
    reject_unknown_fields(request, TRANSFER_KEYS, "Copy/move request")
    if request.get("path") is not None and not isinstance(request["path"], str):
        raise ValueError('[E_BAD_SHAPE] Copy/move request field "path" must be a string when provided.')
    for key in ("source_from", "source_to", "anchor"):
        if not isinstance(request.get(key), str) or not request[key]:
            raise ValueError(f'[E_BAD_SHAPE] Copy/move request requires a "{key}" string (5-char anchor from read output).')
    if request.get("direction") not in ("before", "after"):
        raise ValueError('[E_BAD_SHAPE] Copy/move request "direction" must be "before" or "after".')


MATCH_KS = {"path", "replace_from", "replace_to", "match", "replacement", "allowEmbeddedMatch"}


def single_line_match(raw: str) -> str:
    text = to_lf(raw)
    fragment = text[:-1] if text.endswith("\n") else text
    line_break = fragment.find("\n")
    if line_break >= 0:
        column = len(fragment[:line_break]) + 1
        raise ValueError(
            f"[E_BAD_SHAPE] match must stay within one line, but the value contains a line break at column {column}. "
            "A trailing line break is accepted as the line's own terminator; a match that spans lines belongs to replace."
        )
    if not fragment:
        raise ValueError('[E_BAD_SHAPE] Replace-match request field "match" must be a non-empty string holding the exact text to find.')
    return fragment


def replacement_fragment(raw: str) -> str:
    text = to_lf(raw)
    return text[:-1] if text.endswith("\n") else text


def assert_replace_match_req(request) -> None:
    if not is_rec(request):
        raise ValueError("[E_BAD_SHAPE] Replace-match request must be an object.")
    if "old_string" in request or "new_string" in request:
        raise ValueError('[E_BAD_SHAPE] Replace-match request no longer accepts "old_string"/"new_string"; use "match" and "replacement".')
    reject_unknown_fields(request, MATCH_KS, "Replace-match request")
    if request.get("path") is not None and not isinstance(request["path"], str):
        raise ValueError('[E_BAD_SHAPE] Replace-match request field "path" must be a string when provided.')
    for key in ("replace_from", "replace_to", "match", "replacement"):
        if not isinstance(request.get(key), str):
            raise ValueError(f'[E_BAD_SHAPE] Replace-match request requires a "{key}" string.')
    if not request["replace_from"] or not request["replace_to"]:
        raise ValueError('[E_BAD_SHAPE] Replace-match request requires non-empty "replace_from" and "replace_to" anchors.')
    if request.get("allowEmbeddedMatch") is not None and not isinstance(request["allowEmbeddedMatch"], bool):
        raise ValueError('[E_BAD_SHAPE] Replace-match request field "allowEmbeddedMatch" must be a boolean when provided.')
    single_line_match(request["match"])
    assert_no_nul([request["replacement"]])
