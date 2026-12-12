"""Port of tau-mcp/src/model-content.ts + protocol/content.ts (the model-facing conversion)."""

from __future__ import annotations

import os
import re
import tempfile
from urllib.parse import urlparse

# Output can carry private data, so only the user may read the files (port of utils/output-files.ts).
OUTPUT_FILE_MODE = 0o600


def save_to_temp_file(data: bytes, extension: str) -> str:
    """Write data to a new `tau-mcp-*` file in the temp directory and return its path."""
    fd, path = tempfile.mkstemp(prefix="tau-mcp-", suffix=extension, dir=tempfile.gettempdir())
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(path, OUTPUT_FILE_MODE)
    return path


def to_llm_content(result: dict) -> list:
    """Convert a tool result to text and image content for a model. A result without content
    blocks but with `structuredContent` becomes its JSON."""
    content = [_block_to_llm_content(block) for block in result.get("content") or []]
    if not content and result.get("structuredContent") is not None:
        import json

        content.append({"type": "text", "text": json.dumps(result["structuredContent"], indent=2, ensure_ascii=False)})
    return content


def _block_to_llm_content(block: dict) -> dict:
    block_type = block.get("type")
    if block_type == "text":
        return {"type": "text", "text": block.get("text", "")}
    if block_type == "image":
        return {"type": "image", "data": block.get("data", ""), "mimeType": block.get("mimeType", "")}
    if block_type == "audio":
        return {"type": "text", "text": f"[audio {block.get('mimeType', '')} omitted]"}
    if block_type == "resource_link":
        return {"type": "text", "text": f"{block.get('name', '')}: {block.get('uri', '')}"}
    if block_type == "resource":
        resource = block.get("resource") or {}
        if "text" in resource:
            return {"type": "text", "text": resource["text"]}
        mime_type = resource.get("mimeType")
        if mime_type and mime_type.startswith("image/"):
            return {"type": "image", "data": resource.get("blob", ""), "mimeType": mime_type}
        return {
            "type": "text",
            "text": f"[binary resource {resource.get('uri', '')} ({mime_type or 'unknown type'}) omitted]",
        }
    return {"type": "text", "text": f"[unsupported MCP content {block_type}]"}


def to_mcp_model_content(server: str, result: dict, save_output=None, read_resource_tool: str = None) -> list:
    """Model-facing content of `server`'s result: text and images, embedded text resources as
    text, binary resources saved where the model can read them, and resource links that name the
    tool reading them."""
    content_blocks = result.get("content") or []
    if not content_blocks:
        return to_llm_content(result)
    converted: list = []
    for block in content_blocks:
        converted.extend(_block_to_content(server, block, save_output, read_resource_tool))
    return converted


def _block_to_content(server: str, block: dict, save_output, read_resource_tool) -> list:
    block_type = block.get("type")
    if block_type == "resource_link":
        details = [d for d in [block.get("mimeType"), _format_size(block["size"]) if block.get("size") is not None else None] if d]
        read = f". Read it with {read_resource_tool} (server \"{server}\")" if read_resource_tool else ""
        description = f": {block['description']}" if block.get("description") else ""
        title = block.get("title") or block.get("name", "")
        details_part = f" ({', '.join(details)})" if details else ""
        return [
            {
                "type": "text",
                "text": f"[Resource {block.get('uri', '')} \"{title}\"{details_part}{description}{read}]",
            }
        ]
    if block_type == "resource":
        resource = block.get("resource") or {}
        if "blob" in resource and not (resource.get("mimeType") or "").startswith("image/"):
            uri = resource.get("uri", "")
            mime_type = resource.get("mimeType")
            import base64

            data = base64.b64decode(resource["blob"])
            if _is_text_mime_type(mime_type):
                return [{"type": "text", "text": data.decode("utf-8", errors="replace")}]
            if save_output is None:
                return to_llm_content({"content": [block]})
            kind = f"{mime_type or 'unknown type'}, {_format_size(len(data))}"
            try:
                path = save_output(data, _extension_of(uri))
                return [{"type": "text", "text": f"[Binary resource {uri} ({kind}) saved to {path}]"}]
            except Exception as error:
                return [{"type": "text", "text": f"[Binary resource {uri} ({kind}) could not be saved: {error}]"}]
    return to_llm_content({"content": [block]})


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / (1024 * 1024):.1f}MB"


def _is_text_mime_type(mime_type) -> bool:
    if not mime_type:
        return False
    mime_type = mime_type.split(";", 1)[0].strip().lower()
    return mime_type.startswith("text/") or mime_type == "application/json" or mime_type.endswith("+json") or mime_type.endswith("+xml")


def _extension_of(uri: str) -> str:
    path = urlparse(uri).path if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", uri) else uri
    match = re.search(r"\.[A-Za-z0-9]{1,8}$", path)
    return match.group(0) if match else ".bin"