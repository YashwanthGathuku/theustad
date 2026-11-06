"""How far a verdict can be trusted, given how the session ran (F5).

TheUstad's state -- the policy, the frozen baseline, the census, the audit
chain and, by default, the signing key -- lives under ``THEUSTAD_HOME``:
outside the repository, but inside the OS account the agent runs as.  An
agent with an unrestricted shell can read the key, rewrite the chain and
re-sign it.  Nothing TheUstad does from inside that account can stop that;
what it can do is say, on every verdict, whether the session gave it the
isolation its guarantees rest on.

``FULL`` needs all of these, and ``DEGRADED`` names each one that is missing:

- TheUstad's own protections armed for the session: the test census, the
  canary tests, the clean copy, the environment fingerprint and a signing key;
- for Claude Code, evidence from its settings files that the agent cannot
  reach TheUstad's state (``claude_isolation``): the Bash sandbox on, failing
  closed (``failIfUnavailable``), with no unsandboxed retry
  (``allowUnsandboxedCommands: false``), no ``excludedCommands`` and
  filesystem isolation on; ``THEUSTAD_HOME`` not writable by sandboxed
  commands or by the file tools; the signing key not readable by either; and
  a permission mode other than ``bypassPermissions``.

The other hosts have their own isolation models, which TheUstad does not
read yet, so their sessions are ``DEGRADED`` for that reason alone.

Limits, said plainly: only the settings files TheUstad can read count; a
``--settings`` or ``--setting-sources`` flag on the command line is not
visible to it.  Tools beyond Bash and the file tools (an MCP server that
writes files, say) are not assessed.  ``FULL`` means the documented
isolation is configured, not that it cannot fail.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import claudesettings, enrollment, signing
from .hookconfig import claude_managed_paths

FULL = "FULL"
DEGRADED = "DEGRADED"
BYPASS = "bypassPermissions"
_GLOB = set("*?[")


@dataclass(frozen=True)
class Assurance:
    level: str
    reasons: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {"level": self.level, "reasons": list(self.reasons)}

    def line(self, limit: int = 3) -> str:
        if self.level == FULL:
            return "ASSURANCE FULL"
        shown = "; ".join(self.reasons[:limit])
        more = len(self.reasons) - limit
        if more > 0:
            shown += f"; and {more} more (see `theustad.py status`)"
        return f"ASSURANCE DEGRADED: {shown}"


def judge(reasons: Iterable[str]) -> Assurance:
    found = tuple(dict.fromkeys(reason for reason in reasons if reason))
    return Assurance(DEGRADED, found) if found else Assurance(FULL)


# --- Claude Code's settings ---------------------------------------------------------


@dataclass
class _Paths:
    """Resolved paths from every settings file, by what they govern.

    Sandboxed Bash follows the sandbox lists, into which Claude Code merges
    the Read and Edit permission rules; the file tools follow only the
    permission rules, and a deny rule there beats any allow.
    """

    allow_write: list[tuple[Path, bool]] = field(default_factory=list)
    deny_write: list[tuple[Path, bool]] = field(default_factory=list)
    allow_read: list[tuple[Path, bool]] = field(default_factory=list)
    deny_read: list[tuple[Path, bool]] = field(default_factory=list)
    tool_deny_edit: list[tuple[Path, bool]] = field(default_factory=list)
    tool_deny_read: list[tuple[Path, bool]] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    wildcard_allows: list[str] = field(default_factory=list)


def _home(environ: Mapping[str, str]) -> Path:
    value = environ.get("HOME") or environ.get("USERPROFILE")
    return Path(value).expanduser() if value else Path.home()


def _sources(repo: Path, environ: Mapping[str, str]) -> list[tuple[str, Path]]:
    """Settings files, lowest precedence first."""
    found = [("user", claudesettings.user_settings_path(environ))]
    found += [
        ("project", repo / ".claude" / "settings.json"),
        ("local", repo / ".claude" / "settings.local.json"),
    ]
    found += [("managed", path) for path in claude_managed_paths()]
    return found


def _sandbox_path(entry: str, scope: str, source: Path, repo: Path, home: Path) -> tuple[Path, bool] | None:
    """A sandbox filesystem entry: ``/`` absolute, ``~/`` home, else relative.

    Relative entries resolve against the project root for project settings
    and against the settings file's directory for user and managed ones.
    """
    text = entry.strip()
    if not text:
        return None
    recursive = True  # a directory entry covers everything below it
    if text.endswith("/**"):
        text = text[:-3] or "/"
    if _GLOB & set(text):
        return None
    if text.startswith("~/") or text == "~":
        path = home / text[2:]
    elif text.startswith("/"):
        path = Path(text)
    else:
        base = repo if scope in ("project", "local") else source.parent
        path = base / text.removeprefix("./")
    return Path(os.path.normpath(path)), recursive


def _rule_path(spec: str, repo: Path, home: Path) -> tuple[Path, bool] | None:
    """A Read or Edit rule's path: ``//`` absolute, ``~/`` home, ``/`` project."""
    text = spec.strip()
    recursive = False
    if text.endswith("/**"):
        text, recursive = text[:-3], True
    elif text.endswith("/"):
        text, recursive = text[:-1], True
    elif text == "**":
        text, recursive = "", True
    if _GLOB & set(text):
        return None
    if text.startswith("//"):
        path = Path("/" + text[2:])
    elif text.startswith("~/") or text == "~":
        path = home / text[2:]
    elif text.startswith("/"):
        path = repo / text[1:]
    else:
        path = repo / text
    return Path(os.path.normpath(path)), recursive


def _parse_rule(rule: Any) -> tuple[str, str | None] | None:
    if not isinstance(rule, str):
        return None
    text = rule.strip()
    if "(" not in text:
        return text, None
    tool, _, rest = text.partition("(")
    if not rest.endswith(")"):
        return None
    return tool.strip(), rest[:-1]


def _covers(entry: tuple[Path, bool], target: Path) -> bool:
    path, recursive = entry
    return target == path or (recursive and path in target.parents)


def _depth(entry: tuple[Path, bool]) -> int:
    return len(entry[0].parts)


def effective(repo: Path, environ: Mapping[str, str] | None = None) -> tuple[dict[str, Any], _Paths]:
    """Claude Code's sandbox scalars and the merged filesystem paths."""
    environment = os.environ if environ is None else environ
    home = _home(environment)
    scalars: dict[str, Any] = {}
    paths = _Paths()
    excluded: list[str] = []
    for scope, source in _sources(repo, environment):
        try:
            settings = claudesettings.read_settings(source)
        except (OSError, ValueError):
            paths.unreadable.append(str(source))
            continue
        sandbox = settings.get("sandbox") if isinstance(settings.get("sandbox"), dict) else {}
        for key in ("enabled", "failIfUnavailable", "allowUnsandboxedCommands"):
            if key in sandbox:
                scalars[key] = sandbox[key]
        if isinstance(sandbox.get("excludedCommands"), list):
            excluded += [str(item) for item in sandbox["excludedCommands"]]
        filesystem = sandbox.get("filesystem") if isinstance(sandbox.get("filesystem"), dict) else {}
        if "disabled" in filesystem:
            scalars["filesystem.disabled"] = filesystem["disabled"]
        for key, bucket in (
            ("allowWrite", paths.allow_write),
            ("denyWrite", paths.deny_write),
            ("allowRead", paths.allow_read),
            ("denyRead", paths.deny_read),
        ):
            for entry in filesystem.get(key) or ():
                if not isinstance(entry, str):
                    continue
                resolved = _sandbox_path(entry, scope, source, repo, home)
                if resolved is not None:
                    bucket.append(resolved)
                elif key in ("allowWrite", "allowRead"):
                    paths.wildcard_allows.append(f"sandbox.filesystem.{key} {entry}")
        permissions = settings.get("permissions") if isinstance(settings.get("permissions"), dict) else {}
        for entry in permissions.get("additionalDirectories") or ():
            if isinstance(entry, str):
                resolved = _sandbox_path(entry, scope, source, repo, home)
                if resolved is not None:
                    paths.allow_write.append(resolved)
        for kind in ("allow", "deny"):
            for rule in permissions.get(kind) or ():
                parsed = _parse_rule(rule)
                if parsed is None:
                    continue
                tool, spec = parsed
                if tool not in ("Read", "Edit", "Write"):
                    continue
                if spec is None:
                    resolved: tuple[Path, bool] | None = (Path("/"), True)
                else:
                    resolved = _rule_path(spec, repo, home)
                if resolved is None:
                    if kind == "allow" and tool != "Read":
                        paths.wildcard_allows.append(f"permissions.allow {rule}")
                    continue
                if tool == "Read":
                    if kind == "deny":
                        paths.deny_read.append(resolved)
                        paths.tool_deny_read.append(resolved)
                elif kind == "deny":
                    paths.deny_write.append(resolved)
                    paths.tool_deny_edit.append(resolved)
                else:
                    paths.allow_write.append(resolved)
    scalars["excludedCommands"] = excluded
    return scalars, paths


def _most_specific_blocks(target: Path, deny: Sequence, allow: Sequence) -> bool:
    """Whether the most specific entry covering ``target`` is a deny."""
    best_deny = max((_depth(e) for e in deny if _covers(e, target)), default=-1)
    best_allow = max((_depth(e) for e in allow if _covers(e, target)), default=-1)
    return best_deny >= 0 and best_deny >= best_allow


def claude_isolation(
    repo: Path,
    permission_mode: str | None,
    *,
    state_home: Path | None = None,
    key: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Why Claude Code's settings do not keep the agent from TheUstad's state."""
    reasons: list[str] = []
    if os.name == "nt":
        return ["Claude Code's sandbox does not run on native Windows"]
    state_home = (state_home or enrollment.home()).resolve(strict=False)
    key = (key or signing.key_path()).resolve(strict=False)
    try:
        scalars, paths = effective(Path(repo), environ)
    except ValueError as error:  # no home directory to find the settings in
        return [f"Claude Code's settings could not be read ({error})"]
    if permission_mode == BYPASS:
        reasons.append("the session runs in bypassPermissions mode")
    if scalars.get("enabled") is not True:
        reasons.append("the Bash sandbox is not enabled (sandbox.enabled)")
    else:
        if scalars.get("failIfUnavailable") is not True:
            reasons.append(
                "the sandbox may silently be unavailable (set sandbox.failIfUnavailable)"
            )
        if scalars.get("allowUnsandboxedCommands") is not False:
            reasons.append(
                "commands can be retried outside the sandbox "
                "(set sandbox.allowUnsandboxedCommands to false)"
            )
        if scalars.get("filesystem.disabled") is True:
            reasons.append("the sandbox's filesystem isolation is disabled")
        if scalars.get("excludedCommands"):
            reasons.append(
                "sandbox.excludedCommands run outside the sandbox: "
                + ", ".join(scalars["excludedCommands"][:3])
            )
    if paths.unreadable:
        reasons.append("unreadable settings: " + ", ".join(paths.unreadable))
    if paths.wildcard_allows:
        reasons.append(
            "wildcard allow entries TheUstad cannot evaluate: "
            + ", ".join(paths.wildcard_allows[:3])
        )
    # Sandboxed commands write only where an allow names, never where a deny does.
    if any(_covers(entry, state_home) for entry in paths.allow_write) and not any(
        _covers(entry, state_home) for entry in paths.deny_write
    ):
        reasons.append(f"sandboxed commands may write TheUstad's state ({state_home})")
    if not any(_covers(entry, state_home) for entry in paths.tool_deny_edit):
        reasons.append(
            "the file tools can edit TheUstad's state "
            f"(deny Edit({_rule_spec(state_home, environ)}/**))"
        )
    # Sandboxed commands read everything unless the most specific entry denies.
    readable_by_bash = not _most_specific_blocks(key, paths.deny_read, paths.allow_read)
    readable_by_tools = not any(_covers(entry, key) for entry in paths.tool_deny_read)
    if readable_by_bash or readable_by_tools:
        reasons.append(
            "the signing key can be read "
            f"(deny Read({_rule_spec(key.parent, environ)}/**))"
        )
    return reasons


def _rule_spec(path: Path, environ: Mapping[str, str] | None = None) -> str:
    """``path`` as a permission rule writes it: ``~/...`` or ``//...``."""
    home = _home(os.environ if environ is None else environ).resolve(strict=False)
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return "/" + path.as_posix()


def recommended_settings(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The Claude Code user settings that give a session FULL assurance."""
    state_home = enrollment.home()
    key = signing.key_path().resolve(strict=False)
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
        },
        "permissions": {
            "deny": [
                f"Edit({_rule_spec(state_home, environ)}/**)",
                f"Read({_rule_spec(key.parent, environ)}/**)",
            ]
        },
    }


def snippet(environ: Mapping[str, str] | None = None) -> str:
    return json.dumps(recommended_settings(environ), indent=2)


def protections(summary: Mapping[str, Any]) -> list[str]:
    """Reasons from TheUstad's own protections, given what the session armed."""
    reasons = []
    if not summary.get("census"):
        reasons.append("the test census is not armed")
    if not summary.get("canary"):
        reasons.append("the canary tests are not armed")
    if not summary.get("pristine"):
        reasons.append("the verifier runs in the working tree, not a clean copy")
    if not summary.get("environment"):
        reasons.append("the verifier's environment is not fingerprinted")
    if not summary.get("signed"):
        reasons.append("the audit chain is not signed")
    return reasons


def host_isolation(
    vendor: str,
    repo: Path,
    permission_mode: str | None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    if vendor == "claude":
        return claude_isolation(repo, permission_mode, environ=environ)
    return [f"TheUstad does not assess {vendor}'s isolation yet"]

