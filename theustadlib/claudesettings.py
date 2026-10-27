"""Install TheUstad's Claude Code hooks in user settings, and only there.

Hook mode keeps invocation authority in user-level configuration: a project's
own ``.claude/settings.json`` is part of the repository the agent edits. This
module edits the user file safely -- it refuses to rewrite a file it cannot
parse, keeps a backup, writes atomically, and touches no handler but its own.
"""

from __future__ import annotations

import copy
import json
import math
import os
import shlex
import shutil
import stat
from pathlib import Path
from typing import Any, Mapping

from . import geminisettings, groksettings
from .verifier import is_python_interpreter


HOOK_EVENTS = ("SessionStart", "Stop")
# What every installed hook passes its interpreter. -E ignores PYTHON*
# variables: a host started with PYTHONPATH into the repository would let it
# shadow json, or any module TheUstad imports, with one that exits 0 before
# TheUstad runs. -s leaves out the user's site-packages for the same reason.
# Not -I, which also drops the script's directory, where theustadlib lives.
INTERPRETER_FLAGS = ("-E", "-s")
# One ceiling for every enrolled repository. Enrollment holds each verifier
# deadline, plus its margin, below it, so an installed handler can never be
# cancelled by the host while a verifier is still entitled to run -- and the
# installed hooks need no update when another repository is enrolled.
HANDLER_TIMEOUT = 3600
# What Claude Code applies to a command hook that names no timeout of its own.
CLAUDE_DEFAULT_COMMAND_TIMEOUT = 600
BACKUP_SUFFIX = ".theustad-backup"
# The events at which each host's handlers take the baseline and judge the
# turn, by the names its settings use: Gemini CLI's turn ends with
# AfterAgent, and Grok Build waits for UserPromptSubmit, not SessionStart.
_HOST_EVENTS = {
    geminisettings.VENDOR: geminisettings.HOOK_EVENTS,
    groksettings.VENDOR: groksettings.HOOK_EVENTS,
}
# Hosts whose timeouts are not seconds.
_TIMEOUT_SCALE = {geminisettings.VENDOR: geminisettings.TIMEOUT_SCALE}
PLUGIN_VENDOR = "claude-plugin"
_CLI_NAME = "theustad.py"


def user_settings_path(environ: Mapping[str, str] | None = None) -> Path:
    """Claude Code's user settings file, honouring ``CLAUDE_CONFIG_DIR``."""
    environment = os.environ if environ is None else environ
    configured = environment.get("CLAUDE_CONFIG_DIR")
    if configured:
        return Path(configured).expanduser() / "settings.json"
    try:
        home = Path.home()
    except RuntimeError as error:
        # Windows raises when neither USERPROFILE nor HOME is set; a hook or
        # enrollment launched with a minimal environment is not an error.
        raise ValueError(
            "cannot locate Claude Code's settings: no home directory; set "
            "CLAUDE_CONFIG_DIR or pass --settings"
        ) from error
    return home / ".claude" / "settings.json"


# The key Claude Code records TheUstad's plugin under: name@marketplace.
PLUGIN_KEY = "theustad@theustad"


def plugin_installs(
    environ: Mapping[str, str] | None = None,
) -> list[tuple[Path, bool | None]]:
    """TheUstad's Claude Code plugin installs, from Claude Code's own record,
    each with whether user settings enable it: True or False where
    ``enabledPlugins`` says so, None where it does not say."""
    settings_path = user_settings_path(environ)
    try:
        record = json.loads(
            (settings_path.parent / "plugins" / "installed_plugins.json").read_text(
                encoding="utf-8"
            )
        )
    except (OSError, ValueError):
        return []
    try:
        enabled = read_settings(settings_path).get("enabledPlugins")
    except (OSError, ValueError, UnicodeDecodeError):
        enabled = None
    if not isinstance(enabled, dict):
        enabled = {}
    plugins = record.get("plugins") if isinstance(record, dict) else None
    found = []
    for key, installs in plugins.items() if isinstance(plugins, dict) else ():
        if not isinstance(key, str) or key != PLUGIN_KEY:
            continue
        for install in installs if isinstance(installs, list) else ():
            path = install.get("installPath") if isinstance(install, dict) else None
            if isinstance(path, str) and (
                Path(path) / ".claude-plugin" / "plugin.json"
            ).is_file():
                state = enabled.get(key)
                found.append((Path(path), state if isinstance(state, bool) else None))
    return found


def in_plugin_cache(path: Path, environ: Mapping[str, str] | None = None) -> bool:
    """Whether ``path`` lives in Claude Code's plugin cache.

    That directory is versioned and replaced whenever the plugin updates, so
    nothing that outlives the plugin -- a settings hook above all -- may point
    into it.
    """
    try:
        cache = user_settings_path(environ).parent / "plugins" / "cache"
        Path(path).resolve().relative_to(cache.resolve())
    except ValueError:
        return False
    return True


def host_events(vendor: str = "claude") -> tuple[str, ...]:
    """The settings keys ``vendor``'s TheUstad handlers are installed under."""
    return _HOST_EVENTS.get(vendor, HOOK_EVENTS)


def handler_event(handler: Any, vendor: str = "claude") -> str | None:
    """The event a settings handler runs TheUstad for, or ``None``.

    ``vendor`` is the agent the handler serves: Codex reads hooks in the same
    shape, and each agent's handlers are told apart by it.
    """
    if not isinstance(handler, dict) or handler.get("type") != "command":
        return None
    command = handler.get("command")
    if not isinstance(command, str):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if len(argv) < 4 or argv[-3:-1] != ["hook", vendor]:
        return None
    if Path(argv[-4]).name != _CLI_NAME:
        return None
    return argv[-1] if argv[-1] in host_events(vendor) else None


def effective_timeout(handler: Mapping[str, Any]) -> float:
    """The timeout Claude Code will actually apply to ``handler``.

    A handler that names none, or names something unusable, gets the host's
    command-hook default -- not "no limit".
    """
    value = handler.get("timeout")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return float(CLAUDE_DEFAULT_COMMAND_TIMEOUT)
    return float(value)


def _inside(path: str, directory: str) -> bool:
    """Whether ``path``, or what it links to, lies under ``directory``."""
    root = Path(os.path.realpath(directory))
    for candidate in {os.path.abspath(path), os.path.realpath(path)}:
        try:
            Path(candidate).relative_to(root)
        except ValueError:
            continue
        return True
    return False


# The keys ``handler`` writes, and those a host adds that only set its
# timeout: Copilot CLI reads ``timeoutSec`` before ``timeout``.
_HANDLER_KEYS = frozenset({"type", "command", "timeout"})
_VENDOR_HANDLER_KEYS = {"copilot": frozenset({"timeoutSec"})}


def runnable(
    handler: Mapping[str, Any],
    repository: str | os.PathLike[str] | None = None,
    vendor: str = "claude",
) -> bool:
    """Whether a TheUstad settings handler will start, and start TheUstad.

    One that cannot start is worse than none: a missing interpreter exits
    127, which Claude Code treats as a non-blocking failure, so the stop goes
    through unverified.

    It has to be the command ``install-hooks`` writes, running code the
    repository under test cannot supply. Claude Code runs hooks in that
    repository, so a relative ``theustad.py`` -- or a relative interpreter,
    or a ``PATH`` entry such as ``.`` -- names whatever file the repository
    puts there, and a stub that exits 0 then answers for TheUstad. With
    ``repository`` given, a handler running from inside it does not count
    either: the agent being verified can edit that file.
    """
    # Exactly the keys ``handler`` writes, too. Any other can change whether
    # or how the host runs it: Claude Code never runs a lifecycle hook that
    # sets ``if``, does not wait for an ``async`` one and runs ``args`` in
    # place of the command line, and Copilot CLI has commands of its own.
    if not isinstance(handler, Mapping) or handler.get("type") != "command":
        return False
    if set(handler) - _HANDLER_KEYS - _VENDOR_HANDLER_KEYS.get(vendor, frozenset()):
        return False
    try:
        argv = shlex.split(handler["command"])
    except (KeyError, TypeError, ValueError):
        return False
    # Exactly the shape ``handler`` writes: the interpreter, its
    # INTERPRETER_FLAGS, theustad.py. Any other flag there can stop it
    # running -- ``python -c pass theustad.py ...`` runs only ``pass`` -- or
    # let the environment decide what it imports, and anything but Python
    # there never runs it at all.
    guarded = None
    if len(argv) > 4 and argv[:2] == ["test", "-e"] and argv[3] == "&&":
        guarded, argv = argv[2], argv[4:]  # the guard `command` writes for unbounded hosts
    flags = len(INTERPRETER_FLAGS)
    if (
        len(argv) != flags + 5
        or not is_python_interpreter(argv[0])
        or tuple(argv[1 : flags + 1]) != INTERPRETER_FLAGS
        or argv[flags + 2 : flags + 4] != ["hook", vendor]
    ):
        return False
    interpreter, cli = argv[0], argv[flags + 1]
    if guarded is not None and guarded != cli:
        return False
    if not os.path.isabs(interpreter):
        if os.path.dirname(interpreter):
            return False
        interpreter = shutil.which(interpreter) or ""
    if not (os.path.isabs(interpreter) and os.path.isabs(cli)):
        return False
    if not (
        os.path.isfile(interpreter)
        and os.access(interpreter, os.X_OK)
        and os.path.isfile(cli)
    ):
        return False
    if repository is not None and (
        _inside(interpreter, repository) or _inside(cli, repository)
    ):
        return False
    return True


# Matchers that let a group run for every session. Any other narrows it: a
# SessionStart group matching "compact" never runs for a startup, so that
# session would have no baseline. ``install-hooks`` writes no matcher.
_UNFILTERED_MATCHERS = (None, "", "*")


def installed_handlers(
    settings: Mapping[str, Any], vendor: str = "claude"
) -> dict[str, list[dict[str, Any]]]:
    """TheUstad handlers in ``settings``, by event.

    One in a group whose matcher narrows it comes back carrying that
    matcher, which ``runnable`` does not accept: the host would skip it for
    some sessions.
    """
    found: dict[str, list[dict[str, Any]]] = {}
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return found
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                continue
            matcher = group.get("matcher")
            for handler in handlers:
                if handler_event(handler, vendor) == event:
                    if matcher not in _UNFILTERED_MATCHERS:
                        handler = {**handler, "matcher": matcher}
                    found.setdefault(event, []).append(handler)
    return found


def read_settings(path: Path) -> dict[str, Any]:
    """Parse a settings file; a missing or empty file is an empty object."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        settings = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(
            f"{path} is not valid JSON ({error}); fix it before installing hooks"
        ) from error
    if not isinstance(settings, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return settings


# Hosts that put no bound on how often a Stop hook may send the agent back.
# There a missing theustad.py would make Python exit 2 with an error on
# stderr -- a block -- on every Stop, for ever, so the command first checks
# the CLI is still there and otherwise exits 1, which lets the stop through.
GUARDED_VENDORS = frozenset({"codex", geminisettings.VENDOR})


def command(python: str, cli: str, event: str, vendor: str = "claude") -> str:
    invocation = shlex.join([python, *INTERPRETER_FLAGS, cli, "hook", vendor, event])
    if vendor in GUARDED_VENDORS:
        return f"{shlex.join(['test', '-e', cli])} && {invocation}"
    return invocation


def handler(
    python: str, cli: str, event: str, vendor: str = "claude"
) -> dict[str, Any]:
    return {
        "type": "command",
        "command": command(python, cli, event, vendor),
        "timeout": HANDLER_TIMEOUT * _TIMEOUT_SCALE.get(vendor, 1),
    }


def _hooks_section(settings: dict[str, Any]) -> dict[str, Any]:
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" in Claude Code settings must be an object')
    return hooks


def _without_ours(groups: Any, event: str, vendor: str = "claude") -> list[Any]:
    if not isinstance(groups, list):
        raise ValueError(f'hooks "{event}" in Claude Code settings must be a list')
    kept = []
    for group in groups:
        handlers = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(handlers, list):
            kept.append(group)
            continue
        remaining = [item for item in handlers if handler_event(item, vendor) is None]
        if len(remaining) == len(handlers):
            kept.append(group)
        elif remaining:
            kept.append({**group, "hooks": remaining})
    return kept


def with_hooks(
    settings: Mapping[str, Any], python: str, cli: str, vendor: str = "claude"
) -> dict[str, Any]:
    """Return ``settings`` with exactly one TheUstad handler per event.

    Any earlier TheUstad handler -- from another checkout, or with an older
    timeout -- is replaced rather than joined, because two handlers for one
    session would run it twice.
    """
    updated = copy.deepcopy(dict(settings))
    hooks = _hooks_section(updated)
    for event in host_events(vendor):
        groups = _without_ours(hooks.get(event, []), event, vendor)
        groups.append({"hooks": [handler(python, cli, event, vendor)]})
        hooks[event] = groups
    return updated


def without_hooks(settings: Mapping[str, Any], vendor: str = "claude") -> dict[str, Any]:
    """Return ``settings`` with every TheUstad handler removed."""
    updated = copy.deepcopy(dict(settings))
    hooks = updated.get("hooks")
    if not isinstance(hooks, dict):
        return updated
    for event in list(hooks):
        if not isinstance(hooks[event], list):
            continue
        groups = _without_ours(hooks[event], event, vendor)
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not hooks:
        del updated["hooks"]
    return updated


def write_settings(path: Path, settings: Mapping[str, Any]) -> Path | None:
    """Write atomically, keeping one backup of the previous file.

    A settings file that is a symlink -- a dotfiles checkout, say -- is
    written through, so the link survives.
    """
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    mode = None
    if target.exists():
        backup = target.with_name(target.name + BACKUP_SUFFIX)
        shutil.copy2(target, backup)
        mode = stat.S_IMODE(target.stat().st_mode)
    temporary = target.with_name(f".{target.name}.theustad-{os.getpid()}.tmp")
    temporary.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(temporary, mode)
    os.replace(temporary, target)
    return backup


def covers(
    event: str | None,
    environ: Mapping[str, str] | None = None,
    repository: str | os.PathLike[str] | None = None,
    hook_timeout: float | None = None,
) -> bool:
    """Whether user settings already run TheUstad for ``event``.

    The Claude Code plugin ships the same hooks. When both are present the
    plugin's copy stands down, so one session is never handled twice. A file
    that cannot be read, or a handler that is not ``runnable`` for
    ``repository``, covers nothing: Claude Code cannot run hooks from the
    first, the second may not run TheUstad at all, and the plugin then has
    to. Nor does one whose timeout falls short of ``hook_timeout``, the
    repository's enrolled budget: Claude Code would cancel it mid-verification
    and let the stop through, and the handler can be edited after enrolment.
    """
    if event not in HOOK_EVENTS:
        return False
    try:
        settings = read_settings(user_settings_path(environ))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    # Defer only to a handler that can start, from code the repository cannot
    # replace; anything less leaves the session with no enforcement at all.
    return any(
        runnable(item, repository)
        and (hook_timeout is None or effective_timeout(item) >= hook_timeout)
        for item in installed_handlers(settings).get(event, [])
    )
