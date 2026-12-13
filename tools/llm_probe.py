#!/usr/bin/env python3
"""Record what tau sends to an OpenAI-compatible endpoint, then answer with a canned reply.

Point a scratch models.json at this server to inspect the tool declarations and system
prompt without involving a model. Replies are plain SSE so the client's streaming path
is exercised.

  python3 tools/llm_probe.py --port 8099 --out /tmp/probe.json
  python3 tools/llm_probe.py --tool-call bash '{"command": "ls"}'
"""

import argparse
import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"out": None, "tool_call": None, "text": "ok", "requests": []}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        STATE["requests"].append(body)
        if STATE["out"]:
            with open(STATE["out"], "w", encoding="utf-8") as handle:
                json.dump(body, handle, indent=2)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        if STATE["tool_call"]:
            name, arguments = STATE["tool_call"]
            chunks = [
                {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                 "function": {"name": name, "arguments": ""}}]},
                {"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]},
            ]
            finish = "tool_calls"
        else:
            chunks = [{"content": STATE["text"]}]
            finish = "stop"
        for delta in chunks:
            payload = {"id": "chatcmpl-probe", "object": "chat.completion.chunk", "created": 0,
                       "model": "probe", "choices": [{"index": 0, "delta": delta}]}
            self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
        self.wfile.write(b"data: " + json.dumps({"id": "chatcmpl-probe", "object": "chat.completion.chunk",
                                                 "created": 0, "model": "probe",
                                                 "choices": [{"delta": {}, "finish_reason": finish}]}).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--out", default=None)
    parser.add_argument("--tool-call", nargs=2, metavar=("NAME", "ARGS_JSON"))
    parser.add_argument("--text", default="ok")
    args = parser.parse_args()
    STATE["out"] = args.out
    STATE["text"] = args.text
    if args.tool_call:
        STATE["tool_call"] = (args.tool_call[0], args.tool_call[1])
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"listening on {args.port}", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()