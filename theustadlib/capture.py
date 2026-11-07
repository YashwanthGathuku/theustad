"""Record the payloads a host really sends to its hooks (F10).

TheUstad's adapters parse each host's hook payloads.  For Codex, Copilot,
Gemini CLI and Grok Build the fixtures were recorded from the real binaries;
for Claude Code they are still taken from its documentation
(docs/HOOK_SCHEMAS.md).  ``theustad.py capture`` closes that gap without
risk: installed as an extra hook beside TheUstad's own, it writes each
payload to ``$THEUSTAD_HOME/captures/<vendor>/`` and exits 0 with no output,
so the host carries on as if it were not there.

What it writes is redacted while keeping every key and every value's type,
so a capture can be committed as a fixture: free text (the assistant's last
message, prompts, tool input and output) becomes a placeholder string, the
session id becomes a fixed one, and the home directory in any path becomes
``~``.  ``--raw`` keeps everything, for a capture that stays on the machine.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__, enrollment

# Keys whose values are what someone typed or a model wrote.
FREE_TEXT = frozenset(
    {
        "last_assistant_message",
        "lastAssistantMessage",
        "prompt",
        "user_prompt",
        "userPrompt",
        "message",
        "tool_input",
        "toolInput",
        "tool_response",
        "toolResponse",
        "tool_output",
        "toolOutput",
        "content",
        "text",
        "reason",
        "transcript",
    }
)
IDENTIFIERS = frozenset({"session_id", "sessionId", "thread_id", "threadId", "turn_id", "turnId"})
REDACTED_ID = "redacted-session-id"


def _placeholder(value: Any) -> Any:
    if isinstance(value, str):
        return f"<redacted {len(value)} chars>" if value else ""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return 0
    if isinstance(value, list):
        return [_placeholder(item) for item in value]
    if isinstance(value, dict):
        return {key: _placeholder(item) for key, item in value.items()}
    return "<redacted>"


def _home_paths(value: str, home: str) -> str:
    if home and home != os.sep and home in value:
        return value.replace(home, "~")
    return value


def _identifiers(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in IDENTIFIERS and isinstance(item, str) and item:
                found.add(item)
            found |= _identifiers(item)
    elif isinstance(value, list):
        for item in value:
            found |= _identifiers(item)
    return found


def redact(value: Any, home: str | None = None, ids: set[str] | None = None) -> Any:
    """``value`` with free text, identifiers and the home directory masked.

    A session id also turns up inside paths (the transcript is named after
    it), so every occurrence is masked, not only the field itself.
    """
    if home is None:
        home = os.environ.get("HOME") or str(Path.home())
    if ids is None:
        ids = _identifiers(value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in FREE_TEXT:
                result[key] = _placeholder(item)
            elif key in IDENTIFIERS and isinstance(item, str) and item:
                result[key] = REDACTED_ID
            else:
                result[key] = redact(item, home, ids)
        return result
    if isinstance(value, list):
        return [redact(item, home, ids) for item in value]
    if isinstance(value, str):
        for identifier in ids:
            value = value.replace(identifier, REDACTED_ID)
        return _home_paths(value, home)
    return value


def directory(vendor: str) -> Path:
    return enrollment.home() / "captures" / (vendor or "unknown")


def record(vendor: str, event: str | None, text: str, *, raw: bool = False) -> Path:
    """Write one capture and return where it went."""
    try:
        payload: Any = json.loads(text)
        parsed = True
    except ValueError:
        payload, parsed = text, False
    if isinstance(payload, dict) and not event:
        event = payload.get("hook_event_name") or payload.get("hookEventName")
    entry = {
        "vendor": vendor,
        "event": event,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "theustad_version": __version__,
        "redacted": not raw,
        "parsed": parsed,
        "payload": payload if raw else (redact(payload) if parsed else "<redacted unparsed>"),
    }
    target = directory(vendor)
    target.mkdir(parents=True, exist_ok=True)
    try:
        target.chmod(0o700)
    except OSError:
        pass
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    path = target / f"{stamp}-{event or 'event'}-{os.getpid()}.json"
    path.write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def main(vendor: str, event: str | None, *, raw: bool = False) -> int:
    """The hook command: never block, never print to stdout."""
    try:
        record(vendor, event, sys.stdin.read(), raw=raw)
    except Exception as error:  # a capture must never change what the host does
        print(f"TheUstad capture failed: {error!r}", file=sys.stderr)
    return 0
