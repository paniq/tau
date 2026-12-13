"""Reasoning replay: thinking blocks must travel back on the assistant message.

The server keeps reasoning only while the conversation shows it reasoning; a history that
drops the thinking blocks reads as "this model never thinks" and stays silent. The stream
parser stamps the SSE field that carried the reasoning, and the conversion replays it.
"""

import unittest

from tau.ai.api.openai_completions import convert_messages
from tau.ai.types import AssistantMessage, Model, ThinkingContent, ToolCall


def reasoning_model():
    return Model(id="m", name="m", api="openai-completions", provider="p",
                 base_url="http://localhost/v1", input=["text"], reasoning=True)


class ReasoningReplayTest(unittest.TestCase):
    def _convert(self, block, compat):
        message = AssistantMessage(content=[block, ToolCall(id="c1", name="bash", arguments={"command": "ls"})],
                                   provider="p", api="openai-completions", model="m")
        return convert_messages(reasoning_model(), {"messages": [message]}, compat)[0]

    def test_signed_thinking_is_replayed_on_its_field(self):
        out = self._convert(ThinkingContent(thinking="hmm", thinking_signature="reasoning_content"), {})
        self.assertEqual(out.get("reasoning_content"), "hmm")

    def test_unsigned_thinking_falls_back_on_openai_format(self):
        out = self._convert(ThinkingContent(thinking="hmm"), {"thinkingFormat": "openai"})
        self.assertEqual(out.get("reasoning_content"), "hmm")

    def test_unsigned_thinking_is_not_replayed_without_openai_format(self):
        out = self._convert(ThinkingContent(thinking="hmm"), {"thinkingFormat": "qwen"})
        self.assertNotIn("reasoning_content", out)


if __name__ == "__main__":
    unittest.main()