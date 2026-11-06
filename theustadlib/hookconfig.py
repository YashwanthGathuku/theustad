"""Fingerprints of the host settings that decide whether TheUstad's hooks run.

The repository's own host settings are protected inputs already
(``enrollment.HOST_SETTINGS_PATTERNS``): an edit to them is restored and
reported.  The settings that matter most live outside the repository -- the
user's and the machine's -- and TheUstad does not own them, so it cannot put
them back.  What it can do is notice: SessionStart records a fingerprint of
each one, and Stop refuses to verify a session in which any of them changed
(``HOOK_CONFIG``).  A change between sessions is reported at the next
SessionStart, since a hook that was switched off cannot report anything
itself.

Only the parts that govern hooks are hashed where a file mixes them with
other settings (a theme or a model choice changing mid-session is not a
reason to refuse a verdict).  Files that hold nothing but hooks are hashed
whole.  A file that cannot be parsed is hashed as raw bytes, so a broken
file is still a changed file.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from . import claudesettings, codexsettings, copilotsettings, geminisettings, groksettings

HOOK_CONFIG = "HOOK_CONFIG"
SESSION_FILE = "hook_config.json"
REPOSITORY_FILE = "hook_config_last.json"
ABSENT = "absent"

# Keys of a Claude Code settings file that decide which hooks run.
CLAUDE_KEYS = ("hooks", "disableAllHooks", "allowManagedHooksOnly", "enabledPlugins")
# Keys of a Gemini CLI settings file that decide which hooks run.
GEMINI_KEYS = ("hooks", "hooksConfig")

Selector = Callable[[bytes], str]


def _digest(text: str | bytes) -> str:
    data = text.encode("utf-8") if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


def _whole(data: bytes) -> str:
    return _digest(data)


def _json_keys(keys: tuple[str, ...]) -> Selector:
    def select(data: bytes) -> str:
        try:
            value = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "raw:" + _digest(data)
        if not isinstance(value, dict):
            return "raw:" + _digest(data)
        chosen = {key: value[key] for key in keys if key in value}
        return _digest(json.dumps(chosen, sort_keys=True, separators=(",", ":")))

    return select


def _toml_table(name: str) -> Selector:
    """The ``[name]`` table of a TOML file; the whole file before Python 3.11."""

    def select(data: bytes) -> str:
        try:
            import tomllib
        except ModuleNotFoundError:
            return "raw:" + _digest(data)
        try:
            document = tomllib.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            return "raw:" + _digest(data)
        return _digest(
            json.dumps(document.get(name), sort_keys=True, separators=(",", ":"), default=str)
        )

    return select


@dataclass(frozen=True)
class Source:
    path: Path
    select: Selector


def claude_managed_paths() -> tuple[Path, ...]:
    """Where an administrator's managed Claude Code settings live."""
    if sys.platform == "darwin":
        return (Path("/Library/Application Support/ClaudeCode/managed-settings.json"),)
    if os.name == "nt":
        return (Path("C:/Program Files/ClaudeCode/managed-settings.json"),)
    return (Path("/etc/claude-code/managed-settings.json"),)


def _claude_sources(environ: Mapping[str, str] | None) -> list[Source]:
    sources = []
    try:
        sources.append(Source(claudesettings.user_settings_path(environ), _json_keys(CLAUDE_KEYS)))
    except ValueError:
        pass
    sources.extend(Source(path, _json_keys(CLAUDE_KEYS)) for path in claude_managed_paths())
    return sources


def _gemini_sources(environ: Mapping[str, str] | None) -> list[Source]:
    sources = []
    try:
        sources.append(Source(geminisettings.settings_path(environ), _json_keys(GEMINI_KEYS)))
    except ValueError:
        pass
    sources.extend(
        Source(path, _json_keys(GEMINI_KEYS))
        for path in geminisettings.system_settings_paths(environ)
    )
    return sources


def _codex_sources(environ: Mapping[str, str] | None) -> list[Source]:
    try:
        home = codexsettings.codex_home(environ)
    except ValueError:
        return []
    return [
        Source(codexsettings.hooks_path(environ), _whole),
        Source(home / "config.toml", _toml_table("hooks")),
    ]


def _copilot_sources(environ: Mapping[str, str] | None) -> list[Source]:
    try:
        directory = copilotsettings.hooks_path(environ).parent
    except ValueError:
        return []
    # Copilot CLI loads every JSON file there, so a new one counts as well.
    files = {copilotsettings.hooks_path(environ)}
    try:
        files.update(path for path in directory.glob("*.json") if path.is_file())
    except OSError:
        pass
    return [Source(path, _whole) for path in sorted(files)]


def _grok_sources(environ: Mapping[str, str] | None) -> list[Source]:
    sources = []
    try:
        sources.append(Source(groksettings.hooks_path(environ), _whole))
        sources.extend(
            Source(Path(root) / ".grok-plugin" / "plugin.json", _whole)
            for root in groksettings.plugin_paths(environ)
        )
    except ValueError:
        pass
    # Grok Build also runs Claude Code's settings hooks.
    return sources + _claude_sources(environ)


_SOURCES: dict[str, Callable[[Mapping[str, str] | None], list[Source]]] = {
    "claude": _claude_sources,
    codexsettings.VENDOR: _codex_sources,
    copilotsettings.VENDOR: _copilot_sources,
    geminisettings.VENDOR: _gemini_sources,
    groksettings.VENDOR: _grok_sources,
}


def sources(vendor: str, environ: Mapping[str, str] | None = None) -> list[Source]:
    builder = _SOURCES.get(vendor)
    return builder(environ) if builder is not None else []


def _read(path: Path) -> bytes | None:
    try:
        if not path.is_file():
            return None
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        # Present but unreadable: still a state worth telling apart.
        return b"\0unreadable"


def fingerprint(vendor: str, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """``{path: digest}`` for every settings file that governs ``vendor``'s hooks."""
    result: dict[str, str] = {}
    for source in sources(vendor, environ):
        data = _read(source.path)
        result[str(source.path)] = ABSENT if data is None else source.select(data)
    return result


def changed(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """Paths whose fingerprint differs, including ones present on one side only."""
    return sorted(
        path
        for path in set(before) | set(after)
        if before.get(path, ABSENT) != after.get(path, ABSENT)
    )


def to_json(vendor: str, prints: Mapping[str, str]) -> dict[str, Any]:
    return {"vendor": vendor, "files": dict(sorted(prints.items()))}


def summary_digest(prints: Mapping[str, str]) -> str:
    """One digest over a whole fingerprint, for verdict records."""
    return _digest(json.dumps(dict(sorted(prints.items())), separators=(",", ":")))


HOOK_CONFIG_FEEDBACK = (
    "TheUstad verdict: TAMPERED ({reason})\n"
    "Settings that decide whether TheUstad's hooks run changed during this "
    "session: {paths}\n"
    "TheUstad does not own these files and has not changed them back. The "
    "session cannot be verified; the owner should review the change and "
    "start a new session."
)

HOOK_CONFIG_BETWEEN = (
    "TheUstad: settings that decide whether its hooks run changed since the "
    "last session in this repository: {paths}. If you did not make this "
    "change, sessions in between may have run without TheUstad; check them "
    "with `theustad.py status`."
)
