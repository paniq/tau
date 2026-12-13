"""Session tree layout: structure, filtering, folding, search and rendering.

The expectations here are the ones the node build produces, checked through PTY capture
against tau-node; these tests keep that behavior under version control.
"""

import os
import unittest

from tau.tui.theme import load_theme, visible_width
from tau.tui.tree import _ESCAPE_RE as TREE_ESCAPE_RE
from tau.tui.tree import FILTER_MODES, LabelInput, TreeList, TreeSelector


def message(entry_id, parent_id, role, text):
    return {
        "entry": {
            "type": "message",
            "id": entry_id,
            "parentId": parent_id,
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        },
        "children": [],
        "label": None,
        "labelTimestamp": None,
    }



def strip_escapes(text):
    return TREE_ESCAPE_RE.sub("", text)

def other(entry_type, entry_id, parent_id, **fields):
    entry = {"type": entry_type, "id": entry_id, "parentId": parent_id}
    entry.update(fields)
    return {"entry": entry, "children": [], "label": None, "labelTimestamp": None}


def build_tree():
    """model_change -> system -> u1 -> a1, with a second branch off model_change."""
    root = other("model_change", "m1", None, modelId="llama-cpp-ti")
    system = other("message", "s1", "m1", message={"role": "system", "content": ""})
    u1 = message("u1", "s1", "user", "first question")
    a1 = message("a1", "u1", "assistant", "first answer")
    u1["children"].append(a1)
    u2 = message("u2", "m1", "user", "second question")
    a2 = message("a2", "u2", "assistant", "second answer")
    u2["children"].append(a2)
    root["children"].extend([system, u2])
    system["children"].append(u1)
    return [root]


class TreeListTest(unittest.TestCase):
    def setUp(self):
        self.theme = load_theme("dark")

    def make(self, roots=None, leaf="a1", filter_mode="default", height=40):
        roots = build_tree() if roots is None else roots
        return TreeList(roots, leaf, max(5, height // 2), self.theme, initial_filter_mode=filter_mode)

    def rows(self, tree):
        """(index, indent, connector, folded-marker, path-marker, text) per visible row."""
        out = []
        for index, flat in enumerate(tree.filtered_nodes):
            text = tree._entry_display_text(flat.node, index == tree.selected_index)
            out.append((flat.entry_id, flat.indent, flat.show_connector, flat.is_last, text))
        return out

    def test_default_filter_hides_bookkeeping_entries(self):
        tree = self.make()
        ids = [flat.entry_id for flat in tree.filtered_nodes]
        self.assertNotIn("m1", ids)
        self.assertIn("s1", ids)
        self.assertEqual(ids, ["s1", "u1", "a1", "u2", "a2"])

    def test_all_filter_shows_everything(self):
        tree = self.make(filter_mode="all")
        ids = [flat.entry_id for flat in tree.filtered_nodes]
        self.assertEqual(ids, ["m1", "s1", "u1", "a1", "u2", "a2"])

    def test_user_only_filter_keeps_user_messages(self):
        tree = self.make(filter_mode="user-only")
        self.assertEqual([flat.entry_id for flat in tree.filtered_nodes], ["u1", "u2"])

    def test_assistant_messages_without_text_are_hidden(self):
        roots = build_tree()
        tool_only = message("t1", "u2", "assistant", "")
        tool_only["entry"]["message"]["content"] = [{"type": "toolCall", "id": "c1", "name": "read", "arguments": {}}]
        tool_only["entry"]["message"]["stopReason"] = "toolUse"
        roots[0]["children"][1]["children"] = [tool_only]
        tree = self.make(roots, leaf="a1")
        self.assertNotIn("t1", [flat.entry_id for flat in tree.filtered_nodes])

    def test_selection_starts_on_the_current_leaf(self):
        tree = self.make(leaf="a2")
        self.assertEqual(tree.filtered_nodes[tree.selected_index].entry_id, "a2")

    def test_active_path_marks_the_ancestors_of_the_leaf(self):
        tree = self.make(leaf="a1")
        self.assertEqual(tree.active_path_ids, {"a1", "u1", "s1", "m1"})

    def test_branch_with_the_leaf_is_listed_first(self):
        tree = self.make(leaf="u2")
        visible = [flat.entry_id for flat in tree.filtered_nodes]
        self.assertEqual(visible.index("u2") < visible.index("u1"), True)


    def test_indentation_groups_children_under_a_branch(self):
        tree = self.make(filter_mode="all")
        drawn = {flat.entry_id: max(0, flat.indent - 1) if tree.multiple_roots else flat.indent for flat in tree.filtered_nodes}
        self.assertEqual(drawn["m1"], 0)
        self.assertEqual(drawn["s1"], 1)
        # The first generation below a branch point steps down one more level.
        self.assertEqual(drawn["u1"], 2)
        self.assertEqual(drawn["a1"], 2)
        self.assertEqual(drawn["u2"], 1)
        self.assertEqual(drawn["a2"], 2)

    def test_hidden_parents_attach_children_to_the_nearest_visible_ancestor(self):
        tree = self.make(filter_mode="user-only")
        drawn = {flat.entry_id: max(0, flat.indent - 1) if tree.multiple_roots else flat.indent for flat in tree.filtered_nodes}
        # s1 and m1 are hidden, so u1 and u2 both become visible roots at column zero.
        self.assertEqual(drawn["u1"], 0)
        self.assertEqual(drawn["u2"], 0)
    def test_connectors_appear_when_a_node_has_several_children(self):
        tree = self.make(filter_mode="all")
        by_id = {flat.entry_id: flat for flat in tree.filtered_nodes}
        self.assertTrue(by_id["m1"].show_connector is False, "the single root has no connector")
        self.assertTrue(by_id["u2"].show_connector, "s1's only child gets no connector")

    def test_folding_hides_descendants_and_can_be_reverted(self):
        tree = self.make(filter_mode="all")
        tree.selected_index = next(i for i, f in enumerate(tree.filtered_nodes) if f.entry_id == "s1")
        tree.folded_nodes.add("s1")
        tree.apply_filter()
        ids = [flat.entry_id for flat in tree.filtered_nodes]
        self.assertNotIn("u1", ids)
        self.assertNotIn("a1", ids)
        self.assertIn("u2", ids)
        tree.folded_nodes.discard("s1")
        tree.apply_filter()
        self.assertIn("u1", [flat.entry_id for flat in tree.filtered_nodes])

    def test_search_filters_on_content_and_keeps_the_selection_alive(self):
        tree = self.make()
        tree.search_query = "second"
        tree.apply_filter()
        ids = [flat.entry_id for flat in tree.filtered_nodes]
        self.assertEqual(ids, ["u2", "a2"])
        tree.search_query = "zzz"
        tree.apply_filter()
        self.assertEqual(tree.filtered_nodes, [])
        tree.search_query = ""
        tree.apply_filter()
        self.assertEqual(len(tree.filtered_nodes), 5)

    def test_labeled_only_filter(self):
        tree = self.make(filter_mode="labeled-only")
        self.assertEqual(tree.filtered_nodes, [])
        tree.update_node_label("u1", "important")
        tree.apply_filter()
        self.assertEqual([flat.entry_id for flat in tree.filtered_nodes], ["u1"])

    def test_filter_cycle_walks_the_reference_order(self):
        tree = self.make()
        seen = []
        for _ in range(len(FILTER_MODES)):
            seen.append(tree.filter_mode)
            tree._cycle_filter(1)
        self.assertEqual(seen, list(FILTER_MODES))

    def test_copy_text_is_the_entry_content(self):
        tree = self.make()
        by_id = {flat.entry_id: flat.node for flat in tree.filtered_nodes}
        self.assertEqual(tree.get_entry_copy_text(by_id["u1"]), "first question")
        self.assertIsNone(tree.get_entry_copy_text(by_id["s1"]) or None)

    def test_tool_result_rows_show_the_call_that_produced_them(self):
        roots = build_tree()
        call = message("c1", "u2", "assistant", "")
        call["entry"]["message"]["content"] = [
            {"type": "toolCall", "id": "tc1", "name": "read", "arguments": {"path": os.path.expanduser("~/notes.txt")}}
        ]
        call["entry"]["message"]["stopReason"] = "toolUse"
        result = message("r1", "c1", "toolResult", "")
        result["entry"]["message"] = {
            "role": "toolResult",
            "toolCallId": "tc1",
            "toolName": "read",
            "content": [{"type": "text", "text": "notes"}],
        }
        call["children"].append(result)
        roots[0]["children"][1]["children"] = [call]
        tree = self.make(roots, leaf="r1", filter_mode="all")
        row = next(flat for flat in tree.filtered_nodes if flat.entry_id == "r1")
        self.assertIn("[read: ~/notes.txt]", tree._entry_display_text(row.node, False))

    def test_render_marks_the_selected_row_and_counts_entries(self):
        tree = self.make(leaf="a1")
        lines = tree.render(100)
        selected = [line for line in lines if "›" in line]
        self.assertEqual(len(selected), 1)
        self.assertIn("(3/5)", lines[-1])

    def test_render_of_an_empty_tree(self):
        tree = self.make(filter_mode="labeled-only")
        lines = tree.render(100)
        self.assertIn("No entries found", lines[0])
        self.assertIn("(0/0)", lines[1])

    def test_rows_are_truncated_to_the_terminal_width(self):
        tree = self.make()
        for line in tree.render(40):
            self.assertLessEqual(visible_width(line), 40)


class TreeKeyTest(unittest.TestCase):
    def setUp(self):
        self.theme = load_theme("dark")
        self.tree = TreeList(build_tree(), "a1", 20, self.theme)

    def ids(self):
        return [flat.entry_id for flat in self.tree.filtered_nodes]

    def test_up_and_down_move_and_wrap(self):
        self.tree.selected_index = 0
        self.tree.handle_key("up", {})
        self.assertEqual(self.tree.selected_index, len(self.ids()) - 1)
        self.tree.handle_key("down", {})
        self.assertEqual(self.tree.selected_index, 0)

    def test_left_and_right_page(self):
        self.tree.max_visible_lines = 2
        self.tree.selected_index = 0
        self.tree.handle_key("right", {})
        self.assertEqual(self.tree.selected_index, 2)
        self.tree.handle_key("right", {})
        self.assertEqual(self.tree.selected_index, 4, "paging clamps at the last row")
        self.tree.handle_key("left", {})
        self.assertEqual(self.tree.selected_index, 2)
    def test_ctrl_left_folds_and_ctrl_right_unfolds(self):
        self.tree.selected_index = next(i for i, f in enumerate(self.tree.filtered_nodes) if f.entry_id == "s1")
        self.tree.handle_key("left", {"modifiers": 5})
        self.assertIn("s1", self.tree.folded_nodes)
        self.tree.handle_key("right", {"modifiers": 5})
        self.assertNotIn("s1", self.tree.folded_nodes)

    def test_typing_searches_and_backspace_edits_the_query(self):
        self.tree.handle_key("char", {"char": "q"})
        self.tree.handle_key("char", {"char": "u"})
        self.assertEqual(self.tree.get_search_query(), "qu")
        self.tree.handle_key("backspace", {})
        self.assertEqual(self.tree.get_search_query(), "q")

    def test_escape_clears_the_search_before_closing(self):
        closed = []
        self.tree.on_cancel = lambda: closed.append(True)
        self.tree.handle_key("char", {"char": "q"})
        self.tree.handle_key("escape", {})
        self.assertEqual(self.tree.get_search_query(), "")
        self.assertEqual(closed, [])
        self.tree.handle_key("escape", {})
        self.assertEqual(closed, [True])

    def test_filter_keys(self):
        self.tree.handle_key("ctrl+u", {})
        self.assertEqual(self.tree.filter_mode, "user-only")
        self.tree.handle_key("ctrl+u", {})
        self.assertEqual(self.tree.filter_mode, "default")
        self.tree.handle_key("ctrl+d", {})
        self.assertEqual(self.tree.filter_mode, "default")

    def test_enter_reports_the_selected_entry(self):
        picked = []
        self.tree.on_select = picked.append
        self.tree.selected_index = 0
        self.tree.handle_key("enter", {})
        self.assertEqual(picked, [self.ids()[0]])


class TreeSelectorTest(unittest.TestCase):
    def setUp(self):
        self.theme = load_theme("dark")

    def make(self, **kwargs):
        selected = []
        closed = []
        selector = TreeSelector(
            build_tree(),
            "a1",
            40,
            self.theme,
            selected.append,
            lambda: closed.append(True),
            initial_filter_mode="default",
        )
        return selector, selected, closed

    def test_escape_closes_without_an_explicit_on_close(self):
        """The host only passes on_cancel; escape has to close the selector anyway."""
        closed = []
        selector = TreeSelector(
            build_tree(), "a1", 40, self.theme, lambda entry_id: None, lambda: closed.append(True), None
        )
        selector.handle_key("escape", {})
        self.assertEqual(closed, [True])

    def test_escape_closes_an_empty_tree(self):
        closed = []
        selector = TreeSelector([], None, 40, self.theme, lambda entry_id: None, lambda: closed.append(True), None)
        selector.handle_key("escape", {})
        self.assertEqual(closed, [True])

    def test_chrome_renders_title_help_and_borders(self):
        selector, _, _ = self.make()
        lines = selector.render(100)
        self.assertTrue(any("Session Tree" in line for line in lines))
        self.assertTrue(any("Type to search:" in line for line in lines))
        plain = [strip_escapes(line) for line in lines]
        borders = [line for line in plain if line and set(line) == {"─"}]
        self.assertEqual(len(borders), 3)
        for line in lines:
            self.assertLessEqual(visible_width(line), 100)

    def test_help_lines_use_the_reference_key_hints(self):
        selector, _, _ = self.make()
        help_text = " ".join(selector._help_lines(120))
        self.assertIn("↑/↓ move", help_text)
        self.assertIn("ctrl+x copy", help_text)
        self.assertIn("filters ctrl+d/t/u/l/a", help_text)
        self.assertIn("cycle ctrl+o/shift+ctrl+o", help_text)

    def test_label_editing_routes_through_the_callback(self):
        selector, _, _ = self.make()
        labels = []
        selector.on_label_change = lambda entry_id, label: labels.append((entry_id, label))
        selector.tree.selected_index = next(i for i, f in enumerate(selector.tree.filtered_nodes) if f.entry_id == "u1")
        selector.handle_key("char", {"char": "L"})
        self.assertIsNotNone(selector.label_input)
        for char in "hi":
            selector.handle_key("char", {"char": char})
        selector.handle_key("enter", {})
        self.assertIsNone(selector.label_input)
        self.assertEqual(labels, [("u1", "hi")])
        self.assertEqual(selector.tree.flat_nodes[2].node["label"], "hi")

    def test_clearing_the_label_input_removes_the_label(self):
        selector, _, _ = self.make()
        labels = []
        selector.on_label_change = lambda entry_id, label: labels.append(label)
        selector.tree.update_node_label("u1", "keep")
        selector.tree.selected_index = next(i for i, f in enumerate(selector.tree.filtered_nodes) if f.entry_id == "u1")
        selector.handle_key("char", {"char": "L"})
        self.assertEqual(selector.label_input.text, "keep")
        for _ in range(4):
            selector.handle_key("backspace", {})
        selector.handle_key("enter", {})
        self.assertEqual(labels, [None])
    def test_copy_forwards_the_selected_text(self):
        selector, _, _ = self.make()
        copied = []
        selector.on_copy_text = copied.append
        selector.tree.selected_index = next(i for i, f in enumerate(selector.tree.filtered_nodes) if f.entry_id == "u1")
        selector.handle_key("ctrl+x", {})
        self.assertEqual(copied, ["first question"])


class LabelInputTest(unittest.TestCase):
    def test_typing_backspace_and_arrows(self):
        theme = load_theme("dark")
        entry = LabelInput("u1", None, theme)
        for char in "abc":
            entry.handle_key("char", {"char": char})
        entry.handle_key("left", {})
        entry.handle_key("backspace", {})
        self.assertEqual(entry.text, "ac")
        entry.handle_key("right", {})
        entry.handle_key("char", {"char": "z"})
        self.assertEqual(entry.text, "acz")

    def test_submit_trims_and_treats_blank_as_removal(self):
        theme = load_theme("dark")
        submitted = []
        entry = LabelInput("u1", "  spaced  ", theme)
        entry.on_submit = lambda entry_id, label: submitted.append((entry_id, label))
        entry.handle_key("enter", {})
        self.assertEqual(submitted, [("u1", "spaced")])

        blank = LabelInput("u1", None, theme)
        blank.on_submit = lambda entry_id, label: submitted.append((entry_id, label))
        blank.handle_key("char", {"char": " "})
        blank.handle_key("enter", {})
        self.assertEqual(submitted[-1], ("u1", None))


class VisibleWidthTest(unittest.TestCase):
    def test_ignores_escape_sequences(self):
        theme = load_theme("dark")
        styled = theme.fg("accent", "user: ") + "hello"
        self.assertEqual(visible_width(styled), 11)
        self.assertEqual(visible_width(""), 0)


if __name__ == "__main__":
    unittest.main()