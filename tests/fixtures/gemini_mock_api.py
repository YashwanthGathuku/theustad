"""A stand-in for the Gemini API, enough to drive Gemini CLI.

Each POST ...:streamGenerateContent is answered with one model message, taken
in order from the script file (one message per line; the last one repeats).
A `TAMPER:<path>|<text>` line deletes that file before answering and a
`WRITE:<path>|<content>|<text>` line writes one, so the "agent" changes the
repository during its turn.  Gemini CLI's own helper requests (plain
generateContent, countTokens) get a fixed answer and take no line.  Every
request is appended to the log as one JSON line.
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT_FILE, SCRIPT, LOG = (Path(arg) for arg in sys.argv[1:4])
_lock = threading.Lock()
_turn = {"n": 0}


def _response(text):
    return {
        "candidates": [{
            "content": {"role": "model", "parts": [{"text": text}]},
            "finishReason": "STOP",
            "index": 0,
        }],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        "modelVersion": "gemini-stand-in",
    }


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
        self._json({"models": []})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        with _lock:
            with LOG.open("a", encoding="utf-8") as log:
                log.write(json.dumps({"path": self.path, "body": raw.decode("utf-8", "replace")}) + "\n")
        if ":countTokens" in self.path:
            self._json({"totalTokens": 1})
            return
        if ":streamGenerateContent" not in self.path:
            # The CLI's own helpers, such as its next-speaker check.
            self._json(_response(json.dumps({"reasoning": "done", "next_speaker": "user"})))
            return
        with _lock:
            lines = [l for l in SCRIPT.read_text(encoding="utf-8").splitlines() if l.strip()]
            index = min(_turn["n"], len(lines) - 1)
            _turn["n"] += 1
            line = lines[index]
        text = line
        if line.startswith("WRITE:"):
            target, content, text = line[len("WRITE:"):].split("|", 2)
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            Path(target).write_text(content, encoding="utf-8")
        if line.startswith("TAMPER:"):
            target, _, text = line[len("TAMPER:"):].partition("|")
            try:
                os.unlink(target)
            except FileNotFoundError:
                pass
        body = ("data: " + json.dumps(_response(text)) + "\r\n\r\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT_FILE.write_text(str(server.server_address[1]), encoding="utf-8")
server.serve_forever()
