"""A stand-in for the Anthropic Messages API, enough to drive `claude -p`.

Each POST /v1/messages that offers tools (the agent's turn) is answered with
one assistant message, taken in order from the script file (one message per
line; the last one repeats).  A `TAMPER:<path>|<text>` line deletes that file
before answering, so the "agent" tampers with the repository during its
turn.  A request that offers no tools (titles, summaries and other helpers
Claude Code asks for beside the turn) gets a fixed answer and takes no line.
Every request body is appended to the log as one JSON line.
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


PORT_FILE, SCRIPT, LOG = (Path(arg) for arg in sys.argv[1:4])
_lock = threading.Lock()
_turn = {"n": 0}


def _next_line():
    lines = [line for line in SCRIPT.read_text().splitlines() if line]
    with _lock:
        line = lines[min(_turn["n"], len(lines) - 1)]
        _turn["n"] += 1
    if line.startswith("TAMPER:"):
        target, _, text = line[len("TAMPER:"):].partition("|")
        Path(target).unlink(missing_ok=True)
        return text
    return line


def _events(text, model):
    message = {
        "id": "msg_standin", "type": "message", "role": "assistant", "model": model,
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    return [
        ("message_start", {"type": "message_start", "message": message}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        helper = not body.get("tools") or "count_tokens" in self.path
        with LOG.open("a", encoding="utf-8") as log:
            log.write(json.dumps({"path": self.path, "helper": helper,
                                  "body": raw.decode("utf-8", "replace")}) + "\n")
        if "count_tokens" in self.path:
            return self._json({"input_tokens": 1})
        text = "Fix the parser" if helper else _next_line()
        model = body.get("model", "claude-standin")
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for name, data in _events(text, model):
                self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()
            return
        return self._json({
            "id": "msg_standin", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    def do_GET(self):
        self._json({"data": [], "has_more": False})

    def _json(self, value):
        payload = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT_FILE.write_text(str(server.server_address[1]))
server.serve_forever()
