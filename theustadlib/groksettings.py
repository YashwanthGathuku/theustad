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

import json
import math
import os
from pathlib import Path
from typing import Any, Mapping


VENDOR = "grok"
# TheUstad's Grok Build plugin runs the same handlers from Grok's plugin
# directory; ``.grok-plugin/plugin.json`` names this vendor.
PLUGIN_VENDOR = "grok-plugin"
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


def _runs_theustad(root: Path) -> bool:
    """Whether ``root`` holds TheUstad's Grok plugin manifest."""
    try:
        manifest = json.loads(
            (root / ".grok-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    return (
        isinstance(manifest, dict)
        and manifest.get("name") == "theustad"
        and PLUGIN_VENDOR in json.dumps(manifest.get("hooks"))
    )


def plugin_paths(environ: Mapping[str, str] | None = None) -> list[Path]:
    """Where TheUstad's Grok plugin is installed: the plugins Grok's registry
    lists, and its user plugin folder, which Grok trusts without asking.

    Whether Grok has it enabled and trusted is Grok's to say:
    ``grok plugin list`` and ``grok inspect``.
    """
    home = grok_home(environ)
    candidates: list[Path] = []
    try:
        registry = json.loads(
            (home / "installed-plugins" / "registry.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        registry = {}
    repos = registry.get("repos") if isinstance(registry, dict) else None
    for entry in repos.values() if isinstance(repos, dict) else ():
        if not isinstance(entry, dict):
            continue
        path, plugins = entry.get("path"), entry.get("plugins")
        if isinstance(path, str) and path and isinstance(plugins, dict) and "theustad" in plugins:
            candidates.append(Path(path))
    candidates.extend(
        manifest.parent.parent
        for manifest in sorted((home / "plugins").glob("*/.grok-plugin/plugin.json"))
    )
    return [path for path in candidates if _runs_theustad(path)]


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


def manifest_timeout(root: Path) -> float | None:
    """The lowest timeout Grok Build applies to the hooks TheUstad's plugin
    manifest under ``root`` declares, or None when it declares none."""
    try:
        manifest = json.loads(
            (Path(root) / ".grok-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    hooks = manifest.get("hooks") if isinstance(manifest, dict) else None
    timeouts: list[float] = []
    for event in HOOK_EVENTS:
        groups = hooks.get(event) if isinstance(hooks, dict) else None
        for group in groups if isinstance(groups, list) else ():
            handlers = group.get("hooks") if isinstance(group, dict) else None
            for handler in handlers if isinstance(handlers, list) else ():
                if isinstance(handler, dict):
                    timeouts.append(effective_timeout(handler))
    return min(timeouts) if timeouts else None
