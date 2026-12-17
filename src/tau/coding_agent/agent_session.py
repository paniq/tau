"""Port of core/agent-session.ts + core/sdk.ts (local subset).

The session owns the agent, the tool registry, the system prompt state, and
session persistence. Extensions, MCP, compaction, and virtual models are not
ported yet; the mechanics they hook are inert.
"""

from __future__ import annotations

import os
import threading
from typing import Callable, Optional

from ..ai.event_stream import AbortSignal
from ..ai.transcript import get_current_system_message
from ..ai.progress import StreamProgress
from ..ai.text import content_text
from ..ai.types import ImageContent, TextContent, now_ms
from ..agent_core.agent import Agent
from ..agent_core.agent_loop import AgentTool
from .config import get_agent_dir
from .messages import convert_to_llm
from .resource_loader import load_project_context_files
from .session_manager import SessionManager, build_session_context, build_session_projection
from .system_prompt import (
    build_system_prompt_sections,
    diff_system_prompt_sections,
    normalize_build_system_prompt_options,
)

DEFAULT_THINKING_LEVEL = "medium"


def _load_append_system_prompt(cwd: str, agent_dir: str, extra_values=None, skip_file_sources: bool = False) -> str:
    """Port of the resource loader's APPEND_SYSTEM.md handling: project first, then global,
    then --append-system-prompt values (each read as a file when it names one).
    skip_file_sources drops the two APPEND_SYSTEM.md files but keeps extra_values."""
    paths = []
    if not skip_file_sources:
        paths = [
            os.path.join(cwd, ".tau", "APPEND_SYSTEM.md"),
            os.path.join(agent_dir, "APPEND_SYSTEM.md"),
        ]
    parts = []
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
            if content.strip():
                parts.append(content)
        except OSError:
            pass
    for value in extra_values or []:
        if os.path.exists(value):
            try:
                with open(value, "r", encoding="utf-8") as f:
                    parts.append(f.read())
                continue
            except OSError:
                pass
        parts.append(value)
    return "\n\n".join(parts)

class AgentSession:
    def __init__(
        self,
        agent: Agent,
        session_manager: SessionManager,
        settings_manager,
        cwd: str,
        model_runtime,
        agent_dir: Optional[str] = None,
        custom_system_prompt: Optional[str] = None,
        append_system_prompt: Optional[list] = None,
        skills: Optional[list] = None,
        no_context_files: bool = False,
        no_role_prompt: bool = False,
    ):
        self.agent = agent
        self.session_manager = session_manager
        self.settings_manager = settings_manager
        self.cwd = cwd
        self.model_runtime = model_runtime
        self.agent_dir = agent_dir if agent_dir is not None else get_agent_dir()

        self._tool_registry: dict[str, AgentTool] = {}
        self._tool_prompt_snippets: dict[str, str] = {}
        self._tool_prompt_guidelines: dict[str, list] = {}
        self._base_system_prompt_options: Optional[dict] = None
        self._listeners: list = []
        self._listeners_lock = threading.Lock()
        self._last_assistant_message = None
        self._ctx_model = None

        self.skills = list(skills or [])
        self.mcp = None
        self.extension_host = None  # set by ExtensionHost; None when extensions are off
        self._extra_prompt_sections: dict = {}
        # Seed the transcript from the session.
        self.no_context_files = no_context_files
        self.no_role_prompt = no_role_prompt
        self._context_files = [] if no_context_files else load_project_context_files(cwd, self.agent_dir)
        self._append_system_prompt = _load_append_system_prompt(
            cwd, self.agent_dir, append_system_prompt, skip_file_sources=no_context_files
        )
        self._custom_system_prompt = custom_system_prompt
        agent.subscribe(self._handle_agent_event)
        self._install_next_turn_refresh()
        # Live request progress, read by the TUI working indicator.
        self.progress = StreamProgress()
        self.agent.stream_options["onProgress"] = self.progress

    # -- tool registry

    def register_tool(self, tool: AgentTool, snippet: Optional[str] = None, guidelines: Optional[list] = None):
        # Inject the extension context so tools see cwd, model, and session metadata.
        inner_execute = tool.execute

        def execute_with_ctx(tool_call_id, params, signal=None, on_update=None):
            return inner_execute(tool_call_id, params, signal, on_update, self._make_ctx())

        import dataclasses

        tool = dataclasses.replace(tool, execute=execute_with_ctx)
        self._tool_registry[tool.name] = tool
        if snippet:
            self._tool_prompt_snippets[tool.name] = snippet
        if guidelines:
            self._tool_prompt_guidelines[tool.name] = list(guidelines)
    def get_tool_names(self) -> list:
        return list(self._tool_registry.keys())

    def get_active_tool_names(self) -> list:
        return [t.name for t in self.agent.tools]

    def set_active_tools_by_name(self, tool_names: list):
        self._set_active_tools(tool_names)

    def _set_active_tools(self, tool_names: list):
        requested = list(tool_names)
        kept = [name for name in self.get_active_tool_names() if name in set(requested)]
        tools = []
        seen = set()
        for name in [*kept, *requested]:
            if name in seen:
                continue
            seen.add(name)
            tool = self._tool_registry.get(name)
            if tool:
                tools.append(tool)
        self.agent.tools = tools
        self._rebuild_system_prompt([tool.name for tool in tools])

    def _install_next_turn_refresh(self):
        """Port of the node build's next-turn refresh: before each assistant response, pick up
        changes made since the run started — tools activated by tool_search, MCP servers that
        connected late, system prompt section changes."""
        from ..agent_core.agent_loop import AgentContext

        def prepare_next_turn_with_context(turn, signal):
            context = turn.get("context")
            self._rebuild_system_prompt(self.get_active_tool_names())
            update = self._prepare_prompt_and_tool_loadout(
                context.messages if context is not None else None
            )
            return {
                "context": AgentContext(
                    messages=list(context.messages),
                    tools=list(self.agent.tools),
                )
                if context is not None
                else None,
                "messages": [update] if update else [],
                "model": self.agent.model,
                "thinkingLevel": self.agent.thinking_level,
            }

        self.agent.prepare_next_turn_with_context = prepare_next_turn_with_context

    def _make_ctx(self) -> dict:
        return {
            "cwd": self.cwd,
            "model": self.agent.model,
            "sessionManager": self.session_manager,
            "thinkingLevel": self.agent.thinking_level,
        }

    # -- system prompt

    def _rebuild_system_prompt(self, tool_names: list):
        valid_tool_names = [name for name in tool_names if name in self._tool_registry]
        tool_snippets = {}
        for name in self._tool_registry:
            snippet = self._tool_prompt_snippets.get(name)
            if snippet:
                tool_snippets[name] = snippet
        self._base_system_prompt_options = normalize_build_system_prompt_options(
            {
                "cwd": self.cwd,
                "skills": self.skills,
                "contextFiles": self._context_files,
                "customPrompt": self._custom_system_prompt,
                "appendSystemPrompt": self._append_system_prompt,
                "selectedTools": valid_tool_names,
                "hiddenTools": [],
                "toolSnippets": tool_snippets,
                "toolGuidelines": dict(self._tool_prompt_guidelines),
                "sections": dict(self._extra_prompt_sections),
                "noRolePrompt": self.no_role_prompt,
            }
        )

    def _prepare_prompt_and_tool_loadout(self, messages=None) -> Optional[dict]:
        messages = messages if messages is not None else self.agent.messages
        options = dict(self._base_system_prompt_options or {})
        current = get_current_system_message(messages)
        current_sections = (current.get("sections") if isinstance(current, dict) else getattr(current, "sections", None)) or {}
        sections = diff_system_prompt_sections(current_sections, build_system_prompt_sections(options))
        if sections:
            return {"role": "system", "content": "", "sections": sections, "timestamp": now_ms()}
        return None

    # -- events

    def subscribe(self, listener: Callable):
        with self._listeners_lock:
            self._listeners.append(listener)

        def unsubscribe():
            with self._listeners_lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    def _emit(self, event: dict):
        with self._listeners_lock:
            listeners = list(self._listeners)
        for listener in listeners:
            listener(event)

    def _handle_agent_event(self, event: dict, signal=None):
        self._emit(event)
        if event.get("type") == "message_end":
            message = event.get("message")
            role = message.role if not isinstance(message, dict) else message.get("role")
            if role == "custom":
                self.session_manager.append_custom_message_entry(
                    message.custom_type if not isinstance(message, dict) else message.get("customType"),
                    message.content if not isinstance(message, dict) else message.get("content"),
                    message.display if not isinstance(message, dict) else message.get("display"),
                    message.details if not isinstance(message, dict) else message.get("details"),
                )
            elif role in ("system", "user", "assistant", "toolResult"):
                self.session_manager.append_message(message)
            if role == "assistant":
                self._last_assistant_message = message

    # -- state

    @property
    def state(self):
        return self.agent

    @property
    def messages(self):
        return self.agent.messages

    @property
    def is_streaming(self) -> bool:
        return self.agent.is_streaming

    @property
    def session_file(self):
        return self.session_manager.get_session_file()

    def set_model(self, model, thinking_level: Optional[str] = None):
        self.agent.model = model
        if thinking_level is not None:
            self.set_thinking_level(thinking_level)
        self._rebuild_system_prompt(self.get_active_tool_names())
        if self.extension_host is not None:
            self.extension_host.fire_model_select(model)

    def get_thinking_level(self) -> str:
        return self.agent.thinking_level

    def get_available_thinking_levels(self) -> list:
        """Port of AgentSession.getAvailableThinkingLevels: the model's thinkingLevelMap
        decides which levels exist (null entries unsupported; xhigh/max must be explicit)."""
        from ..ai.models import EXTENDED_THINKING_LEVELS, get_supported_thinking_levels

        model = self.agent.model
        if model is None:
            return list(EXTENDED_THINKING_LEVELS)
        return get_supported_thinking_levels(model)

    def set_thinking_level(self, level: str, persist: bool = False) -> str:
        """Port of AgentSession.setThinkingLevel: clamp to model capabilities and record
        the change in the session only when the effective level differs."""
        from ..ai.models import clamp_thinking_level

        model = self.agent.model
        if model is not None:
            level = clamp_thinking_level(model, level)
        if persist:
            self.settings_manager.set("defaultThinkingLevel", level)
        previous = self.agent.thinking_level
        self.agent.thinking_level = level
        if level != previous:
            self.session_manager.append_thinking_level_change(level)
        return level

    # -- runs

    def prompt(self, text: str, images=None) -> None:
        if self.mcp is not None:
            self.mcp.wait_for_startup()
        pending: list = []
        system_patch = self._prepare_prompt_and_tool_loadout()
        if system_patch:
            pending.append(system_patch)
        if self.extension_host is not None:
            injections, _system_override = self.extension_host.fire_before_agent_start()
            for injection in injections:
                pending.append({
                    "role": "custom",
                    "customType": injection.get("customType", ""),
                    "content": injection.get("content", ""),
                    "display": injection.get("display", False),
                    "details": injection.get("details"),
                    "timestamp": now_ms(),
                })
        user_content = [{"type": "text", "text": text}] if not images else [{"type": "text", "text": text}] + list(images)
        pending.append({"role": "user", "content": user_content, "timestamp": now_ms()})
        self.agent.prompt(pending)

    def compact(self, instructions: Optional[str] = None) -> dict:
        """Port of session.compact(): summarize history, keep the recent tail."""
        from ..ai.estimate import estimate_message_tokens

        sm = self.session_manager
        projection = build_session_projection(sm.get_entries(), sm.get_leaf_id(), sm.by_id)
        projected = projection["entries"]

        boundary_start = 0
        prev_summary = None
        for idx, pe in enumerate(projected):
            if pe["sourceEntry"].get("type") == "compaction" and pe["messages"]:
                prev_summary = pe["sourceEntry"].get("summary")
                boundary_start = idx + 1
                break

        compaction_settings = self.settings_manager.get("compaction") or {}
        keep_recent = int(compaction_settings.get("keepRecentTokens", 20000))
        kept = 0
        cut = None
        for idx in range(len(projected) - 1, boundary_start - 1, -1):
            pe = projected[idx]
            roles = [
                m.get("role") if isinstance(m, dict) else getattr(m, "role", None) for m in pe["messages"]
            ]
            entry_tokens = sum(
                estimate_message_tokens(m) for m, role in zip(pe["messages"], roles) if role != "system"
            )
            if entry_tokens == 0:
                # System-only entries are always kept, never summarized.
                continue
            kept += entry_tokens
            if kept >= keep_recent:
                cut = idx
                break
        if cut is None:
            cut = boundary_start
        messages_to_summarize = [
            m
            for pe in projected[boundary_start:cut]
            for m in pe["messages"]
            if (m.get("role") if isinstance(m, dict) else getattr(m, "role", None)) != "system"
        ]
        if not messages_to_summarize:
            raise ValueError("Nothing to compact (session too small)")

        first_kept = projected[cut]["sourceEntry"]["id"] if cut < len(projected) else None

        def plain_text(message) -> str:
            content = message.get("content") if isinstance(message, dict) else getattr(message, "content", "")
            if isinstance(content, str):
                return content
            parts = []
            for block in content or []:
                btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
                if btype == "text":
                    parts.append(block.get("text", "") if isinstance(block, dict) else getattr(block, "text", ""))
            return "\n".join(parts)

        transcript = []
        for message in messages_to_summarize:
            role = message.get("role") if isinstance(message, dict) else getattr(message, "role", None)
            text = plain_text(message).strip()
            if text:
                transcript.append(f"[{role}] {text}")
        request_lines = [
            "Summarize this conversation so that work can continue without the raw history.",
            "Preserve: goals, decisions, file paths touched, code changes made, errors hit, and user preferences.",
            "Be concise but complete; list concrete artifacts rather than describing them.",
        ]
        if prev_summary:
            request_lines.append("Previous summary (already summarized earlier):")
            request_lines.append(prev_summary)
        if instructions:
            request_lines.append("Additional instructions:")
            request_lines.append(instructions)
        request_lines.append("")
        request_lines.extend(transcript)
        context = {"messages": [{"role": "user", "content": [{"type": "text", "text": "\n".join(request_lines)}]}]}
        model = self.agent.model
        if model is None:
            raise ValueError("No model available for compaction")
        summary_parts = []
        for event in self.model_runtime.stream_simple(model, context, {"onProgress": self.progress}):
            etype = event.get("type")
            if etype == "message_end":
                summary_parts = [plain_text(event.get("message"))]
            elif etype == "text_delta":
                summary_parts.append(event.get("delta", "") or event.get("text", ""))
        summary = "".join(summary_parts).strip()
        if not summary:
            raise ValueError("Compaction produced no summary")

        tokens_before = sum(estimate_message_tokens(m) for m in projection["messages"])
        sm.append_compaction(summary, first_kept, tokens_before)
        refreshed = build_session_projection(sm.get_entries(), sm.get_leaf_id(), sm.by_id)
        self.agent.messages = refreshed["messages"]
        return {"summary": summary, "tokens_before": tokens_before}

    def steer(self, message) -> None:
        self.agent.steer(message)

    def follow_up(self, message) -> None:
        self.agent.follow_up(message)

    def queued_messages(self) -> list:
        """Everything waiting to be delivered, as ("steering" | "follow-up", text)."""
        out = []
        for kind, queue in (("steering", self.agent.steering_queue), ("follow-up", self.agent.follow_up_queue)):
            for message in queue.peek():
                content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
                out.append((kind, content_text(content or [])))
        return out

    def clear_queued_messages(self) -> list:
        """Take everything out of both queues and hand it back for redelivery."""
        queued = self.queued_messages()
        self.agent.clear_all_queues()
        return queued

    def abort(self) -> None:
        self.agent.abort()

    def wait_for_idle(self) -> None:
        self.agent.wait_for_idle()

    def dispose(self) -> None:
        if self.mcp is not None:
            self.mcp.close()


def create_agent_session(
    cwd: str,
    session_manager: SessionManager,
    settings_manager,
    model_runtime,
    model=None,
    thinking_level: Optional[str] = None,
    tool_names: Optional[list] = None,
    agent_dir: Optional[str] = None,
    custom_system_prompt: Optional[str] = None,
    append_system_prompt: Optional[list] = None,
    create_tools=None,
    no_skills: bool = False,
    skill_paths: Optional[list] = None,
    no_mcp: bool = False,
    mcp_notify=None,
    mode: str = "print",
    has_ui: bool = False,
    load_extensions: bool = True,
    no_context_files: bool = False,
    no_builtin_tools: bool = False,
    no_role_prompt: bool = False,
) -> AgentSession:
    """Port of createAgentSession: build the session with model, tools, and persistence metadata."""
    cwd = os.path.realpath(cwd)
    agent_dir = agent_dir if agent_dir is not None else get_agent_dir()

    # Restore model and thinking level from the session, else use the given defaults.
    context = build_session_context(session_manager.get_entries(), session_manager.get_leaf_id(), session_manager.by_id)
    existing_messages = context["messages"]
    has_existing_session = session_manager.get_entry_count() > 0
    has_thinking_entry = any(e.get("type") == "thinking_level_change" for e in session_manager.get_entries())

    if model is None and context["model"]:
        model = model_runtime.get_model(context["model"]["provider"], context["model"]["modelId"])
    if thinking_level is None:
        if has_thinking_entry:
            thinking_level = context["thinkingLevel"]
        else:
            # Like sdk.ts: the settings defaultThinkingLevel wins over the hard default.
            thinking_level = settings_manager.get("defaultThinkingLevel") or DEFAULT_THINKING_LEVEL
    # Clamp to model capabilities, like createAgentSession in sdk.ts: a level the model's
    # thinkingLevelMap doesn't support becomes the nearest supported one ("off" without a model).
    from ..ai.models import clamp_thinking_level

    thinking_level = clamp_thinking_level(model, thinking_level) if model else "off"

    agent = Agent(
        stream_fn=lambda model_arg, context_arg, options: model_runtime.stream_simple(model_arg, context_arg, options),
        initial_state={
            "systemPrompt": "",
            "model": model,
            "thinkingLevel": thinking_level,
            "tools": [],
            "messages": existing_messages,
        },
        convert_to_llm=convert_to_llm,
        session_id=session_manager.get_session_id(),
    )
    from .skills import load_skills

    if no_skills:
        skills = []
    else:
        from .trust_manager import is_project_trusted

        skills = load_skills(
            cwd, agent_dir=agent_dir, skill_paths=skill_paths, trusted=is_project_trusted(cwd)
        ).skills
    session = AgentSession(
        agent=agent,
        session_manager=session_manager,
        settings_manager=settings_manager,
        cwd=cwd,
        model_runtime=model_runtime,
        agent_dir=agent_dir,
        custom_system_prompt=custom_system_prompt,
        append_system_prompt=append_system_prompt,
        skills=skills,
        no_context_files=no_context_files,
        no_role_prompt=no_role_prompt,
    )
    session.load_extensions = load_extensions
    # Register tools.
    if create_tools is None:
        from .tools import create_coding_tools

        tools = create_coding_tools(cwd)
        snippets = {
            "read": ("Read file contents", ["Use read to examine files instead of cat or sed."]),
            "bash": ("Execute bash commands (ls, grep, find, etc.)", ["You can inspect TAU_* environment variables for current model and session details."]),
            "edit": (
                "Make precise file edits with exact text replacement, including multiple disjoint edits in one call",
                [
                    "Use edit for targeted changes. Batch changes to one file in a single call.",
                    "Each edits[].oldText must exactly and uniquely match the original file. Keep matches short and non-overlapping; merge nearby changes without including large unchanged regions.",
                ],
            ),
            "write": ("Create or overwrite files", ["Use write only for new files or complete rewrites."]),
        }
        for tool in tools:
            snippet, guidelines = snippets.get(tool.name, (None, None))
            session.register_tool(tool, snippet, guidelines)
    else:
        for tool in create_tools(cwd):
            session.register_tool(tool)

    # Persist initial model/thinking metadata like the original.
    if has_existing_session:
        if not has_thinking_entry:
            session_manager.append_thinking_level_change(thinking_level)
    else:
        if model:
            session_manager.append_model_change(model.provider, model.id)
        session_manager.append_thinking_level_change(thinking_level)

    default_tools = [] if no_builtin_tools else ["read", "bash", "edit", "write"]
    session.set_active_tools_by_name(tool_names if tool_names is not None else default_tools)


    # Extensions: discover packages/dirs, register their tools and commands.
    if load_extensions:
        from ..extensions.host import ExtensionHost
        from ..extensions.loader import discover_extension_paths, load_extensions

        extension_paths = discover_extension_paths(settings_manager, cwd, agent_dir)
        if extension_paths:
            host = ExtensionHost(
                session,
                settings_manager,
                model_runtime,
                cwd=cwd,
                agent_dir=agent_dir,
                mode=mode,
                has_ui=has_ui,
            )
            load_extensions(extension_paths, host)

    # MCP servers connect in the background; their tools join the active set as they register.
    if not no_mcp:
        from .mcp_integration import McpManager
        from .trust_manager import is_project_trusted

        # Like the node build, direct MCP tools activate on registration even when --tools
        # restricts the built-ins; only an empty explicit list (--no-tools) keeps them out.
        allow_tools = tool_names is None or bool(tool_names)
        session.mcp = McpManager(
            session,
            agent_dir=agent_dir,
            cwd=cwd,
            project_trusted=is_project_trusted(cwd),
            allow_tools=allow_tools,
            notify=mcp_notify,
        )
    if session.extension_host is not None:
        session.extension_host.fire_session_start(reason="startup")
    return session