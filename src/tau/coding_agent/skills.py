"""Skill discovery and prompt formatting.

Port of reference/tau-coding-agent/src/core/skills.ts (plus the skill-directory
scanning the original does through package-manager.ts). Stdlib only: the
YAML frontmatter is parsed by hand (simple `key: value` lines).
"""

from __future__ import annotations


import os
import re
from dataclasses import dataclass, field
from typing import List, Optional

from .config import get_agent_dir

MAX_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024

IGNORE_FILE_NAMES = (".gitignore", ".ignore", ".fdignore")


@dataclass
class Skill:
    name: str
    description: str
    file_path: str
    base_dir: str
    disable_model_invocation: bool = False


@dataclass
class LoadSkillsResult:
    skills: List[Skill] = field(default_factory=list)
    diagnostics: List[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Frontmatter (hand-rolled; the original uses the yaml package)
# ---------------------------------------------------------------------------

def _extract_frontmatter(content: str):
    """Port of utils/frontmatter.ts extractFrontmatter.

    Returns (yaml_string_or_None, body).
    """
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.startswith("\ufeff"):
        normalized = normalized[1:]
    if not normalized.startswith("---"):
        return None, normalized
    end_index = normalized.find("\n---", 3)
    if end_index == -1:
        return None, normalized
    return normalized[4:end_index], normalized[end_index + 4:].strip()


def _parse_frontmatter(content: str) -> dict:
    yaml_string, _body = _extract_frontmatter(content)
    frontmatter = {}
    if not yaml_string:
        return frontmatter
    for line in yaml_string.split("\n"):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        # Strip matching quotes from simple scalar values.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if value.lower() == "true":
            frontmatter[key] = True
        elif value.lower() == "false":
            frontmatter[key] = False
        elif value:
            frontmatter[key] = value
        else:
            frontmatter[key] = ""
    return frontmatter


# ---------------------------------------------------------------------------
# Validation (ports of validateName / validateDescription)
# ---------------------------------------------------------------------------

def _validate_name(name: str) -> List[str]:
    errors = []
    if len(name) > MAX_NAME_LENGTH:
        errors.append(f"name exceeds {MAX_NAME_LENGTH} characters ({len(name)})")
    if not re.fullmatch(r"[a-z0-9-]+", name):
        errors.append("name contains invalid characters (must be lowercase a-z, 0-9, hyphens only)")
    if name.startswith("-") or name.endswith("-"):
        errors.append("name must not start or end with a hyphen")
    if "--" in name:
        errors.append("name must not contain consecutive hyphens")
    return errors


def _validate_description(description) -> List[str]:
    if not isinstance(description, str) or description.strip() == "":
        return ["description is required"]
    if len(description) > MAX_DESCRIPTION_LENGTH:
        return [f"description exceeds {MAX_DESCRIPTION_LENGTH} characters ({len(description)})"]
    return []


# ---------------------------------------------------------------------------
# Ignore rules (simplified port of the `ignore` package handling)
# ---------------------------------------------------------------------------

class _IgnoreMatcher:
    def __init__(self):
        self._rules = []  # list of (negated, compiled_pattern)

    def add_patterns(self, patterns: List[str]):
        for pattern in patterns:
            negated = pattern.startswith("!")
            if negated:
                pattern = pattern[1:]
            pattern = pattern.rstrip("/")
            if not pattern:
                continue
            if pattern.startswith("/"):
                pattern = pattern[1:]
            if "/" not in pattern:
                compiled = re.compile(r"(?:^|/)" + _glob_to_regex(pattern) + r"(?:/|$)")
            else:
                compiled = re.compile(_glob_to_regex(pattern) + r"(?:/|$)")
            self._rules.append((negated, compiled))

    def ignores(self, rel_path: str) -> bool:
        ignored = False
        for negated, compiled in self._rules:
            if compiled.search(rel_path):
                ignored = not negated
        return ignored


def _glob_to_regex(pattern: str) -> str:
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 2] == "**":
                out.append(".*")
                i += 2
                if pattern[i:i + 1] == "/":
                    i += 1
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == ".":
            out.append(r"\.")
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def _prefix_ignore_pattern(line: str, prefix: str) -> Optional[str]:
    trimmed = line.strip()
    if not trimmed:
        return None
    if trimmed.startswith("#") and not trimmed.startswith("\\#"):
        return None
    pattern = line
    negated = False
    if pattern.startswith("!"):
        negated = True
        pattern = pattern[1:]
    elif pattern.startswith("\\!"):
        pattern = pattern[1:]
    if pattern.startswith("/"):
        pattern = pattern[1:]
    prefixed = f"{prefix}{pattern}" if prefix else pattern
    return f"!{prefixed}" if negated else prefixed


def _add_ignore_rules(ig: _IgnoreMatcher, dir_: str, root_dir: str):
    relative_dir = os.path.relpath(dir_, root_dir)
    prefix = relative_dir.replace(os.sep, "/") + "/" if relative_dir != "." else ""
    for filename in IGNORE_FILE_NAMES:
        ignore_path = os.path.join(dir_, filename)
        if not os.path.exists(ignore_path):
            continue
        try:
            with open(ignore_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            patterns = [p for p in (_prefix_ignore_pattern(l, prefix) for l in content.split("\n")) if p]
            if patterns:
                ig.add_patterns(patterns)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _load_skill_from_file(file_path: str) -> tuple:
    """Port of loadSkillFromFile. Returns (skill_or_None, diagnostics)."""
    diagnostics = []
    is_declared_skill = os.path.basename(file_path) == "SKILL.md"

    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            raw_content = f.read()
    except OSError as e:
        diagnostics.append({"type": "warning", "message": str(e), "path": file_path})
        return None, diagnostics

    frontmatter = _parse_frontmatter(raw_content)

    description = frontmatter.get("description")
    has_description = isinstance(description, str) and description.strip() != ""
    if not is_declared_skill and not has_description:
        return None, diagnostics

    skill_dir = os.path.dirname(file_path)
    parent_dir_name = os.path.basename(skill_dir)

    for error in _validate_description(description):
        diagnostics.append({"type": "warning", "message": error, "path": file_path})

    frontmatter_name = frontmatter.get("name")
    if not isinstance(frontmatter_name, str):
        frontmatter_name = None
    name = frontmatter_name or parent_dir_name

    for error in _validate_name(name):
        diagnostics.append({"type": "warning", "message": error, "path": file_path})

    # Still load the skill even with warnings, unless description is missing.
    if not has_description:
        return None, diagnostics

    return Skill(
        name=name,
        description=description,
        file_path=file_path,
        base_dir=skill_dir,
        disable_model_invocation=frontmatter.get("disable-model-invocation") is True,
    ), diagnostics


def load_skills_from_dir(dir_: str) -> LoadSkillsResult:
    """Port of loadSkillsFromDirInternal (single source, no ignore matcher reuse).

    Discovery rules:
    - if a directory contains SKILL.md, treat it as a skill root and stop recursing
    - otherwise load direct non-hidden .md children at the root
    - recurse into subdirectories to find SKILL.md
    """
    skills: List[Skill] = []
    diagnostics: List[dict] = []
    if not os.path.isdir(dir_):
        return LoadSkillsResult(skills, diagnostics)

    ig = _IgnoreMatcher()
    _add_ignore_rules(ig, dir_, dir_)

    try:
        entries = sorted(os.scandir(dir_), key=lambda e: e.name)
    except OSError:
        return LoadSkillsResult(skills, diagnostics)
    entries = list(entries)

    # A SKILL.md in this dir makes it a skill root.
    for entry in entries:
        if entry.name != "SKILL.md":
            continue
        full_path = os.path.join(dir_, entry.name)
        try:
            if not os.path.isfile(full_path):
                continue
        except OSError:
            continue
        rel_path = os.path.relpath(full_path, dir_).replace(os.sep, "/")
        if ig.ignores(rel_path):
            continue
        skill, diags = _load_skill_from_file(full_path)
        if skill:
            skills.append(skill)
        diagnostics.extend(diags)
        return LoadSkillsResult(skills, diagnostics)

    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.name == "node_modules":
            continue
        full_path = os.path.join(dir_, entry.name)
        try:
            is_directory = entry.is_dir()
            is_file = entry.is_file()
        except OSError:
            continue

        rel_path = os.path.relpath(full_path, dir_).replace(os.sep, "/")
        ignore_path = rel_path + "/" if is_directory else rel_path
        if ig.ignores(ignore_path):
            continue

        if is_directory:
            sub = load_skills_from_dir(full_path)
            skills.extend(sub.skills)
            diagnostics.extend(sub.diagnostics)
            continue

        if not is_file or not entry.name.endswith(".md"):
            continue
        skill, diags = _load_skill_from_file(full_path)
        if skill:
            skills.append(skill)
        diagnostics.extend(diags)

    return LoadSkillsResult(skills, diagnostics)


def load_skills(cwd: str, agent_dir: Optional[str] = None, skill_paths: Optional[List[str]] = None,
                include_defaults: bool = True, trusted: bool = True) -> LoadSkillsResult:
    """Port of loadSkills, extended with the cross-agent `~/.agents/skills` and
    `<cwd>/.agents/skills` conventions (which the original wires up via
    package-manager.ts)."""
    agent_dir = agent_dir if agent_dir else get_agent_dir()
    skill_map = {}
    real_path_set = set()
    all_diagnostics: List[dict] = []

    def add_result(result: LoadSkillsResult):
        all_diagnostics.extend(result.diagnostics)
        for skill in result.skills:
            try:
                real_path = os.path.realpath(skill.file_path)
            except OSError:
                real_path = skill.file_path
            if real_path in real_path_set:
                continue
            if skill.name in skill_map:
                all_diagnostics.append({
                    "type": "collision",
                    "message": f'name "{skill.name}" collision',
                    "path": skill.file_path,
                })
            else:
                skill_map[skill.name] = skill
                real_path_set.add(real_path)

    if include_defaults:
        add_result(load_skills_from_dir(os.path.join(agent_dir, "skills")))
        if trusted:
            add_result(load_skills_from_dir(os.path.join(cwd, ".tau", "skills")))
            add_result(load_skills_from_dir(os.path.join(cwd, ".agents", "skills")))
        add_result(load_skills_from_dir(os.path.join(os.path.expanduser("~"), ".agents", "skills")))

    for raw_path in skill_paths or []:
        resolved = os.path.realpath(os.path.expanduser(raw_path.strip())) if raw_path.strip() else None
        if not resolved or not os.path.exists(resolved):
            all_diagnostics.append({"type": "warning", "message": "skill path does not exist", "path": raw_path})
            continue
        try:
            if os.path.isdir(resolved):
                add_result(load_skills_from_dir(resolved))
            elif os.path.isfile(resolved) and resolved.endswith(".md"):
                skill, diags = _load_skill_from_file(resolved)
                if skill:
                    add_result(LoadSkillsResult([skill], diags))
                else:
                    all_diagnostics.extend(diags)
            else:
                all_diagnostics.append({"type": "warning", "message": "skill path is not a markdown file", "path": resolved})
        except OSError as e:
            all_diagnostics.append({"type": "warning", "message": str(e), "path": resolved})

    return LoadSkillsResult(list(skill_map.values()), all_diagnostics)


# ---------------------------------------------------------------------------
# Prompt formatting (port of formatSkillsForPrompt)
# ---------------------------------------------------------------------------

def _escape_xml(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "&apos;"))


def format_skills_for_prompt(skills: List[Skill], file_read_tool: str = "read") -> str:
    visible_skills = [s for s in skills if not s.disable_model_invocation]
    if not visible_skills:
        return ""

    lines = [
        "\n\nThe following skills provide specialized instructions for specific tasks.",
        {"read": "Use the read tool to load a skill's file when the task matches its description.",
         "bash": "Use bash to load a skill's file when the task matches its description.",
         }.get(file_read_tool, "Load a skill's file when the task matches its description."),
        "Resolve relative paths against the skill's directory (parent of SKILL.md). Use absolute paths in tool calls.",
        "",
        "<available_skills>",
    ]
    for skill in visible_skills:
        lines.append("  <skill>")
        lines.append(f"    <name>{_escape_xml(skill.name)}</name>")
        lines.append(f"    <description>{_escape_xml(skill.description)}</description>")
        lines.append(f"    <location>{_escape_xml(skill.file_path)}</location>")
        lines.append("  </skill>")
    lines.append("</available_skills>")
    return "\n".join(lines)