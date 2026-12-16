#!/usr/bin/env python3
"""Compare the port's TUI against tau-node by replaying the same session in both.

Why a session file instead of a prompt: asking a model to render something makes
the two runs differ in content, so a diff shows the model, not the renderer. This
writes one session file, points both builds at it, and captures the resulting
screen from each. Anything that differs is a rendering difference.

It found the missing markdown tables and blockquotes, the unnumbered diffs, and
the overlays without chrome.

Usage:
  python3 tools/tui_compare.py --snippet notes.md      # render that markdown
  python3 tools/tui_compare.py --send '/tree\r'       # then drive the UI (escapes decoded)
  python3 tools/tui_compare.py --show                 # print both screens
  python3 tools/tui_compare.py --rows 60 --keep       # keep the scratch dirs

Scratch state lives under /tmp/tau-compare-* and is removed afterwards unless
--keep. Both builds get their own agent directory, so neither reads the real
~/.tau/agent; models.json and auth.json are copied into it when they exist.

Exit status is 0 when the screens match and 1 when they differ, so it can gate
other scripts. Known acceptable differences: the port draws its borders at full
width where the reference stops one column short, which shifts one character of
row truncation.
"""

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS_DIR)
from pty_capture import capture  # noqa: E402
from screen_emul import Screen, strip_ansi  # noqa: E402

DEFAULT_NODE = os.path.expanduser("~/.tau/agent/bin/tau-node")
DEFAULT_PORT = os.path.expanduser("~/.tau/agent/bin/tau")
AGENT_DIR = os.path.expanduser("~/.tau/agent")
COLS = 120

USAGE = {
    "input": 4,
    "output": 11,
    "cacheRead": 0,
    "cacheWrite": 0,
    "reasoning": 0,
    "totalTokens": 15,
    "cost": {
        "input": 0.0,
        "output": 0.0,
        "cacheRead": 0.0,
        "cacheWrite": 0.0,
        "total": 0.0,
        "totalFromCacheWrite": 0.0,
    },
}


def scratch_root() -> str:
    return tempfile.mkdtemp(prefix="tau-compare-")


def write_session(root: str, text: str, session_id: str = "compare", packages: dict | None = None, session_file: str | None = None):
    """A session with one user message and one assistant message holding `text`,
    or a copy of an existing session file when ``session_file`` is given.

    ``packages`` maps build name ("node"/"port") to an extension path written into
    that build's settings.json ``packages``.

    Returns (project, node agent dir, port agent dir).
    """
    project = os.path.join(root, "project")
    os.makedirs(project, exist_ok=True)
    with open(os.path.join(project, "a.txt"), "w") as handle:
        handle.write("alpha\nbeta\ngamma\n")

    entries = [
        {
            "type": "session",
            "version": 3,
            "id": session_id,
            "timestamp": "2026-12-13T00:00:00.000Z",
            "cwd": project,
        },
        {
            "type": "message",
            "id": "u1",
            "parentId": None,
            "timestamp": "2026-12-13T00:00:00.000Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "show"}], "timestamp": 1},
        },
        {
            "type": "message",
            "id": "a1",
            "parentId": "u1",
            "timestamp": "2026-12-13T00:00:01.000Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
                "stopReason": "stop",
                "usage": USAGE,
                "api": "openai-completions",
                "provider": "local-llama-cpp",
                "model": "llama-cpp-ti",
                "durationMs": 10,
                "thinkingLevel": "high",
                "timestamp": 1,
            },
        },
    ]
    if session_file is not None:
        with open(session_file) as handle:
            entries = [json.loads(line) for line in handle if line.strip()]
        for entry in entries:
            if entry.get("type") == "session":
                entry["cwd"] = project

    agent_dirs = []
    for name in ("node", "port"):
        agent_dir = os.path.join(root, f"agent-{name}")
        session_dir = os.path.join(agent_dir, "sessions", "--" + project.lstrip("/").replace("/", "-") + "--")
        os.makedirs(session_dir, exist_ok=True)
        settings = {
            "theme": "dark",
            "tuiMode": "fullscreen",
            "defaultProvider": "local-llama-cpp",
            "defaultModel": "llama-cpp-ti",
            "quietStartup": True,
            "terminal": {"showTerminalProgress": False},
        }
        if packages and packages.get(name):
            settings["packages"] = [packages[name]]
        with open(os.path.join(agent_dir, "settings.json"), "w") as handle:
            json.dump(settings, handle, indent=2)
        for file_name in ("models.json", "auth.json"):
            source = os.path.join(AGENT_DIR, file_name)
            if os.path.exists(source):
                shutil.copy(source, agent_dir)
        with open(os.path.join(session_dir, "2026-12-13T00-00-00-000Z_compare.jsonl"), "w") as handle:
            for entry in entries:
                handle.write(json.dumps(entry) + "\n")
        agent_dirs.append(agent_dir)
    return project, agent_dirs[0], agent_dirs[1]


def normalize(text: str) -> list:
    """Drop ANSI, BEL and trailing padding so only content differs."""
    out = []
    for line in text.split("\n"):
        line = re.sub(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[\x40-\x7e]", "", line)
        out.append(line.replace("\x07", "").rstrip())
    return out


def screen_of(binary: str, agent_dir: str, project: str, rows: int, send: str) -> str:
    environment = dict(os.environ)
    environment["TAU_CODING_AGENT_DIR"] = agent_dir
    environment["PTA_CAPTURE_CWD"] = project
    script = f"""
import os, sys
sys.path.insert(0, {TOOLS_DIR!r})
from pty_capture import capture
from screen_emul import Screen, strip_ansi
out = capture({binary!r}, ["--continue"], {rows}, {COLS}, 5.0, 10.0, {send!r}, None, False)
screen = Screen({rows}, {COLS})
screen.feed(out.decode("utf-8", errors="replace"))
print(strip_ansi(screen.text()))
"""
    result = subprocess.run([sys.executable, "-c", script], env=environment, capture_output=True, text=True, timeout=180)
    return result.stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--snippet", help="file whose contents become the assistant message")
    parser.add_argument("--text", help="assistant message text (overrides --snippet)")
    parser.add_argument("--send", default="", help="bytes to type after the session loads, e.g. '/tree\\r'")
    parser.add_argument("--rows", type=int, default=40)
    parser.add_argument("--node", default=DEFAULT_NODE)
    parser.add_argument("--port", default=DEFAULT_PORT)
    parser.add_argument("--show", action="store_true", help="print both screens instead of a diff")
    parser.add_argument("--keep", action="store_true", help="keep the scratch directory")
    parser.add_argument("--from-session", help="replay an existing session JSONL instead of a synthesized message")
    parser.add_argument("--packages-node", help="extension path written into the node build's settings packages")
    parser.add_argument("--packages-port", help="extension path written into the port's settings packages")
    args = parser.parse_args()
    if not os.path.isfile(args.node):
        parser.error(
            f"node binary not found: {args.node}. The Node build of tau has been removed; "
            "pass --node <path> if you have a build elsewhere."
        )
    # Shell arguments are literal, so decode the escapes the way pty_capture does.
    send = args.send.encode("utf-8").decode("unicode_escape") if args.send else ""

    if args.text is not None:
        text = args.text
    elif args.snippet:
        with open(args.snippet) as handle:
            text = handle.read()
    else:
        text = "# Heading\n\nparagraph\n\n- one\n  - nested\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n"

    root = scratch_root()
    try:
        project, node_agent, port_agent = write_session(
            root, text,
            packages={"node": args.packages_node, "port": args.packages_port},
            session_file=args.from_session,
        )
        node = normalize(screen_of(args.node, node_agent, project, args.rows, send))
        port = normalize(screen_of(args.port, port_agent, project, args.rows, send))
    finally:
        if args.keep:
            print(f"[kept {root}]", file=sys.stderr)
        else:
            shutil.rmtree(root, ignore_errors=True)

    if args.show:
        print("=== node")
        print("\n".join(node))
        print("=== port")
        print("\n".join(port))
        return 0

    diff = list(difflib.unified_diff(node, port, "tau-node", "port", lineterm="", n=2))
    if not diff:
        print("IDENTICAL")
        return 0
    print("\n".join(diff))
    return 1


if __name__ == "__main__":
    sys.exit(main())