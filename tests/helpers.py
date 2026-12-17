"""Shared fixtures for the hashline-edit-pro extension tests.

The extension lives in ``extensions/hashline-edit-pro`` (a directory name that is not a
valid Python identifier), so it is loaded as a package under a stable synthetic name.
Its state directory is redirected to a temporary one through ``TAU_HASHLINE_DIR`` so
tests never touch ``~/.config``.
"""

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest

from . import ROOT

EXTENSION_DIR = os.path.join(ROOT, "extensions", "hashline-edit-pro")
PACKAGE_NAME = "hashline_under_test"


def load_extension():
    """Import the extension package once and hand back its top-level module."""
    if PACKAGE_NAME in sys.modules:
        return sys.modules[PACKAGE_NAME]
    index = os.path.join(EXTENSION_DIR, "index.py")
    spec = importlib.util.spec_from_file_location(
        PACKAGE_NAME, index, submodule_search_locations=[EXTENSION_DIR]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except ModuleNotFoundError as error:
        # exec_module failed midway, leaving a half-built package in sys.modules. Drop it
        # so the next attempt starts clean, and name the missing dependency instead of
        # letting later tests see AttributeError on an incomplete module.
        sys.modules.pop(PACKAGE_NAME, None)
        for name in [n for n in sys.modules if n.startswith(PACKAGE_NAME + ".")]:
            del sys.modules[name]
        raise ModuleNotFoundError(
            f"Could not load the hashline-edit-pro extension: missing dependency {error.name!r}. "
            "Run the suite in the project venv (.venv/bin/python3 -m unittest discover), "
            "or install the dependency into this environment."
        ) from error
    return module


class _RecordingAPI:
    """Minimal stand-in for ``ExtensionAPI``: records what the extension registers."""

    def __init__(self, tools):
        self._tools = tools
        self.commands = {}
        self.events = {}
        self.active_tools = None

    @property
    def name(self):
        return "test"

    def on(self, event, handler):
        self.events.setdefault(event, []).append(handler)
        return lambda: None

    def register_tool(self, tool):
        self._tools[tool["name"]] = tool

    def register_command(self, name, options):
        self.commands[name] = options

    def get_active_tools(self):
        return list(self._tools)

    def set_active_tools(self, tool_names):
        self.active_tools = list(tool_names)

    def notify(self, message, level="info"):
        pass

    def get_flag(self, name):
        return None


class ExtensionTestCase(unittest.TestCase):
    """Base class: temporary state directory, isolated hash store and anchor registry."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tau-hashline-test-")
        self.state_dir = os.path.join(self.tmp, "state")
        self.cwd = os.path.join(self.tmp, "work")
        os.makedirs(self.state_dir)
        os.makedirs(self.cwd)
        self._saved_env = {
            name: os.environ.get(name)
            for name in ("TAU_HASHLINE_DIR", "HOME", "XDG_CONFIG_HOME")
        }
        os.environ["TAU_HASHLINE_DIR"] = self.state_dir
        self.ext = load_extension()
        self._reset_extension_state()

    def tearDown(self):
        self._reset_extension_state()
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _reset_extension_state(self):
        self.ext.anchor_registry.reset_registry_for_tests()
        store = self.ext.hash_store
        with store._cache_lock:
            store._snapshot_cache.clear()
            if store._cached_db is not None:
                store._cached_db.close()
            store._cached_db = None

    def write_file(self, name, content):
        path = os.path.join(self.cwd, name)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        return path

    def read_file(self, name):
        with open(os.path.join(self.cwd, name), "r", encoding="utf-8", newline="") as handle:
            return handle.read()

    def ctx(self):
        return {"cwd": self.cwd}

    def tool(self, name):
        """Activate the extension against a recording API and return one tool by name."""
        registered = {}
        api = _RecordingAPI(registered)
        self.ext.activate(api)
        if name not in registered:
            self.fail(f"tool {name!r} was not registered (have {sorted(registered)})")
        return registered[name]

    def text_of(self, result):
        blocks = getattr(result, "content", result)
        return "".join(block.text for block in blocks if getattr(block, "text", None))