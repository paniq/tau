"""The agent loop, driven by a fake model.

No network, no tokens: a scripted stream function returns canned assistant messages, so
the loop's turn structure, tool dispatch, blocking, errors and termination are testable.
"""

import threading
import unittest

from tau.agent_core.agent_loop import (
    AgentContext,
    AgentLoopConfig,
    AgentTool,
    AgentToolResult,
    run_agent_loop,
)
from tau.ai.event_stream import AssistantMessageEventStream
from tau.ai.types import AssistantMessage, TextContent, ToolCall, Usage


class FakeSignal:
    aborted = False


def role_of(message):
    return message.role if hasattr(message, "role") else message.get("role")


def text_of(message):
    content = message.content if hasattr(message, "content") else message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict):
            if block.get("type") == "text":
                parts.append(block.get("text", ""))
        elif getattr(block, "type", None) == "text":
            parts.append(getattr(block, "text", ""))
    return "".join(parts)


def text_message(text, stop_reason="stop"):
    return AssistantMessage(
        content=[TextContent(text=text)],
        provider="fake",
        model="fake-model",
        stop_reason=stop_reason,
        usage=Usage(input=1, output=2, total_tokens=3),
    )


def tool_call_message(calls, stop_reason="toolUse"):
    content = [ToolCall(id=call_id, name=name, arguments=arguments) for call_id, name, arguments in calls]
    return AssistantMessage(content=content, provider="fake", model="fake-model", stop_reason=stop_reason)


class FakeModel:
    """A stream function replaying scripted messages, one per turn."""

    def __init__(self, *messages):
        self.messages = list(messages)
        self.turns = 0

    def __call__(self, model, context, options):
        self.turns += 1
        stream = AssistantMessageEventStream()
        message = self.messages.pop(0) if self.messages else text_message("(nothing scripted)")
        stream.push({"type": "start", "partial": message})
        stream.push({"type": "done", "message": message})
        return stream


def make_tool(name, result_text="ok", recorder=None, execute=None):
    def run(tool_call_id, params, signal=None, on_update=None, ctx=None):
        if recorder is not None:
            recorder.append((tool_call_id, params))
        if execute is not None:
            return execute(tool_call_id, params)
        return AgentToolResult(content=[TextContent(text=result_text)], details={})

    return AgentTool(name=name, description=name, parameters={}, execute=run)


class LoopTestCase(unittest.TestCase):
    def setUp(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)

    def run_turn(self, messages, tools=None, config_kwargs=None, prompt="go"):
        context = AgentContext(tools=list(tools or []))
        context.messages = [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
        model = FakeModel(*messages)
        config = AgentLoopConfig(model=model, convert_to_llm=lambda value: value, **(config_kwargs or {}))
        new_messages = run_agent_loop([], context, config, self.emit, FakeSignal(), model)
        return new_messages, model

    def types(self):
        return [event["type"] for event in self.events]

    def results(self, messages):
        return [message for message in messages if role_of(message) == "toolResult"]

    def assistants(self, messages):
        return [message for message in messages if role_of(message) == "assistant"]


class SingleTurnTest(LoopTestCase):
    def test_a_text_reply_ends_the_loop(self):
        messages, model = self.run_turn([text_message("hello")])
        self.assertEqual(model.turns, 1)
        self.assertEqual(self.types().count("turn_end"), 1)
        self.assertEqual(self.types()[-1], "agent_end")
        self.assertEqual(text_of(messages[-1]), "hello")

    def test_the_loop_announces_every_message(self):
        messages, _ = self.run_turn([text_message("hi")])
        self.assertIn("message_start", self.types())
        self.assertIn("message_end", self.types())
        self.assertEqual(len(self.assistants(messages)), 1)

    def test_usage_is_carried_on_the_message(self):
        messages, _ = self.run_turn([text_message("hi")])
        usage = messages[-1].usage if hasattr(messages[-1], "usage") else messages[-1].get("usage")
        self.assertEqual(usage.total_tokens, 3)


class ToolTurnTest(LoopTestCase):
    def test_a_tool_call_runs_and_the_loop_continues(self):
        seen = []
        tool = make_tool("demo", "tool said hi", seen)
        messages, model = self.run_turn(
            [tool_call_message([("c1", "demo", {"arg": 1})]), text_message("done after the tool")],
            tools=[tool],
        )
        self.assertEqual(seen, [("c1", {"arg": 1})])
        self.assertEqual(model.turns, 2)
        self.assertEqual(text_of(self.results(messages)[0]), "tool said hi")
        self.assertEqual(text_of(messages[-1]), "done after the tool")

    def test_the_tool_result_carries_the_call_id(self):
        messages, _ = self.run_turn(
            [tool_call_message([("c7", "demo", {})]), text_message("fin")],
            tools=[make_tool("demo")],
        )
        result = self.results(messages)[0]
        call_id = result.tool_call_id if hasattr(result, "tool_call_id") else result.get("toolCallId")
        self.assertEqual(call_id, "c7")

    def test_an_unknown_tool_produces_an_error_result(self):
        messages, model = self.run_turn(
            [tool_call_message([("c1", "missing", {})]), text_message("recovered")],
            tools=[],
        )
        result = self.results(messages)[0]
        self.assertTrue(text_of(result), "an error result should explain itself")
        self.assertEqual(model.turns, 2)

    def test_sequential_execution_keeps_the_call_order(self):
        order = []
        tools = [make_tool("slow", recorder=order), make_tool("fast", recorder=order)]
        self.run_turn(
            [tool_call_message([("c1", "slow", {}), ("c2", "fast", {})]), text_message("done")],
            tools=tools,
            config_kwargs={"tool_execution": "sequential"},
        )
        self.assertEqual([item[0] for item in order], ["c1", "c2"])

    def test_parallel_execution_runs_both_tools(self):
        ran = []
        barrier = threading.Barrier(2, timeout=2)

        def execute(tool_call_id, params):
            ran.append(tool_call_id)
            barrier.wait()  # only passes if both run at the same time
            return AgentToolResult(content=[TextContent(text="ok")], details={})

        tool = make_tool("sync", execute=execute)
        messages, _ = self.run_turn(
            [tool_call_message([("c1", "sync", {}), ("c2", "sync", {})]), text_message("done")],
            tools=[tool],
        )
        self.assertEqual(sorted(ran), ["c1", "c2"])
        self.assertEqual(len(self.results(messages)), 2)

    def test_a_sequential_tool_forces_sequential_execution(self):
        order = []
        tool = make_tool("only", recorder=order)
        tool.execution_mode = "sequential"
        self.run_turn(
            [tool_call_message([("c1", "only", {})]), text_message("done")],
            tools=[tool],
        )
        self.assertEqual([item[0] for item in order], ["c1"])


class BlockingTest(LoopTestCase):
    def test_before_tool_call_can_block_a_call(self):
        ran = []
        messages, _ = self.run_turn(
            [tool_call_message([("c1", "demo", {})]), text_message("handled")],
            tools=[make_tool("demo", recorder=ran.append)],
            config_kwargs={"before_tool_call": lambda payload, signal: {"block": True, "reason": "not allowed"}},
        )
        self.assertEqual(ran, [])
        self.assertIn("not allowed", text_of(self.results(messages)[0]))

    def test_after_tool_call_can_rewrite_the_result(self):
        messages, _ = self.run_turn(
            [tool_call_message([("c1", "demo", {})]), text_message("done")],
            tools=[make_tool("demo", "original")],
            config_kwargs={
                "after_tool_call": lambda payload, signal: {"content": [TextContent(text="rewritten")]}
            },
        )
        self.assertIn("rewritten", text_of(self.results(messages)[0]))

    def test_finish_turn_can_end_the_loop_early(self):
        messages, model = self.run_turn(
            [tool_call_message([("c1", "demo", {})]), text_message("never reached")],
            tools=[make_tool("demo")],
            config_kwargs={"finish_turn": lambda turn, signal: {"action": "end"}},
        )
        self.assertEqual(model.turns, 1)
        self.assertEqual(self.types()[-1], "agent_end")


class SteeringTest(LoopTestCase):
    def test_steering_messages_are_injected_before_the_next_turn(self):
        delivered = []

        def get_steering():
            if delivered:
                return []
            delivered.append(True)
            return [{"role": "user", "content": [{"type": "text", "text": "steered"}]}]

        messages, _ = self.run_turn(
            [tool_call_message([("c1", "demo", {})]), text_message("done")],
            tools=[make_tool("demo")],
            config_kwargs={"get_steering_messages": get_steering},
        )
        texts = [text_of(message) for message in messages]
        self.assertIn("steered", texts)

    def test_follow_up_messages_start_another_turn(self):
        follow_ups = []

        def get_follow_up():
            if follow_ups:
                return []
            follow_ups.append(True)
            return [{"role": "user", "content": [{"type": "text", "text": "also do this"}]}]

        messages, model = self.run_turn(
            [text_message("first"), text_message("second")],
            config_kwargs={"get_follow_up_messages": get_follow_up},
        )
        self.assertEqual(model.turns, 2)
        self.assertIn("also do this", [text_of(message) for message in messages])


if __name__ == "__main__":
    unittest.main()