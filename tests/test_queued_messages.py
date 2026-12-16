"""Queued prompts: what the frame shows and what Alt+Up gives back.

A prompt sent while a run is streaming lands in the agent's queues, so the display and
the dequeue both read from there rather than from a list the TUI keeps to itself.
"""

import unittest
from types import SimpleNamespace

from tau.tui.app import Editor, InteractiveApp, _ESCAPE_RE
from tau.tui.theme import load_theme


def plain(lines):
    return [_ESCAPE_RE.sub("", line) for line in lines]


class FakeQueue:
    def __init__(self):
        self.messages = []

    def peek(self):
        return list(self.messages)


class FakeAgent:
    def __init__(self):
        self.steering_queue = FakeQueue()
        self.follow_up_queue = FakeQueue()

    def clear_all_queues(self):
        self.steering_queue.messages = []
        self.follow_up_queue.messages = []


def message(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


class SessionQueueTest(unittest.TestCase):
    """AgentSession.queued_messages / clear_queued_messages over a stub agent."""

    def setUp(self):
        from tau.coding_agent.agent_session import AgentSession

        self.agent = FakeAgent()
        self.session = AgentSession.__new__(AgentSession)
        self.session.agent = self.agent

    def test_queued_messages_are_labelled_and_ordered(self):
        self.agent.steering_queue.messages.append(message("first"))
        self.agent.follow_up_queue.messages.append(message("second"))
        self.assertEqual(self.session.queued_messages(), [("steering", "first"), ("follow-up", "second")])

    def test_clear_returns_what_it_removed(self):
        self.agent.follow_up_queue.messages.append(message("second"))
        self.assertEqual(self.session.clear_queued_messages(), [("follow-up", "second")])
        self.assertEqual(self.session.queued_messages(), [])


class FakeSession:
    """The queue side of AgentSession, enough for the input box."""

    def __init__(self):
        self.agent = FakeAgent()
        self.followed_up = []

    def follow_up(self, msg):
        self.followed_up.append(msg)

    def queued_messages(self):
        from tau.coding_agent.agent_session import AgentSession

        return AgentSession.queued_messages(self)

    def clear_queued_messages(self):
        from tau.coding_agent.agent_session import AgentSession

        return AgentSession.clear_queued_messages(self)


class PendingLinesTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.app = SimpleNamespace(theme=load_theme("dark"), session=self.session, _search=None, _search_pos=0)
        for method in ("_pending_lines", "_queued_messages"):
            bound = getattr(InteractiveApp, method)
            setattr(self.app, method, lambda *args, bound=bound: bound(self.app, *args))

    def lines(self, width=60):
        return plain(self.app._pending_lines(width))

    def test_nothing_is_drawn_when_nothing_is_queued(self):
        self.assertEqual(self.lines(), [])

    def test_queued_messages_get_a_spacer_and_a_label(self):
        self.session.agent.steering_queue.messages.append(message("look here"))
        self.session.agent.follow_up_queue.messages.append(message("and after that"))
        self.assertEqual(
            self.lines(),
            ["", "Steering: look here", "Follow-up: and after that", " ↳ Alt+Up to edit all queued messages"],
        )

    def test_a_long_message_is_cut_to_the_width(self):
        self.session.agent.follow_up_queue.messages.append(message("x" * 100))
        self.assertEqual(len(self.lines(width=20)[1]), 20)

    def test_the_search_line_is_unaffected(self):
        self.app._search = "needle"
        self.app._search_positions = lambda: [1, 2]
        self.assertEqual(self.lines(), ["  search: needle  (1/2)"])


class DequeueTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.app = SimpleNamespace(
            editor=Editor(),
            session=self.session,
            status_text=None,
            _update_slash_menu=lambda: None,
            _mark_dirty=lambda: None,
        )
        for method in ("_dequeue", "_queued_messages"):
            bound = getattr(InteractiveApp, method)
            setattr(self.app, method, lambda *args, bound=bound: bound(self.app, *args))

    def test_restoring_puts_the_text_in_the_editor(self):
        self.session.agent.follow_up_queue.messages.append(message("do the thing"))
        InteractiveApp._dequeue(self.app)
        self.assertEqual(self.app.editor.text(), "do the thing")
        self.assertEqual(self.app.status_text, "Restored 1 queued message to editor")

    def test_several_messages_are_joined_with_a_blank_line(self):
        self.session.agent.steering_queue.messages.append(message("one"))
        self.session.agent.follow_up_queue.messages.append(message("two"))
        InteractiveApp._dequeue(self.app)
        self.assertEqual(self.app.editor.text(), "one\n\ntwo")
        self.assertEqual(self.app.status_text, "Restored 2 queued messages to editor")

    def test_the_caret_ends_at_the_end_of_the_restored_text(self):
        self.session.agent.follow_up_queue.messages.append(message("two lines\nof text"))
        InteractiveApp._dequeue(self.app)
        self.assertEqual((self.app.editor.row, self.app.editor.col), (1, 7))

    def test_text_already_in_the_editor_is_kept_after_the_restored_text(self):
        self.app.editor.set_text("what I typed")
        self.session.agent.follow_up_queue.messages.append(message("queued"))
        InteractiveApp._dequeue(self.app)
        self.assertEqual(self.app.editor.text(), "queued\n\nwhat I typed")

    def test_an_empty_queue_says_so(self):
        InteractiveApp._dequeue(self.app)
        self.assertEqual(self.app.status_text, "No queued messages to restore")
        self.assertEqual(self.app.editor.text(), "")


class QueueFollowUpTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.app = SimpleNamespace(
            editor=Editor(),
            _running_flag=True,
            _pending_attachments=[],
            session=self.session,
            _refresh_transcript=lambda: None,
            _mark_dirty=lambda: None,
        )
        self.app._take_attachments = lambda: InteractiveApp._take_attachments(self.app)
        bound = InteractiveApp._queue_followup
        self.app._queue_followup = lambda: bound(self.app)

    def test_a_follow_up_goes_to_the_agent_queue(self):
        self.app.editor.set_text("later please")
        self.app._queue_followup()
        self.assertEqual([m["content"][0]["text"] for m in self.session.followed_up], ["later please"])
        self.assertEqual(self.app.editor.text(), "")
        self.assertEqual(self.app.status_text, "queued")


if __name__ == "__main__":
    unittest.main()