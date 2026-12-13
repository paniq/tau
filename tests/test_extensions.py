"""The extension runtime: event bus, discovery rules, and activation."""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

from tau.extensions.bus import EventBus
from tau.extensions.loader import (
    _discover_in_dir,
    _resolve_extension_entries,
    discover_extension_paths,
    load_extensions,
)


class EventBusTest(unittest.TestCase):
    def test_handlers_receive_the_event_and_arguments(self):
        bus = EventBus()
        seen = []
        bus.on("tick", lambda event, extra: seen.append((event, extra)))
        bus.emit("tick", {"type": "tick"}, 42)
        self.assertEqual(seen, [({"type": "tick"}, 42)])

    def test_non_none_results_are_collected(self):
        bus = EventBus()
        bus.on("replace", lambda event: None)
        bus.on("replace", lambda event: {"content": ["new"]})
        self.assertEqual(bus.emit("replace", {}), [{"content": ["new"]}])

    def test_unsubscribe_stops_delivery(self):
        bus = EventBus()
        calls = []
        unsubscribe = bus.on("tick", lambda event: calls.append(event))
        bus.emit("tick", 1)
        unsubscribe()
        bus.emit("tick", 2)
        self.assertEqual(calls, [1])

    def test_clear_drops_every_handler(self):
        bus = EventBus()
        bus.on("tick", lambda event: None)
        bus.clear()
        self.assertEqual(bus.handlers("tick"), [])

    def test_no_handlers_is_not_an_error(self):
        self.assertEqual(EventBus().emit("nothing", {}), [])


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tau-ext-disc-")
        self.cwd = os.path.join(self.tmp, "cwd")
        self.agent_dir = os.path.join(self.tmp, "agent")
        os.makedirs(self.cwd)
        os.makedirs(self.agent_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, path, body="def activate(api):\n    pass\n"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(body)
        return path

    def test_a_directory_with_index_py_resolves_to_that_file(self):
        index = self.write(os.path.join(self.cwd, ".tau", "extensions", "mine", "index.py"))
        self.assertEqual(_resolve_extension_entries(os.path.dirname(index)), [index])

    def test_a_manifest_lists_its_entries(self):
        base = os.path.join(self.cwd, ".tau", "extensions", "manifested")
        first = self.write(os.path.join(base, "one.py"))
        second = self.write(os.path.join(base, "two.py"))
        with open(os.path.join(base, "tau-extension.json"), "w") as handle:
            handle.write('{"extensions": ["one.py", "two.py", "missing.py"]}')
        self.assertEqual(_resolve_extension_entries(base), [first, second])

    def test_without_an_index_or_manifest_every_top_level_py_is_used(self):
        directory = os.path.join(self.cwd, ".tau", "extensions", "loose")
        self.write(os.path.join(directory, "b.py"))
        self.write(os.path.join(directory, "a.py"))
        self.write(os.path.join(directory, "notes.txt"))
        found = _discover_in_dir(directory)
        self.assertEqual([os.path.basename(path) for path in found], ["a.py", "b.py"])

    def test_missing_directories_discover_nothing(self):
        self.assertEqual(_discover_in_dir(os.path.join(self.cwd, "nope")), [])

    def test_packages_from_settings_are_resolved_against_the_agent_dir(self):
        target = os.path.join(self.agent_dir, "pkgs", "ext")
        index = self.write(os.path.join(target, "index.py"))
        settings = SimpleNamespace(get=lambda key: ["pkgs/ext"] if key == "packages" else None)
        paths = discover_extension_paths(settings, self.cwd, self.agent_dir)
        self.assertEqual([os.path.realpath(path) for path in paths], [os.path.realpath(index)])

    def test_a_commented_package_line_is_skipped(self):
        self.write(os.path.join(self.agent_dir, "pkgs", "ext", "index.py"))
        settings = SimpleNamespace(get=lambda key: ["#pkgs/ext"] if key == "packages" else None)
        self.assertEqual(discover_extension_paths(settings, self.cwd, self.agent_dir), [])

    def test_a_missing_package_path_is_skipped(self):
        settings = SimpleNamespace(get=lambda key: ["../nowhere"] if key == "packages" else None)
        self.assertEqual(discover_extension_paths(settings, self.cwd, self.agent_dir), [])

    def test_duplicates_are_collapsed(self):
        index = self.write(os.path.join(self.cwd, ".tau", "extensions", "mine", "index.py"))
        settings = SimpleNamespace(get=lambda key: [index] if key == "packages" else None)
        paths = discover_extension_paths(settings, self.cwd, self.agent_dir)
        self.assertEqual(len(paths), 1)


class RecordingHost:
    """The little of ExtensionHost that load_extensions touches."""

    def __init__(self):
        self._extensions = []
        self.tools = {}
        self.commands = {}

    def register_tool(self, tool):
        self.tools[tool["name"]] = tool

    def register_command(self, name, options):
        self.commands[name] = options


class ActivationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tau-ext-act-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, body):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as handle:
            handle.write(body)
        return path

    def test_activate_receives_an_api_and_the_tool_is_registered(self):
        path = self.write(
            "ext.py",
            """
def activate(api):
    api.register_tool({"name": "demo", "execute": lambda *args: "ran"})
    api.register_command("demo", {"description": "d", "handler": lambda a, c: None})
""",
        )
        host = RecordingHost()
        loaded = load_extensions([path], host)
        self.assertEqual(len(loaded), 1)
        self.assertIn("demo", host.tools)
        self.assertIn("demo", host.commands)

    def test_a_module_without_activate_is_skipped(self):
        path = self.write("noop.py", "VALUE = 1\n")
        host = RecordingHost()
        self.assertEqual(load_extensions([path], host), [])

    def test_a_broken_extension_does_not_stop_the_others(self):
        broken = self.write("broken.py", "raise RuntimeError('boom')\n")
        good = self.write(
            "good.py",
            """
def activate(api):
    api.register_tool({"name": "fine", "execute": lambda *args: None})
""",
        )
        host = RecordingHost()
        loaded = load_extensions([broken, good], host)
        self.assertEqual(len(loaded), 1)
        self.assertIn("fine", host.tools)

    def test_a_failing_activate_is_reported_and_skipped(self):
        path = self.write("bad.py", "def activate(api):\n    raise RuntimeError('nope')\n")
        host = RecordingHost()
        self.assertEqual(load_extensions([path], host), [])

    def test_setup_is_an_alias_for_activate(self):
        path = self.write(
            "alias.py",
            """
def setup(api):
    api.register_tool({"name": "aliased", "execute": lambda *args: None})
""",
        )
        host = RecordingHost()
        self.assertEqual(len(load_extensions([path], host)), 1)
        self.assertIn("aliased", host.tools)


if __name__ == "__main__":
    unittest.main()