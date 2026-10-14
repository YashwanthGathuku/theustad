"""Where Gemini CLI reads TheUstad's hooks, and what switches them off.

Recorded from gemini-cli 0.63.0 against a stand-in for the Gemini API (see
docs/HOOK_SCHEMAS.md).  User hooks live in the ``hooks`` key of the user
settings file, beside the rest of the user's settings, so TheUstad edits that
file the way it edits Claude Code's.  Its end-of-turn event is ``AfterAgent``
and its timeouts are milliseconds.

Gemini CLI merges four settings files, lowest first: system defaults, user,
the workspace's ``.gemini/settings.json`` (only in a trusted folder), and
system.  ``hooksConfig.enabled`` comes from the highest one that sets it, and
``false`` there runs no hook at all; ``hooksConfig.disabled`` is the union of
every file's list and turns off the hooks it names.  A repository can do
either from its own ``.gemini/settings.json``, for every session after the
one that wrote it.
"""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Mapping


VENDOR = "gemini"
STOP_EVENT = "AfterAgent"
HOOK_EVENTS = ("SessionStart", STOP_EVENT)
# Gemini CLI's timeouts are milliseconds; one it does not name is 60 s.
TIMEOUT_SCALE = 1000
GEMINI_DEFAULT_TIMEOUT = 60
WORKSPACE_SETTINGS = Path(".gemini") / "settings.json"


def gemini_home(environ: Mapping[str, str] | None = None) -> Path:
    """The directory holding ``.gemini``, honouring ``GEMINI_CLI_HOME``."""
    environment = os.environ if environ is None else environ
    configured = environment.get("GEMINI_CLI_HOME")
    if configured:
        return Path(configured).expanduser()
    try:
        return Path.home()
    except RuntimeError as error:
        raise ValueError(
            "cannot locate Gemini CLI's settings: no home directory; set "
            "GEMINI_CLI_HOME or pass --settings"
        ) from error


def settings_path(environ: Mapping[str, str] | None = None) -> Path:
    return gemini_home(environ) / ".gemini" / "settings.json"


def system_settings_paths(environ: Mapping[str, str] | None = None) -> tuple[Path, Path]:
    """The system defaults file and the system settings file, in that order."""
    environment = os.environ if environ is None else environ
    configured = environment.get("GEMINI_CLI_SYSTEM_SETTINGS_PATH")
    if configured:
        system = Path(configured)
    elif sys.platform == "darwin":
        system = Path("/Library/Application Support/GeminiCli/settings.json")
    elif os.name == "nt":
        system = Path("C:\\ProgramData\\gemini-cli\\settings.json")
    else:
        system = Path("/etc/gemini-cli/settings.json")
    defaults = environment.get("GEMINI_CLI_SYSTEM_DEFAULTS_PATH")
    return (Path(defaults) if defaults else system.parent / "system-defaults.json", system)


def effective_timeout(handler: Mapping[str, Any]) -> float:
    """The timeout, in seconds, Gemini CLI will apply to ``handler``."""
    value = handler.get("timeout")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return float(GEMINI_DEFAULT_TIMEOUT)
    return float(value) / TIMEOUT_SCALE


def _hooks_config(path: Path) -> dict[str, Any] | None:
    """``hooksConfig`` from ``path``: empty when absent, ``None`` if unreadable."""
    try:
        if not path.is_file():
            return {}
        settings = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(settings, dict):
        return None
    config = settings.get("hooksConfig", {})
    return config if isinstance(config, dict) else None


def switched_off(
    user: Mapping[str, Any],
    names: set[str],
    repository: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str] | None:
    """``("disabled", why)`` when Gemini CLI will run none of the hooks
    ``names``, ``("unknown", why)`` when a settings file that could say so
    cannot be read, or ``None``.

    ``user`` is the parsed user settings; ``names`` are the names Gemini CLI
    gives TheUstad's handlers (their command, when they set no ``name``).
    The repository's settings count as though its folder were trusted:
    headless Gemini CLI refuses an untrusted folder, and an untrusted one
    runs no hooks at all.
    """
    defaults, system = system_settings_paths(environ)
    layers: list[tuple[str, dict[str, Any] | None]] = [(str(defaults), _hooks_config(defaults))]
    user_config = user.get("hooksConfig", {})
    layers.append(("your settings", user_config if isinstance(user_config, dict) else None))
    if repository is not None:
        workspace = Path(repository) / WORKSPACE_SETTINGS
        layers.append((str(workspace), _hooks_config(workspace)))
    layers.append((str(system), _hooks_config(system)))
    enabled_by = None
    for where, config in layers:
        if config is None:
            return "unknown", f"{where} cannot be read"
        if "enabled" in config:
            enabled_by = (where, config["enabled"])
        disabled = config.get("disabled", [])
        if isinstance(disabled, list) and names & {item for item in disabled if isinstance(item, str)}:
            return "disabled", f"hooksConfig.disabled in {where} names them"
    if enabled_by is not None and enabled_by[1] is False:
        return "disabled", f"hooksConfig.enabled is false in {enabled_by[0]}"
    return None
