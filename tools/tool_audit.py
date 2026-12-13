#!/usr/bin/env python3
"""Ask a live model to use each tool and report what it says about it.

The question this answers is not "does the tool return the right bytes" but "can the
model actually drive it, and does it think the output is usable". A tool that works but
reads badly in the transcript is a tool the model will route around, which is how `sed`
ends up reading files instead of `read`.

Each case runs in its own throwaway session against a fixture directory, in `--mode json`
so the tool calls and their results are visible alongside the model's own words.

  python3 tools/tool_audit.py --model local-llama-cpp/llama-cpp-ti
  python3 tools/tool_audit.py --only read,grep --agent-dir ~/.tau/agent
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

TAU = os.path.expanduser("~/tau-py/.venv/bin/tau")

# One case per tool the model is actually offered. `prompt` asks for the tool by name and
# then for a verdict; `setup` prepares the fixture directory the case runs in.
CASES = [
    {
        "tool": "read",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\nbeta\ngamma\n"),
        "prompt": ("Use the read tool to read a.txt. Then in one short sentence: did the "
                   "tool work, and was its output easy to work with?"),
    },
    {
        "tool": "bash",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\n"),
        "prompt": ("Use the bash tool to run `pwd`. Then in one short sentence: did the tool "
                   "work, and was its output easy to work with?"),
    },
    {
        "tool": "grep",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\nbeta needle\ngamma\n"),
        "prompt": ("Use the grep tool to find the word needle in a.txt. Then in one short "
                   "sentence: did the tool work, and was its output easy to work with?"),
    },
    {
        "tool": "write",
        "setup": lambda d: None,
        "prompt": ("Use the write tool to create notes.txt containing the single line hello. "
                   "Then in one short sentence: did the tool work?"),
    },
    {
        "tool": "replace",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\nbeta\ngamma\n"),
        "prompt": ("Read a.txt with the read tool, then use the replace tool to change the "
                   "second line to BETTA. Then in one short sentence: did the tools work, and "
                   "were the anchors easy to use?"),
    },
    {
        "tool": "replace_match",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\nbeta\ngamma\n"),
        "prompt": ("Read a.txt with the read tool, then use replace_match to turn the word "
                   "gamma into GAMMA. Then in one short sentence: did the tools work?"),
    },
    {
        "tool": "insert",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\ngamma\n"),
        "prompt": ("Read a.txt with the read tool, then use the insert tool to add a line "
                   "beta between the two existing lines. Then in one short sentence: did the "
                   "tools work?"),
    },
    {
        "tool": "copy",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\nbeta\ngamma\n"),
        "prompt": ("Read a.txt with the read tool, then use the copy tool to duplicate the "
                   "second line right after itself. Then in one short sentence: did the tools "
                   "work?"),
    },
    {
        "tool": "move",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\nbeta\ngamma\n"),
        "prompt": ("Read a.txt with the read tool, then use the move tool to swap the first "
                   "and last lines. Then in one short sentence: did the tools work?"),
    },
    {
        "tool": "undo_last_change",
        "setup": lambda d: open(os.path.join(d, "a.txt"), "w").write("alpha\nbeta\ngamma\n"),
        "prompt": ("Read a.txt with the read tool, change the second line to BETTA with the "
                   "replace tool, then undo that change with undo_last_change. Then in one "
                   "short sentence: did all three work?"),
    },
]


def run_case(case, agent_dir, model, timeout):
    project = tempfile.mkdtemp(prefix="tau-audit-")
    case["setup"](project)
    environment = dict(os.environ)
    environment["TAU_CODING_AGENT_DIR"] = agent_dir
    argv = [TAU, "--mode", "json", "--no-session", "--no-mcp", "--model", model,
            "-p", case["prompt"]]
    try:
        result = subprocess.run(argv, cwd=project, env=environment, capture_output=True,
                                text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"case": case["tool"], "error": "timed out"}
    finally:
        shutil.rmtree(project, ignore_errors=True)

    calls, verdict, header = [], [], None
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "tool_execution_start":
            calls.append({"name": event.get("toolName"), "args": event.get("args")})
        elif event.get("type") == "tool_execution_end":
            if calls:
                calls[-1]["isError"] = bool(event.get("isError"))
                content = (event.get("result") or {}).get("content") or []
                calls[-1]["result"] = " ".join(
                    block.get("text", "") for block in content if isinstance(block, dict))[:400]
        elif event.get("type") == "header":
            header = event
    message = [line for line in result.stdout.splitlines() if '"message"' in line]
    for line in reversed(message):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = event.get("message") or {}
        if payload.get("role") != "assistant":
            continue
        for block in payload.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                verdict.append(block.get("text", ""))
        if verdict:
            break
    return {
        "case": case["tool"],
        "calls": calls,
        "used": case["tool"] in [call["name"] for call in calls],
        "errors": [call["name"] for call in calls if call.get("isError")],
        "verdict": "\n".join(reversed(verdict)).strip(),
        "stderr": result.stderr.strip()[:300],
        "exit": result.returncode,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="local-llama-cpp/llama-cpp-ti")
    parser.add_argument("--agent-dir", default=os.path.expanduser("~/.tau/agent"))
    parser.add_argument("--only", default=None, help="comma-separated tool names")
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--json", action="store_true", help="dump the raw results")
    args = parser.parse_args()

    only = set(args.only.split(",")) if args.only else None
    results = []
    for case in CASES:
        if only and case["tool"] not in only:
            continue
        print(f"--- {case['tool']}", file=sys.stderr, flush=True)
        results.append(run_case(case, args.agent_dir, args.model, args.timeout))

    if args.json:
        print(json.dumps(results, indent=2))
        return
    for result in results:
        print(f"\n=== {result['case']}")
        if result.get("error"):
            print(f"  {result['error']}")
            continue
        print(f"  called: {'yes' if result['used'] else 'NO'}   "
              f"calls: {[c['name'] for c in result['calls']]}   errors: {result['errors']}")
        for call in result["calls"]:
            print(f"    {call['name']}({json.dumps(call.get('args'))[:90]})")
        print(f"  model says: {result['verdict'] or '(no text)'}")
        if result["stderr"]:
            print(f"  stderr: {result['stderr']}")


if __name__ == "__main__":
    main()