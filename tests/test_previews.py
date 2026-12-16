"""Call-line previews, partial states, and the read/grep call renderers.

The preview runs the edit pipeline without writing; the TUI schedules it off the render
thread while a tool call's arguments settle.
"""

import threading
import time
import unittest
from types import SimpleNamespace

from tau.tui.app import InteractiveApp, _PreviewSignal, _PendingResult
from tau.tui.theme import load_theme

from .helpers import ExtensionTestCase


class PreviewFunctionTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.preview = self.ext.preview

    def anchors(self, name="a.txt"):
        text = self.text_of(self.read("t1", {"path": name}, ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_replace_preview_returns_a_diff_without_writing(self):
        self.write_file("a.txt", "alpha\nbeta\ngamma\n")
        anchors = self.anchors()
        result = self.preview.replace_preview(
            {
                "path": "a.txt",
                "remove_from": anchors[1],
                "remove_to": anchors[1],
                "text": "BETA",
            },
            self.cwd,
        )
        self.assertIn("diff", result)
        self.assertIn("BETA", result["diff"])
        self.assertTrue(result["path"].endswith("a.txt"))
        self.assertEqual(self.read_file("a.txt"), "alpha\nbeta\ngamma\n")

    def test_preview_of_a_stale_anchor_reports_the_error(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        result = self.preview.replace_preview(
            {"path": "a.txt", "remove_from": "zzzzz", "remove_to": "zzzzz", "text": "x"},
            self.cwd,
        )
        self.assertIn("error", result)
        self.assertNotIn("diff", result)

    def test_preview_of_an_identical_edit_has_no_diff(self):
        self.write_file("a.txt", "alpha\n")
        anchors = self.anchors()
        result = self.preview.replace_preview(
            {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "alpha"},
            self.cwd,
        )
        self.assertEqual(result.get("diff", ""), "")

    def test_a_preview_claims_no_anchors(self):
        """A preview streams while arguments arrive; it must leave the registry untouched.

        Re-reading the file would hide a leaked claim, so check the registry itself.
        """
        self.write_file("a.txt", "\n".join(f"line {i}" for i in range(12)) + "\n")
        before = self.anchors()
        registry = self.ext.anchor_registry
        resolved = self.ext.fs_write.resolve_in_cwd("a.txt", self.cwd)["resolved"]
        state = registry._current()
        owned_before = {a for a, e in state.owned.items() if e["path"] == resolved}
        served_before = dict(registry.served_for_path(resolved) or {})
        checksum_before = state.allocated_checksum.get(resolved)

        self.preview.replace_preview(
            {"path": "a.txt", "remove_from": before[1], "remove_to": before[1], "text": "BETA\nBETA2"},
            self.cwd,
        )

        self.assertEqual(self.anchors(), before)
        self.assertEqual({a for a, e in state.owned.items() if e["path"] == resolved}, owned_before)
        self.assertEqual(registry.served_for_path(resolved), served_before)
        self.assertEqual(state.allocated_checksum.get(resolved), checksum_before)

    def test_insert_preview(self):
        self.write_file("a.txt", "one\nthree\n")
        anchors = self.anchors()
        result = self.preview.insert_preview(
            {"path": "a.txt", "anchor": anchors[0], "direction": "after", "text": "two"},
            self.cwd,
        )
        self.assertIn("two", result["diff"])
        self.assertEqual(self.read_file("a.txt"), "one\nthree\n")

    def test_replace_match_preview(self):
        self.write_file("a.txt", "let x = 1\n")
        anchors = self.anchors()
        result = self.preview.replace_match_preview(
            {
                "path": "a.txt",
                "replace_from": anchors[0],
                "replace_to": anchors[0],
                "match": "x",
                "replacement": "y",
            },
            self.cwd,
        )
        self.assertIn("let y = 1", result["diff"])

    def test_copy_preview_within_one_file(self):
        self.write_file("a.txt", "one\ntwo\n")
        anchors = self.anchors()
        result = self.preview.copy_preview(
            {
                "path": "a.txt",
                "source_from": anchors[0],
                "source_to": anchors[0],
                "anchor": anchors[1],
                "direction": "after",
            },
            self.cwd,
        )
        self.assertIn("one", result.get("diff", ""))
        self.assertEqual(self.read_file("a.txt"), "one\ntwo\n")

    def test_cross_file_copy_previews_the_destination(self):
        self.write_file("src.txt", "alpha\nmoved line\n")
        self.write_file("dst.txt", "one\ntwo\n")
        source_anchors = self.anchors("src.txt")
        dest_anchors = self.anchors("dst.txt")
        result = self.preview.copy_preview(
            {
                "path": "dst.txt",
                "source_from": source_anchors[1],
                "source_to": source_anchors[1],
                "anchor": dest_anchors[0],
                "direction": "after",
            },
            self.cwd,
        )
        self.assertIn("moved line", result["diff"])
        # Neither file is touched by a preview.
        self.assertEqual(self.read_file("src.txt"), "alpha\nmoved line\n")
        self.assertEqual(self.read_file("dst.txt"), "one\ntwo\n")

    def test_registered_tools_carry_a_preview(self):
        for name in ("replace", "replace_match", "insert", "copy", "move"):
            self.assertIn("preview", self.tool(name), f"{name} should expose a preview")


class CallRendererContextTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.theme = load_theme("dark")
        self.renderers = self.ext.renderers

    def plain(self, text):
        from tau.tui.tree import _ESCAPE_RE

        return _ESCAPE_RE.sub("", text)

    def test_preview_diff_is_appended_under_the_call_line(self):
        line = self.renderers.render_edit_call(
            "replace",
            {"path": "a.txt"},
            self.theme,
            {"preview": {"diff": "  abcde│one\n-fffff│two\n+ggggg│TWO"}},
        )
        plain = self.plain(line)
        self.assertTrue(plain.startswith("replace a.txt"))
        self.assertIn("TWO", plain)

    def test_preview_error_is_shown_in_place_of_the_diff(self):
        line = self.renderers.render_edit_call(
            "replace", {"path": "a.txt"}, self.theme, {"preview": {"error": "[E_STALE_ANCHOR] gone"}}
        )
        self.assertIn("[E_STALE_ANCHOR] gone", self.plain(line))

    def test_no_preview_while_the_tool_is_running(self):
        line = self.renderers.render_edit_call(
            "replace",
            {"path": "a.txt"},
            self.theme,
            {"preview": {"diff": "-fffff│two"}, "execution_started": True},
        )
        self.assertNotIn("fffff", self.plain(line))

    def test_preview_of_a_noop_edit_adds_nothing(self):
        line = self.renderers.render_edit_call("replace", {"path": "a.txt"}, self.theme, {"preview": {"diff": ""}})
        self.assertEqual(self.plain(line), "replace a.txt")

    def test_renderers_tolerate_a_missing_context(self):
        self.assertEqual(self.plain(self.renderers.render_edit_call("replace", {"path": "a.txt"}, self.theme)), "replace a.txt")


class PartialStateTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.theme = load_theme("dark")

    def plain(self, lines):
        from tau.tui.tree import _ESCAPE_RE

        return [_ESCAPE_RE.sub("", line) for line in lines]

    def test_edit_tools_say_editing(self):
        for name in ("replace", "replace_match", "insert", "copy", "move", "undo_last_change"):
            tool = self.tool(name)
            lines = tool["renderResult"](_PendingResult(), self.theme, {"isPartial": True})
            self.assertEqual(self.plain(lines), ["Editing..."], name)

    def test_read_says_reading(self):
        lines = self.tool("read")["renderResult"](_PendingResult(), self.theme, {"isPartial": True})
        self.assertEqual(self.plain(lines), ["Reading..."])

    def test_grep_says_searching(self):
        lines = self.tool("grep")["renderResult"](_PendingResult(), self.theme, {"isPartial": True})
        self.assertEqual(self.plain(lines), ["Searching..."])

    def test_final_results_are_not_partials(self):
        class Result:
            content = [SimpleNamespace(type="text", text="alpha\nbeta")]
            details = {"diff": "-abcde│alpha"}

        lines = self.ext.renderers.render_edit_result(Result(), self.theme, {"isPartial": False})
        self.assertNotIn("Editing...", self.plain(lines))


class ReadCallTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.theme = load_theme("dark")
        self.renderers = self.ext.renderers

    def plain(self, text):
        from tau.tui.tree import _ESCAPE_RE

        return _ESCAPE_RE.sub("", text)

    def builtin(self):
        return "read a.txt"

    def test_numeric_or_missing_offset_uses_the_builtin_line(self):
        self.assertIsNone(self.renderers.render_read_call({"path": "a.txt"}, self.theme, {"builtin_call_line": self.builtin}))
        self.assertIsNone(self.renderers.render_read_call({"path": "a.txt", "offset": 5}, self.theme, {}))

    def test_anchor_offset_without_a_known_line(self):
        line = self.renderers.render_read_call(
            {"path": "a.txt", "offset": "abcde", "limit": 10},
            self.theme,
            {"builtin_call_line": self.builtin, "cwd": self.cwd},
        )
        self.assertEqual(self.plain(line), "read a.txt:abcde +10")

    def test_anchor_offset_with_a_cached_snapshot_shows_the_line(self):
        self.write_file("a.txt", "one\ntwo\nthree\n")
        text = self.text_of(self.tool("read")["execute"]("t1", {"path": "a.txt"}, ctx=self.ctx()))
        anchor = text.split("\n")[1].split("│", 1)[0]
        line = self.renderers.render_read_call(
            {"path": "a.txt", "offset": anchor},
            self.theme,
            {"builtin_call_line": self.builtin, "cwd": self.cwd},
        )
        self.assertEqual(self.plain(line), f"read a.txt:2 ({anchor})")

    def test_invalid_anchor_falls_back_to_the_builtin_line(self):
        self.assertIsNone(
            self.renderers.render_read_call({"path": "a.txt", "offset": "not an anchor"}, self.theme, {})
        )


class GrepCallTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.theme = load_theme("dark")
        self.renderers = self.ext.renderers

    def plain(self, text):
        from tau.tui.tree import _ESCAPE_RE

        return _ESCAPE_RE.sub("", text)

    def test_pattern_only(self):
        self.assertEqual(self.plain(self.renderers.render_grep_call({"pattern": "foo"}, self.theme)), "grep foo")

    def test_qualifiers_follow_the_pattern(self):
        line = self.renderers.render_grep_call(
            {
                "pattern": "foo",
                "path": "src",
                "glob": "*.py",
                "literal": True,
                "ignoreCase": True,
                "context": 2,
                "limit": 50,
            },
            self.theme,
        )
        self.assertEqual(
            self.plain(line),
            "grep foo src *.py literal case-insensitive context 2 limit 50",
        )

    def test_missing_pattern(self):
        self.assertEqual(self.plain(self.renderers.render_grep_call({}, self.theme)), "grep ...")


class PreviewSchedulerTest(ExtensionTestCase):
    """The app-side scheduler, driven through the unbound method with a stub host."""

    def setUp(self):
        super().setUp()
        self.tool("read")
        self.tool("replace")

    def make_app(self, preview_fn=None, renderers=None):
        host = SimpleNamespace(
            cwd=self.cwd,
            get_tool_renderers=lambda name: (renderers or {}).get(name),
        )
        app = SimpleNamespace(
            session=SimpleNamespace(extension_host=host),
            renderer=SimpleNamespace(_results_by_id={}),
            previews={},
            _running_calls=set(),
            _preview_lock=threading.Lock(),
            _preview_gen=0,
            PREVIEW_DEBOUNCE=0.0,
            dirty=0,
        )
        app._mark_dirty = lambda: setattr(app, "dirty", app.dirty + 1)
        app._run_preview = lambda call_id, name, key, args, fn, cancel, generation: InteractiveApp._run_preview(app, call_id, name, key, args, fn, cancel, generation)
        app._schedule = lambda messages: InteractiveApp._schedule_tool_previews(app, messages)
        return app

    def message(self, call_id, name, arguments):
        return {
            "role": "assistant",
            "content": [{"type": "toolCall", "id": call_id, "name": name, "arguments": arguments}],
        }

    def wait_for(self, app, call_id, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            entry = app.previews.get(call_id)
            if entry is not None and entry.get("state") == "done":
                return entry
            time.sleep(0.01)
        return app.previews.get(call_id)

    def test_previews_a_pending_edit_tool(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        text = self.text_of(self.tool("read")["execute"]("t0", {"path": "a.txt"}, ctx=self.ctx()))
        anchor = text.split("\n")[1].split("│", 1)[0]
        preview_fn = lambda args, cwd, signal: {"diff": "-x│beta\n+y│BETA", "path": "a.txt"}
        app = self.make_app(renderers={"replace": {"preview": preview_fn}})
        app._schedule([self.message("c1", "replace", {"remove_from": anchor, "remove_to": anchor, "text": "BETA"})])
        entry = self.wait_for(app, "c1")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["preview"]["diff"], "-x│beta\n+y│BETA")

    def test_skips_tools_without_a_preview(self):
        app = self.make_app(renderers={"bash": {}})
        app._schedule([self.message("c1", "bash", {"command": "ls"})])
        time.sleep(0.05)
        self.assertEqual(app.previews, {})

    def test_skips_calls_that_already_have_a_result(self):
        preview_fn = lambda args, cwd, signal: {"diff": "x"}
        app = self.make_app(renderers={"replace": {"preview": preview_fn}})
        app.renderer._results_by_id["c1"] = object()
        app._schedule([self.message("c1", "replace", {"path": "a.txt"})])
        time.sleep(0.05)
        self.assertEqual(app.previews, {})

    def test_runs_the_extension_preview_when_no_stub_is_given(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        text = self.text_of(self.tool("read")["execute"]("t0", {"path": "a.txt"}, ctx=self.ctx()))
        anchor = text.split("\n")[1].split("│", 1)[0]
        app = self.make_app(renderers={"replace": {"preview": self.ext.preview.replace_preview}})
        app._schedule(
            [self.message("c1", "replace", {"path": "a.txt", "remove_from": anchor, "remove_to": anchor, "text": "BETA"})]
        )
        entry = self.wait_for(app, "c1")
        self.assertIn("BETA", entry["preview"]["diff"])
        self.assertEqual(self.read_file("a.txt"), "alpha\nbeta\n")

    def test_a_cancelled_preview_is_dropped(self):
        cancel = threading.Event()
        cancel.set()
        ran = []

        def preview_fn(args, cwd, signal):
            ran.append(True)
            return {"diff": "x"}

        app = self.make_app(renderers={"replace": {"preview": preview_fn}})
        app.previews["c1"] = {"key": "{}", "state": "pending", "preview": None, "cancel": cancel, "generation": 1}
        InteractiveApp._run_preview(app, "c1", "replace", "{}", {"path": "a.txt"}, preview_fn, cancel, 1)
        self.assertEqual(ran, [])

    def test_cancel_preview_bumps_the_generation(self):
        app = self.make_app()
        cancel = threading.Event()
        app.previews["c1"] = {"key": "{}", "state": "pending", "preview": None, "cancel": cancel, "generation": 1}
        app._preview_gen = 1  # the entry's generation came from this counter
        InteractiveApp._cancel_preview(app, "c1")
        self.assertTrue(cancel.is_set())
        self.assertNotEqual(app.previews["c1"]["generation"], 1)

    def test_stale_generation_result_is_not_applied(self):
        # The race the generation counter closes: the worker passes its
        # cancel check, then the entry is invalidated before it takes the
        # lock. The computed result must not land on the entry.
        ran = []

        def preview_fn(args, cwd, signal):
            ran.append(True)
            return {"diff": "stale"}

        app = self.make_app(renderers={"replace": {"preview": preview_fn}})
        app.previews["c1"] = {
            "key": "{}",
            "state": "pending",
            "preview": None,
            "cancel": threading.Event(),
            "generation": 1,
        }
        app.previews["c1"]["generation"] = 5  # an invalidation bump, cancel not set
        InteractiveApp._run_preview(app, "c1", "replace", "{}", {"path": "a.txt"}, preview_fn, app.previews["c1"]["cancel"], 1)
        self.assertEqual(ran, [True])
        self.assertIsNone(app.previews["c1"]["preview"])
        self.assertEqual(app.previews["c1"]["state"], "pending")
    def test_preview_signal_reflects_the_event(self):
        event = threading.Event()
        signal = _PreviewSignal(event)
        self.assertFalse(signal.aborted)
        event.set()
        self.assertTrue(signal.aborted)


if __name__ == "__main__":
    unittest.main()