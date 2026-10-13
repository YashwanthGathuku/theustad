"""Where Grok Build reads TheUstad's own hooks.

Recorded from grok 1.0.52 against a stand-in model (see docs/HOOK_SCHEMAS.md).
Grok loads every ``*.json`` file in ``$GROK_HOME/hooks`` as global hooks,
which need no folder trust, so TheUstad writes a file of its own there and
edits nothing of the user's.

Grok does not wait for ``SessionStart`` hooks: the turn's first model request
can go out before one has started.  It does wait for ``UserPromptSubmit``,
which may block the prompt, so TheUstad takes its baseline there, before the
agent can act, and installs no ``SessionStart`` handler at all.

Grok also keeps a list of the interactive sessions it has open, which
TheUstad reads to tell a ``/clear`` from a fresh start (``open_sessions``).
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Mapping


VENDOR = "grok"
BASELINE_EVENT = "UserPromptSubmit"
HOOK_EVENTS = (BASELINE_EVENT, "Stop")
FILE_NAME = "theustad.json"
OPEN_SESSIONS_NAME = "active_sessions.json"
# What Grok gives a UserPromptSubmit handler that names no timeout; its Stop
# default is 600 s, so the lower one bounds both.
GROK_DEFAULT_TIMEOUT = 30


def grok_home(environ: Mapping[str, str] | None = None) -> Path:
    environment = os.environ if environ is None else environ
    configured = environment.get("GROK_HOME")
    if configured:
        return Path(configured).expanduser()
    try:
        return Path.home() / ".grok"
    except RuntimeError as error:
        raise ValueError(
            "cannot locate Grok Build's settings: no home directory; set "
            "GROK_HOME or pass --settings"
        ) from error


def hooks_path(environ: Mapping[str, str] | None = None) -> Path:
    return grok_home(environ) / "hooks" / FILE_NAME


def effective_timeout(handler: Mapping[str, Any]) -> float:
    """The timeout, in seconds, Grok Build will apply to ``handler``."""
    value = handler.get("timeout")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return float(GROK_DEFAULT_TIMEOUT)
    return float(value)


def open_sessions_path(environ: Mapping[str, str] | None = None) -> Path:
    return grok_home(environ) / OPEN_SESSIONS_NAME


def open_sessions(environ: Mapping[str, str] | None = None) -> frozenset[str] | None:
    """The sessions Grok Build lists as open, while the Grok holding them runs.

    Grok lists every interactive session from the moment it opens until its
    tab is closed or Grok quits, with the pid and start time of its process.
    A ``/clear`` or ``/new`` leaves the session before it on the list.  A
    Grok that was killed leaves its sessions there too, so an entry counts
    only while its process runs.  Prompt-mode sessions are never listed, and
    no list at all means no interactive session is open.

    ``None`` when the list cannot be read, so the caller can fail closed.
    """
    try:
        entries = json.loads(open_sessions_path(environ).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset()
    except (OSError, ValueError):
        return None
    if not isinstance(entries, list):
        return None
    found = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        session_id, pid = entry.get("session_id"), entry.get("pid")
        if (
            not isinstance(session_id, str)
            or isinstance(pid, bool)
            or not isinstance(pid, int)
            or pid <= 0
        ):
            return None
        if _running(pid, entry.get("pid_start")):
            found.add(session_id)
    return frozenset(found)


def _running(pid: int, start: object) -> bool:
    """Whether ``pid`` is still the process Grok recorded.

    On Linux Grok records the process's start time as ``/proc`` gives it, so
    a reused pid is told apart.  Elsewhere a live pid counts, which errs
    towards holding a new session back.  Off POSIX, where ``os.kill`` would
    end the process rather than probe it, every listed session counts.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        if Path("/proc/self/stat").exists():
            return False
        stat = None
    except (OSError, ValueError):
        return True
    if stat is not None:
        fields = stat[stat.rfind(")") + 2 :].split()
        if not fields:
            return True
        if fields[0] == "Z":  # killed, and not yet reaped
            return False
        if isinstance(start, bool) or not isinstance(start, int) or len(fields) < 20:
            return True
        return fields[19] == str(start)
    if os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True
