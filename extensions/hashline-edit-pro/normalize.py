"""Port of src/normalize.ts."""

from __future__ import annotations

# A line ending is one of "\r\n", "\n", "\r".


def detect_ending(content: str) -> str:
    cr_idx = content.find("\r")
    lf_idx = content.find("\n")
    if cr_idx == -1 and lf_idx == -1:
        return "\n"
    if cr_idx == -1:
        return "\n"
    if lf_idx == -1:
        return "\r"
    if cr_idx < lf_idx:
        return "\r\n" if content[cr_idx + 1 : cr_idx + 2] == "\n" else "\r"
    return "\n"


def to_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def restore_endings(text: str, ending: str) -> str:
    if ending == "\r\n":
        return text.replace("\n", "\r\n")
    if ending == "\r":
        return text.replace("\n", "\r")
    return text


def strip_bom(content: str):
    if content.startswith("\ufeff"):
        return "\ufeff", content[1:]
    return "", content
