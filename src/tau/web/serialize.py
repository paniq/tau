"""JSON conversion for the objects that cross the HTTP boundary.

Agent messages, content blocks, tools, and models are dataclasses; events carry
whichever of them the loop produced. Everything that leaves the process goes
through here first so the browser only ever sees plain JSON.
"""

from __future__ import annotations

from typing import Any


def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return jsonable(to_dict())
    if hasattr(value, "__dict__"):
        return jsonable(vars(value))
    return str(value)