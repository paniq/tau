"""Port of tau-agent-core/src/types.ts and agent-loop.ts (thread-based)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..ai.event_stream import AbortError, AbortSignal
from ..ai.transcript import get_current_tools, get_tool_state_changes, to_tool_declaration
from ..ai.types import AssistantMessage, TextContent, ToolResultMessage, now_ms


@dataclass
class AgentToolResult:
    content: list = field(default_factory=list)  # TextContent | ImageContent
    details: Any = None
    structured_content: Any = None
    usage: Any = None
    is_error: Optional[bool] = None
    terminate: Optional[bool] = None

    def to_dict(self) -> dict:
        d = {
            "content": [c.to_dict() if hasattr(c, "to_dict") else c for c in self.content],
            "details": self.details,
        }
        if self.structured_content is not None:
            d["structuredContent"] = self.structured_content
        if self.usage is not None:
            d["usage"] = self.usage.to_dict() if hasattr(self.usage, "to_dict") else self.usage
        if self.is_error is not None:
            d["isError"] = self.is_error
        if self.terminate is not None:
            d["terminate"] = self.terminate
        return d


@dataclass
class AgentTool:
    name: str
    description: str
    parameters: dict
    label: str = ""
    execute: Callable = None  # (tool_call_id, params, signal, on_update) -> AgentToolResult | raises
    prepare_arguments: Optional[Callable] = None
    output_schema: Optional[dict] = None
    replay: Optional[str] = None  # "never" | "safe"
    execution_mode: Optional[str] = None  # "sequential" | "parallel"

    def to_declaration(self) -> dict:
        return to_tool_declaration(self)


@dataclass
class AgentContext:
    messages: list = field(default_factory=list)
    tools: Optional[list] = None


def _create_error_tool_result(message: str) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=message)], details={})


class AgentLoopConfig:
    def __init__(
        self,
        model,
        convert_to_llm,
        reasoning: Optional[str] = None,
        session_id: Optional[str] = None,
        tool_execution: str = "parallel",
        get_api_key=None,
        transform_context=None,
        get_steering_messages=None,
        get_follow_up_messages=None,
        before_tool_call=None,
        after_tool_call=None,
        finish_turn=None,
        prepare_request=None,
        prepare_next_turn=None,
        stream_options: Optional[dict] = None,
    ):
        self.model = model
        self.convert_to_llm = convert_to_llm
        self.reasoning = reasoning
        self.session_id = session_id
        self.tool_execution = tool_execution
        self.get_api_key = get_api_key
        self.transform_context = transform_context
        self.get_steering_messages = get_steering_messages
        self.get_follow_up_messages = get_follow_up_messages
        self.before_tool_call = before_tool_call
        self.after_tool_call = after_tool_call
        self.finish_turn = finish_turn
        self.prepare_request = prepare_request
        self.prepare_next_turn = prepare_next_turn
        self.stream_options = stream_options or {}
        self.identity = None
        self.max_retry_delay_ms = None
        self.thinking_budgets = None
        self.transport = None


DEFAULT_AGENT_IDENTITY = {"attribution": {"name": "tau", "url": "https://tau.dev", "categories": ["cli-agent"]}}


def _declare_tool_changes(context: AgentContext, pending_messages: list) -> list:
    """Port of declareToolChanges: announce tool loadout deltas as system messages."""
    system_index = -1
    for i in range(len(pending_messages) - 1, -1, -1):
        msg = pending_messages[i]
        role = msg.role if not isinstance(msg, dict) else msg.get("role")
        if role == "system":
            system_index = i
            break
    pending = pending_messages[system_index] if system_index >= 0 else None

    def _tools_of(message):
        if message is None:
            return None
        return message.tools_added if not isinstance(message, dict) else message.get("toolsAdded")

    def _msg_without_tools(message):
        if isinstance(message, dict):
            copy = dict(message)
            copy.pop("toolsAdded", None)
            copy.pop("toolsRemoved", None)
            return copy
        return message

    baseline = (
        [_msg_without_tools(m) if i == system_index else m for i, m in enumerate(pending_messages)]
        if pending is not None
        else pending_messages
    )

    declared = get_current_tools([*context.messages, *baseline])
    current = [(t.to_declaration() if isinstance(t, AgentTool) else to_tool_declaration(t)) for t in (context.tools or [])]
    changes = get_tool_state_changes(declared, current)
    unchanged = len(changes["toolsAdded"]) == 0 and len(changes["toolsRemoved"]) == 0

    def _with_tool_changes(message, tools_added, tools_removed):
        copy = _msg_without_tools(message)
        if tools_added:
            copy["toolsAdded"] = tools_added
        if tools_removed:
            copy["toolsRemoved"] = tools_removed
        return copy

    if pending is not None:
        has_pending_changes = bool(_tools_of(pending)) or bool(
            (pending.tools_removed if not isinstance(pending, dict) else pending.get("toolsRemoved"))
        )
        if unchanged and not has_pending_changes:
            return pending_messages
        return [
            _with_tool_changes(m, changes["toolsAdded"], changes["toolsRemoved"]) if i == system_index else m
            for i, m in enumerate(baseline)
        ]
    if unchanged:
        return pending_messages
    update = _with_tool_changes({"role": "system", "content": "", "timestamp": now_ms()}, changes["toolsAdded"], changes["toolsRemoved"])
    insert_index = next((i for i, m in enumerate(pending_messages) if (m.role if not isinstance(m, dict) else m.get("role")) != "system"), -1)
    index = insert_index if insert_index != -1 else len(pending_messages)
    return [*pending_messages[:index], update, *pending_messages[index:]]


def run_agent_loop(prompts: list, context: AgentContext, config: AgentLoopConfig, emit: Callable, signal, stream_fn) -> list:
    """Port of runAgentLoop. Returns the new messages. Runs synchronously on this thread."""
    initial_messages = _declare_tool_changes(context, prompts)
    new_messages = list(initial_messages)
    current_context = AgentContext(messages=[*context.messages, *initial_messages], tools=context.tools)

    emit({"type": "agent_start"})
    emit({"type": "turn_start"})
    for message in initial_messages:
        emit({"type": "message_start", "message": message})
        emit({"type": "message_end", "message": message})

    _run_loop(current_context, new_messages, config, signal, emit, stream_fn)
    return new_messages


def run_agent_loop_continue(context: AgentContext, config: AgentLoopConfig, emit: Callable, signal, stream_fn) -> list:
    """Port of runAgentLoopContinue."""
    if not context.messages:
        raise ValueError("Cannot continue: no messages in context")
    last = context.messages[-1]
    if (last.role if not isinstance(last, dict) else last.get("role")) == "assistant":
        raise ValueError("Cannot continue from message role: assistant")
    new_messages: list = []
    current_context = AgentContext(messages=list(context.messages), tools=context.tools)
    emit({"type": "agent_start"})
    emit({"type": "turn_start"})
    _run_loop(current_context, new_messages, config, signal, emit, stream_fn)
    return new_messages


def _run_loop(initial_context: AgentContext, new_messages: list, initial_config: AgentLoopConfig, signal, emit, stream_function) -> None:
    current_context = initial_context
    config = initial_config
    last_completed_turn = None
    explicit_continuation = False
    pending_messages = (config.get_steering_messages() if config.get_steering_messages else None) or []

    while True:
        has_more_tool_calls = True
        while has_more_tool_calls or len(pending_messages) > 0:
            prepared_messages: list = []
            if last_completed_turn is not None:
                next_turn_snapshot = config.prepare_next_turn(last_completed_turn) if config.prepare_next_turn else None
                if next_turn_snapshot:
                    if next_turn_snapshot.get("context") is not None:
                        current_context = next_turn_snapshot["context"]
                    prepared_messages = next_turn_snapshot.get("messages") or []
                    if next_turn_snapshot.get("model") is not None:
                        config.model = next_turn_snapshot["model"]
                    if next_turn_snapshot.get("thinkingLevel") is not None:
                        level = next_turn_snapshot["thinkingLevel"]
                        config.reasoning = None if level == "off" else level
                if not pending_messages and config.get_steering_messages:
                    pending_messages = config.get_steering_messages() or []
                emit({"type": "turn_start"})

            for message in _declare_tool_changes(current_context, [*prepared_messages, *pending_messages]):
                emit({"type": "message_start", "message": message})
                emit({"type": "message_end", "message": message})
                current_context.messages.append(message)
                new_messages.append(message)
            pending_messages = []

            if config.prepare_request:
                request_update = config.prepare_request(
                    {
                        "context": current_context,
                        "model": config.model,
                        "thinkingLevel": config.reasoning or "off",
                    },
                    signal,
                )
                if request_update:
                    if request_update.get("context") is not None:
                        current_context = request_update["context"]
                    if request_update.get("model") is not None:
                        config.model = request_update["model"]
                    if request_update.get("thinkingLevel") is not None:
                        level = request_update["thinkingLevel"]
                        config.reasoning = None if level == "off" else level

            message = _stream_assistant_response(current_context, config, signal, emit, stream_function)
            new_messages.append(message)

            if message.stop_reason in ("error", "aborted"):
                last_completed_turn = {
                    "message": message,
                    "toolResults": [],
                    "context": current_context,
                    "newMessages": new_messages,
                }
                if config.finish_turn:
                    config.finish_turn(last_completed_turn, signal)
                emit({"type": "turn_end", "message": message, "toolResults": []})
                emit({"type": "agent_end", "messages": new_messages})
                return

            tool_calls = [c for c in message.content if (c.type if not isinstance(c, dict) else c.get("type")) == "toolCall"]
            tool_results: list = []
            has_more_tool_calls = False
            if tool_calls:
                if message.stop_reason == "length":
                    executed = _fail_tool_calls_from_truncated_message(tool_calls, emit)
                else:
                    executed = _execute_tool_calls(current_context, message, config, signal, emit)
                tool_results.extend(executed["messages"])
                has_more_tool_calls = not executed["terminate"]
                for result in tool_results:
                    current_context.messages.append(result)
                    new_messages.append(result)

            last_completed_turn = {
                "message": message,
                "toolResults": tool_results,
                "context": current_context,
                "newMessages": new_messages,
            }
            decision = config.finish_turn(last_completed_turn, signal) if config.finish_turn else None
            emit({"type": "turn_end", "message": message, "toolResults": tool_results})

            if decision and decision.get("action") == "end":
                emit({"type": "agent_end", "messages": new_messages})
                return

            explicit_continuation = bool(decision and decision.get("action") == "continue")
            pending_messages = (config.get_steering_messages() if config.get_steering_messages else None) or []
            if has_more_tool_calls or len(pending_messages) > 0:
                explicit_continuation = False

        follow_up_messages = (config.get_follow_up_messages() if config.get_follow_up_messages else None) or []
        if follow_up_messages:
            explicit_continuation = False
            pending_messages = follow_up_messages
            continue

        if explicit_continuation:
            explicit_continuation = False
            continue
        break

    emit({"type": "agent_end", "messages": new_messages})


def _stream_assistant_response(context: AgentContext, config: AgentLoopConfig, signal, emit, stream_function) -> AssistantMessage:
    messages = context.messages
    if config.transform_context:
        messages = config.transform_context(messages, signal)

    llm_messages = config.convert_to_llm(messages)
    from ..ai.transcript import normalize_context

    llm_context = normalize_context({"messages": llm_messages})

    resolved_api_key = None
    if config.get_api_key:
        resolved_api_key = config.get_api_key(config.model.provider)
    resolved_api_key = resolved_api_key or config.stream_options.get("apiKey")

    from ..ai.identity import merge_client_identity

    options = dict(config.stream_options)
    options.update(
        {
            "apiKey": resolved_api_key,
            "identity": merge_client_identity(DEFAULT_AGENT_IDENTITY, config.identity),
            "signal": signal,
            "sessionId": config.session_id,
            "reasoning": config.reasoning,
            "thinkingBudgets": config.thinking_budgets,
            "maxRetryDelayMs": config.max_retry_delay_ms,
        }
    )
    options = {k: v for k, v in options.items() if v is not None}

    response = stream_function(config.model, llm_context, options)
    requested_thinking_level = config.reasoning or "off"

    def final_result():
        message = response.result()
        message.thinking_level = requested_thinking_level
        return message

    partial_message = None
    added_partial = False

    for event in response:
        etype = event["type"]
        if etype == "start":
            partial_message = event["partial"]
            context.messages.append(partial_message)
            added_partial = True
            emit({"type": "message_start", "message": partial_message})
        elif etype in ("text_start", "text_delta", "text_end", "thinking_start", "thinking_delta", "thinking_end", "toolcall_start", "toolcall_delta", "toolcall_end"):
            if partial_message is not None:
                partial_message = event["partial"]
                context.messages[-1] = partial_message
                emit({"type": "message_update", "assistantMessageEvent": event, "message": partial_message})
        elif etype in ("done", "error"):
            final_message = final_result()
            if added_partial:
                context.messages[-1] = final_message
            else:
                context.messages.append(final_message)
                emit({"type": "message_start", "message": final_message})
            emit({"type": "message_end", "message": final_message})
            return final_message

    final_message = final_result()
    if added_partial:
        context.messages[-1] = final_message
    else:
        context.messages.append(final_message)
        emit({"type": "message_start", "message": final_message})
    emit({"type": "message_end", "message": final_message})
    return final_message


def _fail_tool_calls_from_truncated_message(tool_calls: list, emit) -> dict:
    messages = []
    for tool_call in tool_calls:
        emit({"type": "tool_execution_start", "toolCallId": tool_call.id, "toolName": tool_call.name, "args": tool_call.arguments})
        finalized = {
            "toolCall": tool_call,
            "result": _create_error_tool_result(
                f'Tool call "{tool_call.name}" was not executed: the response hit the output token limit, so its arguments may be truncated. Re-issue the tool call with complete arguments.'
            ),
            "isError": True,
        }
        _emit_tool_execution_end(finalized, emit)
        tool_result_message = _create_tool_result_message(finalized)
        _emit_tool_result_message(tool_result_message, emit)
        messages.append(tool_result_message)
    return {"messages": messages, "terminate": False}


def _execute_tool_calls(current_context: AgentContext, assistant_message: AssistantMessage, config: AgentLoopConfig, signal, emit) -> dict:
    tool_calls = [c for c in assistant_message.content if (c.type if not isinstance(c, dict) else c.get("type")) == "toolCall"]
    tools = current_context.tools or []

    def _execution_mode(tool_call):
        for t in tools:
            if t.name == tool_call.name:
                return getattr(t, "execution_mode", None)
        return None

    has_sequential = any(_execution_mode(tc) == "sequential" for tc in tool_calls)
    if config.tool_execution == "sequential" or has_sequential:
        return _execute_tool_calls_sequential(current_context, assistant_message, tool_calls, config, signal, emit)
    return _execute_tool_calls_parallel(current_context, assistant_message, tool_calls, config, signal, emit)


def _execute_tool_calls_sequential(current_context, assistant_message, tool_calls, config, signal, emit) -> dict:
    finalized_calls = []
    messages = []
    for tool_call in tool_calls:
        emit({"type": "tool_execution_start", "toolCallId": tool_call.id, "toolName": tool_call.name, "args": tool_call.arguments})
        preparation = _prepare_tool_call(current_context, assistant_message, tool_call, config, signal)
        if preparation["kind"] == "immediate":
            finalized = {"toolCall": tool_call, "result": preparation["result"], "isError": preparation["isError"]}
        else:
            executed = _execute_prepared_tool_call(preparation, signal, _tool_update_sink(tool_call, emit))
            finalized = _finalize_executed_tool_call(current_context, assistant_message, preparation, executed, config, signal)
        _emit_tool_execution_end(finalized, emit)
        tool_result_message = _create_tool_result_message(finalized)
        _emit_tool_result_message(tool_result_message, emit)
        finalized_calls.append(finalized)
        messages.append(tool_result_message)
    return {"messages": messages, "terminate": _should_terminate_tool_batch(finalized_calls)}


def _execute_tool_calls_parallel(current_context, assistant_message, tool_calls, config, signal, emit) -> dict:
    entries = []
    lock = threading.Lock()

    for tool_call in tool_calls:
        emit({"type": "tool_execution_start", "toolCallId": tool_call.id, "toolName": tool_call.name, "args": tool_call.arguments})
        preparation = _prepare_tool_call(current_context, assistant_message, tool_call, config, signal)
        if preparation["kind"] == "immediate":
            finalized = {"toolCall": tool_call, "result": preparation["result"], "isError": preparation["isError"]}
            _emit_tool_execution_end(finalized, emit)
            entries.append(("done", finalized))
            continue

        def run_task(tool_call=tool_call, preparation=preparation):
            if signal is not None and signal.aborted:
                finalized = {"toolCall": tool_call, "result": _create_error_tool_result("Operation aborted"), "isError": True}
                _emit_tool_execution_end(finalized, emit)
                return finalized
            executed = _execute_prepared_tool_call(preparation, signal, _tool_update_sink(tool_call, emit))
            finalized = _finalize_executed_tool_call(current_context, assistant_message, preparation, executed, config, signal)
            _emit_tool_execution_end(finalized, emit)
            return finalized

        entries.append(("task", run_task))

    ordered_finalized = []
    tasks = [(i, entry[1]) for i, entry in enumerate(entries) if entry[0] == "task"]
    results_by_index = {}
    if tasks:
        with __import__("concurrent.futures", fromlist=["ThreadPoolExecutor"]).ThreadPoolExecutor(max_workers=min(len(tasks), 8)) as executor:
            futures = {executor.submit(fn): i for i, fn in tasks}
            for future, i in futures.items():
                results_by_index[i] = future.result()

    for i, entry in enumerate(entries):
        if entry[0] == "done":
            ordered_finalized.append(entry[1])
        else:
            ordered_finalized.append(results_by_index[i])

    messages = []
    for finalized in ordered_finalized:
        tool_result_message = _create_tool_result_message(finalized)
        _emit_tool_result_message(tool_result_message, emit)
        messages.append(tool_result_message)
    return {"messages": messages, "terminate": _should_terminate_tool_batch(ordered_finalized)}


def _should_terminate_tool_batch(finalized_calls) -> bool:
    return len(finalized_calls) > 0 and all(f["result"].terminate is True for f in finalized_calls)


def _tc_arguments(tool_call):
    return tool_call["arguments"] if isinstance(tool_call, dict) else tool_call.arguments


def _prepare_tool_call_arguments(tool: AgentTool, tool_call):
    if not tool.prepare_arguments:
        return tool_call
    current_args = _tc_arguments(tool_call)
    prepared = tool.prepare_arguments(current_args)
    if prepared is current_args:
        return tool_call
    if isinstance(tool_call, dict):
        copy = dict(tool_call)
    else:
        copy = dict(tool_call.__dict__)
    copy["arguments"] = prepared
    return copy


def _prepare_tool_call(current_context, assistant_message, tool_call, config, signal, tools=None):
    tools = tools if tools is not None else (current_context.tools or [])
    if signal is not None and signal.aborted:
        return {"kind": "immediate", "result": _create_error_tool_result("Operation aborted"), "isError": True}
    tc_name = tool_call["name"] if isinstance(tool_call, dict) else tool_call.name
    tool = next((t for t in tools if t.name == tc_name), None)
    if tool is None:
        return {"kind": "immediate", "result": _create_error_tool_result(f"Tool {tc_name} not found"), "isError": True}
    try:
        prepared_tool_call = _prepare_tool_call_arguments(tool, tool_call)
        from ..ai.validation import validate_tool_arguments

        prepared_args = (
            prepared_tool_call["arguments"]
            if isinstance(prepared_tool_call, dict)
            else prepared_tool_call.arguments
        )
        prepared_error = (
            prepared_tool_call.get("argumentsError")
            if isinstance(prepared_tool_call, dict)
            else getattr(prepared_tool_call, "arguments_error", None)
        )
        validated_args = validate_tool_arguments(
            {"name": tool.name, "parameters": tool.parameters},
            {"arguments": prepared_args, "argumentsError": prepared_error},
        )
        if config.before_tool_call:
            before_result = config.before_tool_call(
                {
                    "assistantMessage": assistant_message,
                    "toolCall": tool_call,
                    "args": validated_args,
                    "context": current_context,
                },
                signal,
            )
            if signal is not None and signal.aborted:
                return {"kind": "immediate", "result": _create_error_tool_result("Operation aborted"), "isError": True}
            if before_result and before_result.get("block"):
                result = _create_error_tool_result(before_result.get("reason") or "Tool execution was blocked")
                if before_result.get("terminate") is True:
                    result.terminate = True
                return {"kind": "immediate", "result": result, "isError": True}
        return {"kind": "prepared", "toolCall": tool_call, "tool": tool, "args": validated_args}
    except Exception as error:
        return {"kind": "immediate", "result": _create_error_tool_result(str(error)), "isError": True}


def _tool_update_sink(tool_call, emit):
    def sink(partial_result):
        emit(
            {
                "type": "tool_execution_update",
                "toolCallId": tool_call.id,
                "toolName": tool_call.name,
                "args": tool_call.arguments,
                "partialResult": partial_result,
            }
        )

    return sink


def _execute_prepared_tool_call(prepared: dict, signal, on_update) -> dict:
    started_at = time.monotonic()

    def elapsed():
        return round((time.monotonic() - started_at) * 1000)

    try:
        result = prepared["tool"].execute(prepared["toolCall"].id, prepared["args"], signal, on_update)
        duration_ms = elapsed()
        return {"result": result, "isError": result.is_error is True, "durationMs": duration_ms}
    except Exception as error:
        duration_ms = elapsed()
        return {"result": _create_error_tool_result(str(error)), "isError": True, "durationMs": duration_ms}


def _finalize_executed_tool_call(current_context, assistant_message, prepared: dict, executed: dict, config, signal) -> dict:
    result = executed["result"]
    is_error = executed["isError"]

    if config.after_tool_call:
        try:
            after_result = config.after_tool_call(
                {
                    "assistantMessage": assistant_message,
                    "toolCall": prepared["toolCall"],
                    "args": prepared["args"],
                    "result": result,
                    "isError": is_error,
                    "context": current_context,
                },
                signal,
            )
            if after_result:
                if "content" in after_result:
                    result.content = after_result["content"]
                if "details" in after_result:
                    result.details = after_result["details"]
                if "usage" in after_result:
                    result.usage = after_result["usage"]
                if "terminate" in after_result:
                    result.terminate = after_result["terminate"]
                if "structuredContent" in after_result:
                    result.structured_content = after_result["structuredContent"]
                elif "content" in after_result:
                    result.structured_content = None
                if "isError" in after_result:
                    is_error = after_result["isError"]
        except Exception as error:
            result = _create_error_tool_result(str(error))
            is_error = True

    return {"toolCall": prepared["toolCall"], "result": result, "isError": is_error, "durationMs": executed["durationMs"]}


def _emit_tool_execution_end(finalized: dict, emit) -> None:
    event = {
        "type": "tool_execution_end",
        "toolCallId": finalized["toolCall"].id,
        "toolName": finalized["toolCall"].name,
        "result": finalized["result"],
        "isError": finalized["isError"],
    }
    if finalized.get("durationMs") is not None:
        event["durationMs"] = finalized["durationMs"]
    emit(event)


def _create_tool_result_message(finalized: dict) -> ToolResultMessage:
    result = finalized["result"]
    return ToolResultMessage(
        tool_call_id=finalized["toolCall"].id,
        tool_name=finalized["toolCall"].name,
        content=result.content if result.content is not None else [],
        details=result.details,
        usage=result.usage,
        is_error=finalized["isError"],
        duration_ms=finalized.get("durationMs"),
        timestamp=now_ms(),
    )


def _emit_tool_result_message(tool_result_message: ToolResultMessage, emit) -> None:
    emit({"type": "message_start", "message": tool_result_message})
    emit({"type": "message_end", "message": tool_result_message})