"""Message shapes crossing the provider boundary.

A transcript reaches the provider as dataclasses when it was just streamed and as plain
dicts when it came back out of a session file. Anything reading message fields has to
take both, or a resumed session crashes the request.
"""

import unittest

from tau.ai.api.transform_messages import transform_messages
from tau.ai.types import Model, UserMessage


def text_only_model():
    return Model(id="m", name="m", api="openai-completions", provider="p",
                 base_url="http://localhost/v1", input=["text"])


def vision_model():
    return Model(id="m", name="m", api="openai-completions", provider="p",
                 base_url="http://localhost/v1", input=["text", "image"])


class DictMessagesTest(unittest.TestCase):
    def test_a_dict_user_message_survives_a_text_only_model(self):
        message = UserMessage(content=[{"type": "text", "text": "hi"}]).to_dict()
        out = transform_messages([message], text_only_model())
        self.assertEqual(out[0]["role"], "user")

    def test_a_dict_tool_result_loses_its_image_on_a_text_only_model(self):
        message = {
            "role": "toolResult",
            "toolCallId": "c1",
            "content": [{"type": "image", "data": "AA"}, {"type": "text", "text": "kept"}],
        }
        out = transform_messages([message], text_only_model())
        kinds = [getattr(block, "type", None) or block.get("type") for block in out[0]["content"]]
        self.assertNotIn("image", kinds)
        self.assertIn("kept", str(out[0]["content"]))

    def test_a_vision_model_keeps_the_image(self):
        message = {
            "role": "toolResult",
            "toolCallId": "c1",
            "content": [{"type": "image", "data": "AA"}],
        }
        out = transform_messages([message], vision_model())
        self.assertEqual([b.get("type") for b in out[0]["content"]], ["image"])

    def test_a_message_without_content_is_filled_in(self):
        message = {"role": "user"}
        out = transform_messages([message], text_only_model())
        self.assertEqual(out[0]["content"], [])


if __name__ == "__main__":
    unittest.main()