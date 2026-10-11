"""TheUstad's GitHub Copilot CLI hooks: where they live, and whether they run.

Copilot CLI loads every ``*.json`` file in ``$COPILOT_HOME/hooks``
(``~/.copilot`` by default) as user-level hooks, and accepts Claude Code's
shape for them, so TheUstad keeps its handlers in a file of its own there and
reuses :mod:`claudesettings` with the ``copilot`` vendor.  Recorded from
copilot 1.0.95:

- A user hook needs no folder trust and runs in prompt mode (``-p``) too.
- ``disableAllHooks`` turns off only the hooks of the file that sets it, so
  a repository's ``.github/copilot/settings.json`` cannot turn this one off;
  only the file itself can.
- A handler with no timeout gets 30 seconds, and ``timeoutSec`` wins over
  ``timeout`` when both are set.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Mapping


VENDOR = "copilot"
FILE_NAME = "theustad.json"
# What Copilot CLI applies to a command hook that names no timeout.
COPILOT_DEFAULT_COMMAND_TIMEOUT = 30


def copilot_home(environ: Mapping[str, str] | None = None) -> Path:
    environment = os.environ if environ is None else environ
    configured = environment.get("COPILOT_HOME")
    if configured:
        return Path(configured).expanduser()
    try:
        return Path.home() / ".copilot"
    except RuntimeError as error:
        raise ValueError(
            "cannot locate Copilot CLI's settings: no home directory; set "
            "COPILOT_HOME or pass --settings"
        ) from error


def hooks_path(environ: Mapping[str, str] | None = None) -> Path:
    """The hooks file TheUstad owns in Copilot CLI's user hooks directory."""
    return copilot_home(environ) / "hooks" / FILE_NAME


def _usable(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value > 0
    )


def effective_timeout(handler: Mapping[str, Any]) -> float:
    """The timeout Copilot CLI will actually apply to ``handler``."""
    for key in ("timeoutSec", "timeout"):
        if key in handler:
            value = handler[key]
            return float(value) if _usable(value) else float(COPILOT_DEFAULT_COMMAND_TIMEOUT)
    return float(COPILOT_DEFAULT_COMMAND_TIMEOUT)


def disabled(settings: Mapping[str, Any]) -> bool:
    """Whether the file turns its own hooks off."""
    return settings.get("disableAllHooks") is True
