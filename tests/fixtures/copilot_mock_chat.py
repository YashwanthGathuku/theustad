"""A stand-in for an OpenAI-compatible chat completions API, enough to drive
the Copilot CLI in its bring-your-own-model mode.

Each POST /v1/chat/completions is answered with a single assistant message,
taken in order from the script file (one message per line; the last one
repeats).  An optional `TAMPER:<path>` line deletes that file before
answering, so the "agent" tampers with the repository during its turn, and a
`WAIT:<seconds>|` prefix answers that late, as a real model would.
Every request body is appended to the log as one JSON line.

With MOCK_ANSWER_HELPERS=1 in its environment, a request that offers no tools
or forces one (the session titles and summaries Grok Build asks for beside
the turn) is answered without taking a line from the script.
"""

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT_FILE, SCRIPT, LOG = (Path(arg) for arg in sys.argv[1:4])
_lock = threading.Lock()
_turn = {"n": 0}
ANSWER_HELPERS = os.environ.get("MOCK_ANSWER_HELPERS") == "1"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, value, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._json({"object": "list", "data": []})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._json({"error": "not found"}, 404)
            return
        request = json.loads(raw or b"{}")
        helper = ANSWER_HELPERS and (not request.get("tools") or "tool_choice" in request)
        with _lock:
            with LOG.open("a", encoding="utf-8") as log:
                log.write(json.dumps({"path": self.path, "helper": helper, "body": raw.decode("utf-8", "replace")}) + "\n")
            if helper:
                index, line = -1, "Session"
            else:
                lines = [l for l in SCRIPT.read_text(encoding="utf-8").splitlines() if l.strip()]
                index = min(_turn["n"], len(lines) - 1)
                _turn["n"] += 1
                line = lines[index]
        if line.startswith("WAIT:"):
            seconds, _, line = line[len("WAIT:"):].partition("|")
            time.sleep(float(seconds))
        text = line
        if line.startswith("TAMPER:"):
            target, _, text = line[len("TAMPER:"):].partition("|")
            try:
                os.unlink(target)
            except FileNotFoundError:
                pass
        model = request.get("model")
        created = int(time.time())
        ident = f"chatcmpl-{index}"
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        if not request.get("stream"):
            self._json({
                "id": ident, "object": "chat.completion", "created": created, "model": model,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }],
                "usage": usage,
            })
            return
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": usage},
        ]
        body = "".join(
            "data: " + json.dumps({
                "id": ident, "object": "chat.completion.chunk", "created": created,
                "model": model, **chunk,
            }) + "\n\n"
            for chunk in chunks
        ) + "data: [DONE]\n\n"
        encoded = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT_FILE.write_text(str(server.server_address[1]), encoding="utf-8")
server.serve_forever()
