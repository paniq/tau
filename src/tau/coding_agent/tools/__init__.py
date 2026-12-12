"""Port of core/tools/index.ts: tool creation registry."""

from .bash import create_bash_tool
from .edit import create_edit_tool
from .find import create_find_tool
from .grep import create_grep_tool
from .ls import create_ls_tool
from .read import create_read_tool
from .write import create_write_tool

ALL_TOOL_NAMES = {"read", "bash", "edit", "write", "grep", "find", "ls"}


def create_tool(tool_name: str, cwd: str, options=None):
    options = options or {}
    if tool_name == "read":
        return create_read_tool(cwd, options.get("read", {}).get("autoResizeImages", True) if isinstance(options.get("read"), dict) else True)
    if tool_name == "bash":
        return create_bash_tool(cwd)
    if tool_name == "edit":
        return create_edit_tool(cwd)
    if tool_name == "write":
        return create_write_tool(cwd)
    if tool_name == "grep":
        return create_grep_tool(cwd)
    if tool_name == "find":
        return create_find_tool(cwd)
    if tool_name == "ls":
        return create_ls_tool(cwd)
    raise ValueError(f"Unknown tool name: {tool_name}")


def create_coding_tools(cwd: str):
    return [create_read_tool(cwd), create_bash_tool(cwd), create_edit_tool(cwd), create_write_tool(cwd)]


def create_read_only_tools(cwd: str):
    return [create_read_tool(cwd), create_grep_tool(cwd), create_find_tool(cwd), create_ls_tool(cwd)]