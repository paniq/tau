"""Port of tau-agent-core/src/agent.ts: the stateful Agent wrapper."""

from __future__ import annotations

import threading
from typing import Callable, Optional

from ..ai.event_stream import AbortSignal
from ..ai.transcript import create_initial_system_message, get_current_system_message, get_current_system_prompt, to_tool_declaration
from ..ai.types import ImageContent, TextContent, now_ms
from .agent_loop import AgentContext, AgentLoopConfig, run_agent_loop, run_agent_loop_continue

EMPTY_USAGE = {
    "input": 0,
    "output": 0,
    "cacheRead": 0,
    "cacheWrite": 0,
    "totalTokens": 0,
    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
}

DEFAULT_MODEL = {
    "id": "unknown",
    "name": "unknown",
    "api": "unknown",
    "provider": "unknown",
    "baseUrl": "",
    "reasoning": False,
    "input": [],
    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    "contextWindow": 0,
    "maxTokens": 0,
}


class _PendingMessageQueue:
    def __init__(self, mode: str):
        self.messages: list = []
        self.mode = mode

    def enqueue(self, message) -> None:
        self.messages.append(message)

    def has_items(self) -> bool:
        return len(self.messages) > 0

    def peek(self) -> list:
        if self.mode == "all":
            return list(self.messages)
        return [self.messages[0]] if self.messages else []

    def drain(self) -> list:
        drained = self.peek()
        self.messages = self.messages[len(drained):]
        return drained

    def clear(self) -> None:
        self.messages = []


def _default_convert_to_llm(messages):
    return [
        m for m in messages
        if (m.role if not isinstance(m, dict) else m.get("role")) in ("system", "user", "assistant", "toolResult")
    ]


class Agent:
    """Stateful wrapper around the agent loop; owns transcript, queues, listeners."""

    def __init__(
        self,
        stream_fn: Callable,
        initial_state: Optional[dict] = None,
        convert_to_llm: Optional[Callable] = None,
        transform_context: Optional[Callable] = None,
        get_api_key: Optional[Callable] = None,
        before_tool_call: Optional[Callable] = None,
        after_tool_call: Optional[Callable] = None,
        finish_turn: Optional[Callable] = None,
        prepare_request: Optional[Callable] = None,
        prepare_next_turn: Optional[Callable] = None,
        prepare_next_turn_with_context: Optional[Callable] = None,
        steering_mode: str = "one-at-a-time",
        follow_up_mode: str = "one-at-a-time",
        session_id: Optional[str] = None,
        thinking_budgets: Optional[dict] = None,
        max_retry_delay_ms=None,
        tool_execution: str = "parallel",
        identity: Optional[dict] = None,
        stream_options: Optional[dict] = None,
    ):
        initial_state = initial_state or {}
        self._tools = list(initial_state.get("tools") or [])
        self._messages = list(initial_state.get("messages") or [])
        initial_message = create_initial_system_message(
            initial_state.get("systemPrompt"),
            [to_tool_declaration(t) for t in self._tools],
        )
        first_role = self._messages[0].role if self._messages and not isinstance(self._messages[0], dict) else (
            self._messages[0].get("role") if self._messages else None
        )
        if first_role != "system" and initial_message is not None:
            self._messages.insert(0, initial_message)

        self.model = initial_state.get("model") or DEFAULT_MODEL
        self.thinking_level = initial_state.get("thinkingLevel") or "off"
        self.is_streaming = False
        self.streaming_message = None
        self.pending_tool_calls: set = set()
        self.error_message: Optional[str] = None

        self.convert_to_llm = convert_to_llm or _default_convert_to_llm
        self.transform_context = transform_context
        self.stream_function = stream_fn
        self.get_api_key = get_api_key
        self.before_tool_call = before_tool_call
        self.after_tool_call = after_tool_call
        self.finish_turn = finish_turn
        self.prepare_request = prepare_request
        self.prepare_next_turn = prepare_next_turn
        self.prepare_next_turn_with_context = prepare_next_turn_with_context
        self.steering_queue = _PendingMessageQueue(steering_mode)
        self.follow_up_queue = _PendingMessageQueue(follow_up_mode)
        self.session_id = session_id
        self.thinking_budgets = thinking_budgets
        self.max_retry_delay_ms = max_retry_delay_ms
        self.tool_execution = tool_execution
        self.identity = identity
        self.stream_options = stream_options or {}

        self._listeners: list = []
        self._listeners_lock = threading.Lock()
        self._active_run = None
        self._run_lock = threading.Lock()

    # -- state accessors

    @property
    def system_prompt(self) -> str:
        return get_current_system_prompt(self._messages)

    @property
    def tools(self):
        return self._tools

    @tools.setter
    def tools(self, value):
        self._tools = list(value)

    @property
    def messages(self):
        return self._messages

    @messages.setter
    def messages(self, value):
        self._messages = list(value)

    # -- listeners

    def subscribe(self, listener: Callable):
        with self._listeners_lock:
            self._listeners.append(listener)

        def unsubscribe():
            with self._listeners_lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    # -- queues

    def steer(self, message) -> None:
        self.steering_queue.enqueue(message)

    def follow_up(self, message) -> None:
        self.follow_up_queue.enqueue(message)

    def clear_steering_queue(self) -> None:
        self.steering_queue.clear()

    def clear_follow_up_queue(self) -> None:
        self.follow_up_queue.clear()

    def clear_all_queues(self) -> None:
        self.clear_steering_queue()
        self.clear_follow_up_queue()

    def has_queued_messages(self) -> bool:
        return self.steering_queue.has_items() or self.follow_up_queue.has_items()

    def peek_queued_messages(self) -> list:
        steering = self.steering_queue.peek()
        return steering if steering else self.follow_up_queue.peek()

    @property
    def signal(self):
        return self._active_run["signal"] if self._active_run else None

    def abort(self) -> None:
        if self._active_run:
            self._active_run["signal"].abort()

    def wait_for_idle(self) -> None:
        run = self._active_run
        if run:
            run["done"].wait()

    def reset(self) -> None:
        if self._active_run:
            raise RuntimeError("Agent is already processing. Wait for completion before resetting.")
        baseline = get_current_system_message(self._messages)
        self._messages = [baseline] if baseline else []
        self.is_streaming = False
        self.streaming_message = None
        self.pending_tool_calls = set()
        self.error_message = None
        self.clear_follow_up_queue()
        self.clear_steering_queue()

    # -- runs

    def prompt(self, input, images=None) -> None:
        """Start a new prompt; blocks until the run finishes."""
        if self._active_run:
            raise RuntimeError(
                "Agent is already processing a prompt. Use steer() or followUp() to queue messages, or wait for completion."
            )
        messages = self._normalize_prompt_input(input, images)
        self._run_prompt_messages(messages)

    def continue_(self) -> None:
        """Continue from the current transcript; blocks until the run finishes."""
        if self._active_run:
            raise RuntimeError("Agent is already processing. Wait for completion before continuing.")
        if not self._messages or all(
            (m.role if not isinstance(m, dict) else m.get("role")) == "system" for m in self._messages
        ):
            raise ValueError("No messages to continue from")
        last = self._messages[-1]
        last_role = last.role if not isinstance(last, dict) else last.get("role")
        if last_role == "assistant":
            queued_steering = self.steering_queue.drain()
            if queued_steering:
                self._run_prompt_messages(queued_steering, skip_initial_steering_poll=True)
                return
            queued_follow_ups = self.follow_up_queue.drain()
            if queued_follow_ups:
                self._run_prompt_messages(queued_follow_ups)
                return
            raise ValueError("Cannot continue from message role: assistant")
        self._run_continuation()

    def _normalize_prompt_input(self, input, images=None) -> list:
        if isinstance(input, list):
            return input
        if not isinstance(input, str):
            return [input]
        content = [TextContent(text=input)]
        if images:
            content.extend(images)
        return [{"role": "user", "content": content, "timestamp": now_ms()}]

    def _create_context_snapshot(self) -> AgentContext:
        return AgentContext(messages=list(self._messages), tools=list(self._tools))

    def _create_loop_config(self, skip_initial_steering_poll: bool = False) -> AgentLoopConfig:
        state = {"skip": skip_initial_steering_poll}

        def get_steering_messages():
            if state["skip"]:
                state["skip"] = False
                return []
            return self.steering_queue.drain()

        def prepare_next_turn(context):
            if self.prepare_next_turn_with_context:
                return self.prepare_next_turn_with_context(context, self.signal)
            return self.prepare_next_turn(self.signal) if self.prepare_next_turn else None

        config = AgentLoopConfig(
            model=self.model,
            convert_to_llm=self.convert_to_llm,
            reasoning=None if self.thinking_level == "off" else self.thinking_level,
            session_id=self.session_id,
            tool_execution=self.tool_execution,
            get_api_key=self.get_api_key,
            transform_context=self.transform_context,
            get_steering_messages=get_steering_messages,
            get_follow_up_messages=self.follow_up_queue.drain,
            before_tool_call=self.before_tool_call,
            after_tool_call=self.after_tool_call,
            finish_turn=self.finish_turn,
            prepare_request=self.prepare_request,
            prepare_next_turn=prepare_next_turn if (self.prepare_next_turn_with_context or self.prepare_next_turn) else None,
            stream_options=dict(self.stream_options),
        )
        config.identity = self.identity
        config.max_retry_delay_ms = self.max_retry_delay_ms
        config.thinking_budgets = self.thinking_budgets
        return config

    def _run_prompt_messages(self, messages: list, skip_initial_steering_poll: bool = False) -> None:
        self._run_with_lifecycle(
            lambda signal: run_agent_loop(
                messages,
                self._create_context_snapshot(),
                self._create_loop_config(skip_initial_steering_poll),
                lambda event: self._process_events(event),
                signal,
                self.stream_function,
            )
        )

    def _run_continuation(self) -> None:
        self._run_with_lifecycle(
            lambda signal: run_agent_loop_continue(
                self._create_context_snapshot(),
                self._create_loop_config(),
                lambda event: self._process_events(event),
                signal,
                self.stream_function,
            )
        )

    def _run_with_lifecycle(self, executor) -> None:
        with self._run_lock:
            if self._active_run:
                raise RuntimeError("Agent is already processing.")
            signal = AbortSignal()
            done = threading.Event()
            self._active_run = {"signal": signal, "done": done}

        self.is_streaming = True
        self.streaming_message = None
        self.error_message = None
        try:
            executor(signal)
        except Exception as error:
            self._handle_run_failure(error, signal.aborted)
        finally:
            self._finish_run(done)

    def _handle_run_failure(self, error, aborted: bool) -> None:
        from ..ai.types import AssistantMessage, Usage

        failure_message = {
            "role": "assistant",
            "content": [{"type": "text", "text": ""}],
            "api": self.model.api if not isinstance(self.model, dict) else self.model.get("api"),
            "provider": self.model.provider if not isinstance(self.model, dict) else self.model.get("provider"),
            "model": self.model.id if not isinstance(self.model, dict) else self.model.get("id"),
            "usage": EMPTY_USAGE,
            "stopReason": "aborted" if aborted else "error",
            "errorMessage": str(error),
            "timestamp": now_ms(),
        }
        self._process_events({"type": "message_start", "message": failure_message})
        self._process_events({"type": "message_end", "message": failure_message})
        self._process_events({"type": "turn_end", "message": failure_message, "toolResults": []})
        self._process_events({"type": "agent_end", "messages": [failure_message]})

    def _finish_run(self, done) -> None:
        self.is_streaming = False
        self.streaming_message = None
        self.pending_tool_calls = set()
        run = self._active_run
        self._active_run = None
        done.set()

    def _process_events(self, event) -> None:
        etype = event["type"]
        if etype == "message_start":
            self.streaming_message = event["message"]
        elif etype == "message_update":
            self.streaming_message = event["message"]
        elif etype == "message_end":
            self.streaming_message = None
            self._messages.append(event["message"])
        elif etype == "tool_execution_start":
            self.pending_tool_calls = {*self.pending_tool_calls, event["toolCallId"]}
        elif etype == "tool_execution_end":
            self.pending_tool_calls = {tc for tc in self.pending_tool_calls if tc != event["toolCallId"]}
        elif etype == "turn_end":
            message = event["message"]
            error_message = message.error_message if not isinstance(message, dict) else message.get("errorMessage")
            if (message.role if not isinstance(message, dict) else message.get("role")) == "assistant" and error_message:
                self.error_message = error_message
        elif etype == "agent_end":
            self.streaming_message = None

        signal = self.signal
        if signal is None:
            raise RuntimeError("Agent listener invoked outside active run")
        with self._listeners_lock:
            listeners = list(self._listeners)
        for listener in listeners:
            listener(event, signal)