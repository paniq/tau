"""Session storage: the entry tree, context projection, labels, and resume.

These are what /tree, /resume, /fork and compaction read, so a mistake here shows up
as a wrong conversation rather than a crash.
"""

import json
import os
import tempfile
import shutil
import unittest

from tau.coding_agent import session_manager as sm


def user(entry_id, parent_id, text):
    return {
        "type": "message",
        "id": entry_id,
        "parentId": parent_id,
        "timestamp": f"2026-12-13T00:00:0{ord(entry_id[-1]) % 10}.000Z",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def assistant(entry_id, parent_id, text):
    return {
        "type": "message",
        "id": entry_id,
        "parentId": parent_id,
        "timestamp": f"2026-12-13T00:00:0{ord(entry_id[-1]) % 10}.001Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": "stop"},
    }


class SessionTreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tau-session-test-")
        self.manager = sm.SessionManager(self.tmp, persist=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self):
        manager = self.manager
        manager.append_model_change("local", "model-x")
        manager.append_message(_message("user", "first"))
        manager.append_message(_message("assistant", "first answer"))
        # A second branch off the model change.
        manager.leaf_id = "alt-parent"
        manager.file_entries.append(user("u2", None, "branch"))
        manager._build_index()
        return manager

    def test_tree_nests_children_under_their_parent(self):
        manager = sm.SessionManager(self.tmp, persist=False)
        manager.append_message(_message("user", "hello"))
        manager.append_message(_message("assistant", "hi"))
        tree = manager.get_tree()
        self.assertEqual(len(tree), 1)
        self.assertEqual(tree[0]["entry"]["id"], manager.file_entries[1]["id"])
        self.assertEqual(len(tree[0]["children"]), 1)

    def test_projection_follows_the_leaf(self):
        manager = sm.SessionManager(self.tmp, persist=False)
        first = manager.append_message(_message("user", "one"))
        manager.append_message(_message("assistant", "reply one"))
        second = manager.append_message(_message("user", "two"))
        projection = sm.build_session_projection(manager.get_entries(), first, manager.by_id)
        texts = [text_of(message) for message in projection["messages"]]
        self.assertIn("one", texts)
        self.assertNotIn("two", texts)
        projection = sm.build_session_projection(manager.get_entries(), second, manager.by_id)
        texts = [text_of(message) for message in projection["messages"]]
        self.assertIn("one", texts)
        self.assertIn("two", texts)

    def test_labels_round_trip_through_the_index(self):
        manager = sm.SessionManager(self.tmp, persist=False)
        entry_id = manager.append_message(_message("user", "labelled"))
        manager.append_label_change(entry_id, "important")
        self.assertEqual(manager.get_label(entry_id), "important")
        manager.append_label_change(entry_id, None)
        self.assertIsNone(manager.get_label(entry_id))

    def test_get_tree_orders_children_by_timestamp(self):
        manager = sm.SessionManager(self.tmp, persist=False)
        root = manager.append_message(_message("user", "root"))
        manager.append_message(_message("assistant", "second child"))
        manager.leaf_id = root
        manager.append_message(_message("assistant", "first child"))
        tree = manager.get_tree()
        children = [node["entry"]["message"]["content"][0]["text"] for node in tree[0]["children"]]
        # Children come back in timestamp order, so the later append is last.
        self.assertEqual(children, ["second child", "first child"])

    def test_orphaned_entries_become_roots(self):
        manager = sm.SessionManager(self.tmp, persist=False)
        manager.file_entries.append(user("orphan", "missing-parent", "floating"))
        manager._build_index()
        roots = [node["entry"]["id"] for node in manager.get_tree()]
        self.assertIn("orphan", roots)


class SessionFileTest(unittest.TestCase):
    """Persisting sessions: TAU_CODING_AGENT_DIR keeps these out of ~/.tau/agent."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tau-session-file-")
        self.agent_dir = os.path.join(self.tmp, "agent")
        os.makedirs(self.agent_dir)
        self._saved_agent_dir = os.environ.get("TAU_CODING_AGENT_DIR")
        os.environ["TAU_CODING_AGENT_DIR"] = self.agent_dir

    def tearDown(self):
        if self._saved_agent_dir is None:
            os.environ.pop("TAU_CODING_AGENT_DIR", None)
        else:
            os.environ["TAU_CODING_AGENT_DIR"] = self._saved_agent_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_append_writes_jsonl_and_reload_matches(self):
        manager = sm.SessionManager(self.tmp)
        manager.append_message(_message("user", "hello"))
        manager.append_message(_message("assistant", "hi"))
        path = manager.get_session_file()
        self.assertTrue(os.path.exists(path))
        with open(path) as handle:
            lines = [json.loads(line) for line in handle if line.strip()]
        self.assertEqual(lines[0]["type"], "session")
        reloaded = sm.SessionManager.open(path)
        self.assertEqual(len(reloaded.get_entries()), len(manager.get_entries()))
        self.assertEqual(reloaded.get_leaf_id(), manager.get_leaf_id())

    def test_fork_copies_entries_into_a_new_file(self):
        manager = sm.SessionManager(self.tmp)
        manager.append_message(_message("user", "hello"))
        source = manager.get_session_file()
        target_dir = os.path.join(self.tmp, "fork")
        os.makedirs(target_dir)
        forked = sm.SessionManager.fork_from(source, self.tmp, target_dir)
        self.assertNotEqual(forked.get_session_file(), source)
        self.assertEqual(len(forked.get_entries()), len(manager.get_entries()))

    def test_load_entries_skips_a_corrupt_line(self):
        path = os.path.join(self.tmp, "broken.jsonl")
        with open(path, "w") as handle:
            handle.write(json.dumps({"type": "session", "version": 3, "id": "x" * 36, "timestamp": "t", "cwd": self.tmp}) + "\n")
            handle.write("{not json}\n")
            handle.write(json.dumps(user("u1", None, "hello")) + "\n")
        entries = sm.load_entries_from_file(path)
        self.assertEqual([entry["type"] for entry in entries], ["session", "message"])


class ProjectionTest(unittest.TestCase):
    def test_compaction_replaces_the_earlier_history(self):
        entries = [
            {"type": "session", "version": 3, "id": "s", "timestamp": "t", "cwd": "/tmp"},
            user("u1", None, "before"),
            assistant("a1", "u1", "answer before"),
            {
                "type": "compaction",
                "id": "c1",
                "parentId": "a1",
                "timestamp": "2026-12-13T00:00:09.000Z",
                "summary": "earlier work",
                "tokensBefore": 1500,
                # Everything from here on is kept; earlier entries are summarized away.
                "firstKeptEntryId": "a1",
                "systemMessage": {"role": "system", "content": "summary follows"},
            },
            user("u2", "c1", "after"),
        ]
        by_id = {entry["id"]: entry for entry in entries}
        projection = sm.build_session_projection(entries, "u2", by_id)
        texts = [text_of(message) for message in projection["messages"]]
        self.assertNotIn("before", texts)
        self.assertIn("after", texts)

    def test_context_edit_omits_its_target(self):
        entries = [
            {"type": "session", "version": 3, "id": "s", "timestamp": "t", "cwd": "/tmp"},
            user("u1", None, "keep me"),
            user("u2", "u1", "drop me"),
            {
                "type": "context_edit",
                "id": "e1",
                "parentId": "u2",
                "timestamp": "2026-12-13T00:00:09.000Z",
                "targetId": "u2",
                "replacement": None,
            },
        ]
        by_id = {entry["id"]: entry for entry in entries}
        projection = sm.build_session_projection(entries, "e1", by_id)
        texts = [text_of(message) for message in projection["messages"]]
        self.assertIn("keep me", texts)
        self.assertNotIn("drop me", texts)


def _message(role, text):
    content = [{"type": "text", "text": text}]
    message = {"role": role, "content": content}
    if role == "assistant":
        message["stopReason"] = "stop"
    return type("M", (), {"to_dict": lambda self: message})()


def text_of(message):
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
    )


if __name__ == "__main__":
    unittest.main()