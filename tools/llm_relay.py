#!/usr/bin/env python3
"""Log the requests a client sends, then forward them to the real server.

Sits between tau and llama.cpp so the TUI's request can be compared with the print
mode's. Responses stream straight through.

  python3 tools/llm_relay.py --port 8081 --to http://localhost:8080 --out /tmp/relay.json
"""

import argparse
import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"to": None, "out": None, "lock": threading.Lock()}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length)
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = None
        if parsed is not None and STATE["out"]:
            with STATE["lock"]:
                with open(STATE["out"], "w", encoding="utf-8") as handle:
                    json.dump(parsed, handle, indent=2)
        request = urllib.request.Request(STATE["to"] + self.path, data=body,
                                         headers={"content-type": "application/json"})
        try:
            upstream = urllib.request.urlopen(request)
        except Exception as error:  # noqa: BLE001 - relay any failure back to the client
            self.send_response(502)
            self.end_headers()
            self.wfile.write(str(error).encode())
            return
        self.send_response(upstream.status)
        self.send_header("content-type", upstream.headers.get("content-type", "text/event-stream"))
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        while True:
            chunk = upstream.read(1)
            if not chunk:
                break
            self.wfile.write(b"1\r\n" + chunk + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--to", default="http://localhost:8080")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    STATE["to"] = args.to.rstrip("/")
    STATE["out"] = args.out
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever,
                     daemon=True).start()
    print(f"relay {args.port} -> {args.to}", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()