"""Where Grok Build reads TheUstad's own hooks.

Recorded from grok 1.0.52 against a stand-in model (see docs/HOOK_SCHEMAS.md).
Grok loads every ``*.json`` file in ``$GROK_HOME/hooks`` as global hooks,
which need no folder trust, so TheUstad writes a file of its own there and
edits nothing of the user's.

Grok does not wait for ``SessionStart`` hooks: the turn's first model request
can go out before one has started.  It does wait for ``UserPromptSubmit``,
which may block the prompt, so TheUstad takes its baseline there, before the
agent can act, and installs no ``SessionStart`` handler at all.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Mapping


VENDOR = "grok"
BASELINE_EVENT = "UserPromptSubmit"
HOOK_EVENTS = (BASELINE_EVENT, "Stop")
FILE_NAME = "theustad.json"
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
