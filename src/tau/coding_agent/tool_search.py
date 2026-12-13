"""Port of tau-codemode/src/ranking.ts (the BM25 tool ranker) and the `tool_search` tool
(port of tau-coding-agent/src/extensions/tool-search/tool.ts).

The ranker scores tools by Okapi BM25 (k1 1.2, b 0.75) over their name, description, and
parameter text, with the namespace as a separate field. `tool_search` ranks the tools that
are registered but not declared to the model and activates the matches, so the next model
call sees them.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from typing import TYPE_CHECKING, Callable, Optional
from urllib.parse import unquote

if TYPE_CHECKING:  # pragma: no cover - annotation only
    from ..agent_core.agent_loop import AgentTool

TOOL_SEARCH_TOOL_NAME = "tool_search"
DEFAULT_TOOL_SEARCH_LIMIT = 8

TOOL_SEARCH_DESCRIPTION = (
    "# Tool discovery\n\n"
    "Searches over deferred tool metadata with BM25 and exposes matching tools for the next model call.\n\n"
    "Some of the tools, such as tools of MCP servers, may not have been provided to you upfront, and you "
    "should use this tool (`tool_search`) to search for the required tools. For MCP tool discovery, always "
    "use `tool_search`."
)

TOOL_SEARCH_PROMPT_SNIPPET = "Search for tools that are not loaded yet and load the matches"

TOOL_SEARCH_PARAMETERS = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Search query for deferred tools."},
        "limit": {"type": "number", "description": f"Maximum number of tools to return. Defaults to {DEFAULT_TOOL_SEARCH_LIMIT}."},
    },
    "required": ["query"],
}

K1 = 1.2
B = 0.75
# A query term in the name counts this many times its IDF: a name match beats any number of
# mentions in the text.
NAME_WEIGHT = 3.0
# A query term in the namespace text counts this many times its IDF: it helps find the
# namespace but not the tool in it.
NAMESPACE_WEIGHT = 0.5

STOP_WORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is", "it",
        "of", "on", "or", "that", "the", "this", "to", "with",
    }
)

_CAMEL_LOWER_UPPER = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_UPPER_UPPER = re.compile(r"([A-Z]+)([A-Z][a-z])")
_ASCII_ONLY = re.compile(r"^[a-z0-9 ]*$")
_PLAIN_TERM = re.compile(r"^[a-z0-9]+$")
_ESING = re.compile(r"(ches|shes|sses|xes|zes)$")


def stem(term: str) -> str:
    """Naive singular form, so `issues` matches `issue` and `searches` matches `search`."""
    if len(term) > 4 and term.endswith("ies"):
        return f"{term[:-3]}y"
    if len(term) > 4 and _ESING.search(term):
        return term[:-2]
    if len(term) > 3 and term.endswith("s") and not term.endswith("ss"):
        return term[:-1]
    return term


def tokenize(text: str) -> list:
    """Word segmentation with identifier boundaries and English stop words/singular forms.

    The node original uses Intl.Segmenter for non-ASCII text; this port splits non-ASCII on
    whitespace instead, which segments spaced languages (Russian, Greek, ...) the same and
    treats an unspaced run (Chinese written without spaces) as one term.
    """
    normalized = unicodedata.normalize("NFC", text)
    normalized = _CAMEL_LOWER_UPPER.sub(r"\1 \2", normalized)
    normalized = _CAMEL_UPPER_UPPER.sub(r"\1 \2", normalized)
    normalized = normalized.lower()
    normalized = re.sub(r"[^\w]", " ", normalized, flags=re.UNICODE)
    normalized = normalized.replace("_", " ")
    if _ASCII_ONLY.match(normalized):
        words = normalized.split(" ")
    else:
        words = re.findall(r"\S+", normalized)
    terms = []
    for word in words:
        if not word or word in STOP_WORDS:
            continue
        terms.append(stem(word) if _PLAIN_TERM.match(word) else word)
    return terms


def normalize_name(name: str) -> str:
    """Lowercase with characters invalid in script identifiers as `_`, so `dev-radius` matches
    `dev_radius`."""
    return re.sub(r"[^a-z0-9_$]", "_", name.strip().lower())


def is_exact_name_query(query: str, name: str) -> bool:
    """Whether the whole query is the tool's name: its full name or a suffix after a `__`
    separator, so `thread_read` names `mcp__app__thread_read`."""
    normalized = normalize_name(name)
    return normalized == query or normalized.endswith(f"__{query}")


def _index_document(document: dict) -> dict:
    text_counts = Counter(tokenize(document["text"]))
    segments = document["name"].split("__")
    return {
        "name": document["name"],
        "name_terms": set(tokenize(document["name"])),
        "local_name_terms": list(dict.fromkeys(tokenize(segments[-1]))),
        "text_counts": text_counts,
        "text_length": sum(text_counts.values()),
        "namespace_terms": set(tokenize(document.get("namespace_text") or "")),
    }


def rank_documents(query: str, documents: list, limit: int) -> list:
    """Okapi BM25 over `text`, with the name and the namespace as separate fields: the names of
    the best matches, best first; ties keep document order.

    - A tool that matches more of the query's terms, in any field, ranks above one that matches
      fewer, whatever their scores.
    - A query term in the name scores more than any number of mentions in the text.
    - A tool whose whole local name (after the last `__`) is in the query gets a bonus worth one
      more match of every query term.
    - A query that is exactly a tool's name, or its name after a `__`, ranks that tool first.

    Only `text` is length-normalized. Each document: {"name", "text", "namespace_text"?}.
    """
    query_terms = set(tokenize(query))
    if not query_terms or not documents or limit <= 0:
        return []
    indexed = [_index_document(document) for document in documents]
    average_length = sum(document["text_length"] for document in indexed) / len(indexed) or 1
    idf = {}
    for term in query_terms:
        frequency = sum(
            1
            for document in indexed
            if term in document["name_terms"] or term in document["text_counts"] or term in document["namespace_terms"]
        )
        idf[term] = math.log(1 + (len(indexed) - frequency + 0.5) / (frequency + 0.5))
    full_name_bonus = sum(idf.values())
    exact_query = normalize_name(query)
    matches = []
    for document in indexed:
        norm = K1 * (1 - B + (B * document["text_length"]) / average_length)
        score = 0.0
        covered = 0
        for term in query_terms:
            count = document["text_counts"].get(term, 0)
            weight = (
                (NAME_WEIGHT if term in document["name_terms"] else 0)
                + (NAMESPACE_WEIGHT if term in document["namespace_terms"] else 0)
                + (count * (K1 + 1)) / (count + norm)
            )
            if weight > 0:
                covered += 1
            score += idf[term] * weight
        if score == 0:
            continue
        local = document["local_name_terms"]
        if local and all(term in query_terms for term in local):
            score += full_name_bonus
        matches.append(
            {
                "name": document["name"],
                "score": score,
                "covered": covered,
                "exact": is_exact_name_query(exact_query, document["name"]),
            }
        )
    matches.sort(key=(lambda match: (match["exact"], match["covered"], match["score"])), reverse=True)
    return [match["name"] for match in matches[:limit]]


# -- search text over a tool's description and parameters


def resolve_schema_ref(ref: str, root) -> Optional[object]:
    """A local JSON pointer (`#`, `#/properties/...`) resolved against `root` (port of
    tau-codemode declarations.ts resolveSchemaRef)."""
    if ref != "#" and not ref.startswith("#/"):
        return None
    current = root
    for segment in ref[2:].split("/"):
        if not segment:
            continue
        try:
            decoded = unquote(segment)
        except ValueError:
            return None
        key = decoded.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    if isinstance(current, bool):
        return current
    return current if isinstance(current, dict) else None


def tool_search_text(tool: dict) -> str:
    """Search text of a tool: its description and its parameters' names and descriptions,
    following local `$ref`s. The ranker reads the name from the document's `name`."""
    parts = [tool.get("description") or ""]
    schema = tool.get("inputSchema")
    _schema_text(schema, schema, parts, {id(schema)} if isinstance(schema, dict) else set())
    return " ".join(part for part in parts if part.strip() != "")


def _schema_text(schema, root, parts: list, seen: set):
    if not isinstance(schema, dict):
        return
    ref = schema.get("$ref")
    if isinstance(ref, str):
        target = resolve_schema_ref(ref, root)
        if isinstance(target, dict) and id(target) not in seen:
            seen.add(id(target))
            _schema_text(target, root, parts, seen)
    if isinstance(schema.get("description"), str):
        parts.append(schema["description"])
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, property_schema in properties.items():
            parts.append(name)
            _schema_text(property_schema, root, parts, seen)
    _schema_text(schema.get("items"), root, parts, seen)
    for key in ("anyOf", "oneOf", "allOf"):
        variants = schema.get(key)
        if isinstance(variants, list):
            for variant in variants:
                _schema_text(variant, root, parts, seen)


# -- the tool_search tool


def create_tool_search_tool(search_and_load: Callable[[str, int], list]) -> "AgentTool":
    """The `tool_search` tool. `search_and_load(query, limit)` ranks the searchable tools,
    activates the matches, and returns them as [{"name", "description"}]."""
    from ..agent_core.agent_loop import AgentTool

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        params = params or {}
        query = params.get("query")
        if not isinstance(query, str) or query.strip() == "":
            raise ValueError("query must not be empty")
        limit = params.get("limit", DEFAULT_TOOL_SEARCH_LIMIT)
        if not isinstance(limit, (int, float)) or isinstance(limit, bool) or not float(limit).is_integer() or limit <= 0:
            raise ValueError("limit must be a positive integer")
        tools = search_and_load(query.strip(), int(limit))
        if not tools:
            text = "No matching tools found."
        else:
            text = (
                f"Loaded {len(tools)} tool{'s' if len(tools) != 1 else ''}. They are available from your next call:\n"
                + "\n".join(f"- {tool['name']}: {(tool['description'] or '').strip().splitlines()[0] if (tool['description'] or '').strip() else ''}" for tool in tools)
            )
        from ..agent_core.agent_loop import AgentToolResult
        from ..ai.types import TextContent

        return AgentToolResult(
            content=[TextContent(text=text)],
            details={"loaded": [tool["name"] for tool in tools]},
        )

    return AgentTool(
        name=TOOL_SEARCH_TOOL_NAME,
        description=TOOL_SEARCH_DESCRIPTION,
        parameters=TOOL_SEARCH_PARAMETERS,
        label=TOOL_SEARCH_TOOL_NAME,
        execute=execute,
    )


# -- the mcp_servers prompt section


MAX_SERVER_DESCRIPTION_CHARS = 250
MAX_SERVERS_SECTION_CHARS = 4096


def render_servers_section(listings: list) -> Optional[str]:
    """The `mcp_servers` section: every enabled server whose tools are not declared, with its
    namespace and a one-line summary. `listings`: [{"name", "summary"}], None when empty."""
    listed = sorted(listings, key=(lambda entry: entry["name"]))
    if not listed:
        return None
    intro = "MCP servers whose tools are not declared to you. Load the tools of these servers with `tool_search`."

    def truncate(text: str, maximum: int) -> str:
        if len(text) <= maximum:
            return text
        return "" if maximum <= 1 else f"{text[: maximum - 1].rstrip()}…"

    heads = [f"- mcp__{entry['name'].replace('-', '_')} (tool_search)" for entry in listed]

    def size(kept: int) -> int:
        omitted = len(listed) - kept
        lines = [intro, *heads[:kept]]
        if omitted > 0:
            lines.append(f"- … {omitted} more server{'s' if omitted != 1 else ''}; find their tools with `tool_search`")
        return len("\n".join(lines))

    kept = len(listed)
    while kept > 0 and size(kept) > MAX_SERVERS_SECTION_CHARS:
        kept -= 1
    per_server = 0
    if kept > 0:
        per_server = min(MAX_SERVER_DESCRIPTION_CHARS, (MAX_SERVERS_SECTION_CHARS - size(kept)) // kept - 2)
    lines = []
    for index, entry in enumerate(listed[:kept]):
        head = heads[index]
        summary = truncate(entry["summary"], per_server) if per_server > 0 else ""
        lines.append(f"{head}: {summary}" if summary else head)
    omitted = len(listed) - kept
    if omitted > 0:
        lines.append(f"- … {omitted} more server{'s' if omitted != 1 else ''}; find their tools with `tool_search`")
    return "\n".join(lines)