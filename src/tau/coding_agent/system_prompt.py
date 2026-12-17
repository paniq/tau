"""Port of core/system-prompt.ts."""

from __future__ import annotations

import os
import re
from typing import Optional

from ..ai.text import get_system_message_text
from .config import get_docs_path, get_examples_path, get_readme_path

SYSTEM_PROMPT_SECTION_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


def normalize_build_system_prompt_options(input: dict) -> dict:
    return {
        "customPrompt": input.get("customPrompt"),
        "forceSystemPrompt": input.get("forceSystemPrompt"),
        "selectedTools": (
            list(input["selectedTools"])
            if input.get("selectedTools") is not None
            else ["read", "bash", "edit", "write"]
        ),
        "hiddenTools": list(input.get("hiddenTools") or []),
        "toolSnippets": dict(input.get("toolSnippets") or {}),
        "toolGuidelines": {name: list(g) for name, g in (input.get("toolGuidelines") or {}).items()},
        "promptGuidelines": list(input.get("promptGuidelines") or []),
        "appendSystemPrompt": input.get("appendSystemPrompt") or "",
        "noRolePrompt": bool(input.get("noRolePrompt")),
        "sections": dict(input.get("sections") or {}),
        "cwd": input.get("cwd"),
        "contextFiles": [dict(f) for f in (input.get("contextFiles") or [])],
        "skills": list(input.get("skills") or []),
    }


def _render_project_context(context_files: list) -> str:
    return "\n\n".join(
        ["Project-specific instructions and guidelines:"]
        + [
            f'<project_instructions path="{f["path"]}">\n{f["content"]}\n</project_instructions>'
            for f in context_files
        ]
    )


def _build_rules(selected_tools: list, tool_guidelines: dict, prompt_guidelines: list, generic_rules: bool = True) -> str:
    rules: list = []
    seen: set = set()

    def add_rule(rule: str):
        normalized = rule.strip()
        if not normalized or normalized in seen:
            return
        seen.add(normalized)
        rules.append(normalized)

    has_bash = "bash" in selected_tools
    has_powershell = "powershell" in selected_tools
    has_grep = "grep" in selected_tools
    has_find = "find" in selected_tools
    has_ls = "ls" in selected_tools

    if (has_bash or has_powershell) and not has_grep and not has_find and not has_ls:
        if has_bash and has_powershell:
            add_rule("Use bash or PowerShell for file operations like listing, searching, and finding files")
        elif has_powershell:
            add_rule("Use PowerShell for file operations like listing, searching, and finding files")
        else:
            add_rule("Use bash for file operations like ls, rg, find")

    for name in selected_tools:
        for rule in tool_guidelines.get(name) or []:
            add_rule(rule)
    for rule in prompt_guidelines:
        add_rule(rule)
    if generic_rules:
        add_rule("Be concise in your responses")
        add_rule("Show file paths clearly when working with files")
    return "\n".join(f"- {rule}" for rule in rules)




def _build_docs_section() -> str:
    readme = get_readme_path()
    if not (readme and os.path.isfile(readme)):
        return ""
    lines: list = []
    lines.append(
        "Tau documentation (read only when the user asks about the harness itself, its "
        "extensions, skills, sessions, or TUI):"
    )
    lines.append(f"- Main documentation: {readme}")
    docs = get_docs_path()
    if docs and os.path.isdir(docs):
        lines.append(f"- Additional docs: {docs}")
    examples = get_examples_path()
    if examples and os.path.isdir(examples):
        lines.append(f"- Examples: {examples}")
    lines.append(
        "- Resolve docs/... and examples/... paths under Additional docs and Examples "
        "above, not the current working directory"
    )
    lines.append(
        "- When asked about extensions, read docs/extensions.md if present and follow the "
        "Python extension runtime in src/tau/extensions/; the shipped example is "
        "extensions/hashline-edit-pro"
    )
    return "\n".join(lines)


def build_system_prompt_sections(input: dict) -> dict:
    options = normalize_build_system_prompt_options(input)
    custom_prompt = options["customPrompt"]
    selected_tools = options["selectedTools"]
    hidden_tools = options["hiddenTools"]
    tool_snippets = options["toolSnippets"]
    tool_guidelines = options["toolGuidelines"]
    prompt_guidelines = options["promptGuidelines"]
    append_system_prompt = options["appendSystemPrompt"]
    custom_sections = options["sections"]
    cwd = options["cwd"]
    context_files = options["contextFiles"]
    skills = options["skills"]
    no_role_prompt = options["noRolePrompt"]

    for name in custom_sections:
        if not SYSTEM_PROMPT_SECTION_NAME.match(name) or name == "preamble":
            raise ValueError(f"Invalid system prompt section name: {name}")

    declared_tools = [name for name in selected_tools if name not in hidden_tools]
    prompt_sections: dict = {}
    if custom_prompt:
        prompt_sections["preamble"] = custom_prompt
    else:
        if not no_role_prompt:
            prompt_sections["preamble"] = (
                "You are a coding assistant running inside tau, a coding agent harness. "
                "Help users inspect files, run commands, and modify code."
            )
        visible_tools = [name for name in declared_tools if tool_snippets.get(name)]
        tools = "\n".join(f"- {name}: {tool_snippets[name]}" for name in visible_tools) if visible_tools else "(none)"
        if visible_tools:
            tools += "\n\nAdditional tools may be available."
        prompt_sections["tools"] = tools
        rules_text = _build_rules(
            declared_tools, tool_guidelines, prompt_guidelines, generic_rules=not no_role_prompt
        )
        if rules_text:
            prompt_sections["rules"] = rules_text
        docs_section = _build_docs_section()
        if docs_section and not no_role_prompt:
            prompt_sections["docs"] = docs_section

    if append_system_prompt:
        prompt_sections["addendum"] = append_system_prompt
    if context_files:
        prompt_sections["project_context"] = _render_project_context(context_files)
    readers = ["read", "bash"]
    skill_file_read_tool = next((tool for tool in readers if tool in declared_tools), None)
    if skill_file_read_tool is None and any(tool in selected_tools for tool in readers):
        skill_file_read_tool = "indirect"
    if skill_file_read_tool and skills:
        from .skills import format_skills_for_prompt

        skills_prompt = format_skills_for_prompt(skills, skill_file_read_tool).strip()
        if skills_prompt:
            prompt_sections["skills"] = skills_prompt
    if declared_tools:
        prompt_sections["cwd"] = cwd.replace("\\", "/")
    for name, content in custom_sections.items():
        if content:
            prompt_sections[name] = content

    sections = {}
    if "preamble" in prompt_sections:
        sections["preamble"] = prompt_sections["preamble"]
    for name, content in prompt_sections.items():
        if name != "preamble":
            sections[name] = f"<{name}>\n{content}\n</{name}>"
    return sections


def build_system_prompt_state(input: dict) -> dict:
    if input.get("forceSystemPrompt") is not None:
        return {"content": input["forceSystemPrompt"]}
    return {"content": "", "sections": build_system_prompt_sections(input)}


def build_system_prompt(input: dict) -> str:
    return get_system_message_text({"role": "system", **build_system_prompt_state(input), "timestamp": 0})


def diff_system_prompt_sections(previous: dict, current: dict):
    patch: dict = {}
    for name, text in current.items():
        if previous.get(name) != text:
            patch[name] = text
    for name in previous:
        if current.get(name) is None:
            patch[name] = None
    return patch if patch else None