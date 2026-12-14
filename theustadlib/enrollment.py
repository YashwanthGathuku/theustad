"""External policy and per-session state for automatic hook mode.

Hook commands intentionally accept no verifier or protection arguments.  The
user enrolls a repository once, and lifecycle hooks load that fixed policy
from ``THEUSTAD_HOME`` (``~/.theustad`` by default), outside the target repo.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .freezer import DEFAULT_PATTERNS, Manifest, ManifestEntry, settlement_digest


DEFAULT_HOME = "~/.theustad"
POLICY_VERSION = 1
MAX_CLAUDE_BLOCKS = 7
# A host that cancels a hook at its timeout discards the hook's output and
# renders no decision, so a verifier allowed to outlive the hook turns a
# blocking result into a silent pass.  The verifier deadline must therefore
# sit strictly below the hook timeout, with room for TheUstad's own work.
MIN_HOOK_MARGIN = 15.0
_MARGIN_TOLERANCE = 1e-6
# Each host's repository settings can switch hooks off for the next session:
# Claude Code's disableAllHooks, Gemini CLI's hooksConfig.  Every policy
# protects them, whatever patterns it names, or a session could turn
# TheUstad off for the next one and still end cleanly itself.
HOST_SETTINGS_PATTERNS = (
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".gemini/settings.json",
)
HOOK_PATTERNS = (*DEFAULT_PATTERNS, *HOST_SETTINGS_PATTERNS)


def home() -> Path:
    """Return the external TheUstad state root."""
    configured = os.environ.get("THEUSTAD_HOME", DEFAULT_HOME)
    return Path(configured).expanduser().resolve(strict=False)


def _canonical_repo(repo: str | os.PathLike[str], *, strict: bool) -> Path:
    path = Path(repo).expanduser().resolve(strict=strict)
    if strict and not path.is_dir():
        raise ValueError(f"repository is not a directory: {path}")
    return path


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def validate_external_home(repo: str | os.PathLike[str]) -> Path:
    repository = _canonical_repo(repo, strict=True)
    state_home = home()
    if _is_within(state_home, repository):
        raise ValueError("THEUSTAD_HOME must be outside the enrolled repository")
    return state_home


def enrollment_key(repo: str | os.PathLike[str]) -> str:
    canonical = str(_canonical_repo(repo, strict=False))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def session_key(vendor: str, session_id: str) -> str:
    if not vendor or not session_id:
        raise ValueError("vendor and session_id are required")
    material = f"{vendor}\0{session_id}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:32]


def enrollment_path(repo: str | os.PathLike[str]) -> Path:
    return home() / "enrollments" / f"{enrollment_key(repo)}.json"


def repository_state_dir(repo: str | os.PathLike[str]) -> Path:
    return home() / "state" / enrollment_key(repo)


def session_state_dir(
    repo: str | os.PathLike[str], vendor: str, session_id: str
) -> Path:
    return repository_state_dir(repo) / session_key(vendor, session_id)


def binding_path(vendor: str, session_id: str) -> Path:
    return home() / "sessions" / vendor / f"{session_key(vendor, session_id)}.json"


def _secure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def _atomic_json(path: Path, data: dict[str, Any]) -> Path:
    _secure_directory(path.parent)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            json.dump(data, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return path


def _read_json(path: Path) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(f"cannot safely open JSON state: {path}") from error
    with os.fdopen(descriptor, "r", encoding="utf-8") as source:
        file_stat = os.fstat(source.fileno())
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError(f"state path is not a regular file: {path}")
        if file_stat.st_size > 10 * 1024 * 1024:
            raise ValueError(f"JSON state is unexpectedly large: {path}")
        try:
            value = json.load(source)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid JSON state: {path}") from error
    if not isinstance(value, dict):
        raise ValueError(f"JSON state is not an object: {path}")
    return value


@dataclass(frozen=True)
class Policy:
    repo: str
    verifier_argv: tuple[str, ...]
    patterns: tuple[str, ...] = HOOK_PATTERNS
    timeout: float = 300.0
    max_blocks: int = 5
    require_claim: bool = False
    # A missing THEUSTAD_STATUS line is not a claim, even when keywords match.
    require_status: bool = False
    hook_timeout: float | None = None
    census: bool = True
    # At the block ceiling hook mode normally lets the stop through, loudly,
    # as RETRY_EXHAUSTED.  A strict policy never does: the session stays
    # blocked until the verifier passes or the owner steps in.
    strict: bool = False
    # Verify in a clean copy of the work (pristine.py), not in the working
    # tree; ``editable`` limits which changes are applied to it, ``carry``
    # names ignored files the tests need.
    pristine: bool = True
    editable: tuple[str, ...] = ("**",)
    carry: tuple[str, ...] = ()
    # Set only by ``enroll --force-verifier`` when preflight refused the
    # command. Absent on a policy whose verifier could run.
    verifier_refusal: dict[str, Any] | None = None
    version: int = POLICY_VERSION

    def __post_init__(self) -> None:
        canonical = str(_canonical_repo(self.repo, strict=False))
        object.__setattr__(self, "repo", canonical)
        object.__setattr__(self, "verifier_argv", tuple(self.verifier_argv))
        object.__setattr__(self, "editable", tuple(self.editable))
        object.__setattr__(self, "carry", tuple(self.carry))
        if not isinstance(self.pristine, bool):
            raise ValueError("pristine must be boolean")
        for name, values in (("editable", self.editable), ("carry", self.carry)):
            if not all(isinstance(item, str) and item for item in values):
                raise ValueError(f"{name} patterns must be non-empty strings")
        if not self.editable:
            raise ValueError("editable patterns cannot be empty")
        object.__setattr__(
            self,
            "patterns",
            tuple(dict.fromkeys((*self.patterns, *HOST_SETTINGS_PATTERNS))),
        )
        if not self.verifier_argv or not all(
            isinstance(item, str) and item for item in self.verifier_argv
        ):
            raise ValueError("verifier argv cannot be empty")
        if not self.patterns or not all(
            isinstance(item, str) and item for item in self.patterns
        ):
            raise ValueError("protected patterns cannot be empty")
        if isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float)):
            raise ValueError("verifier timeout must be numeric")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("verifier timeout must be positive")
        if isinstance(self.max_blocks, bool) or not isinstance(self.max_blocks, int):
            raise ValueError("max_blocks must be an integer")
        if not 1 <= self.max_blocks <= MAX_CLAUDE_BLOCKS:
            raise ValueError(
                f"max_blocks must be between 1 and {MAX_CLAUDE_BLOCKS}"
            )
        if not isinstance(self.require_claim, bool):
            raise ValueError("require_claim must be boolean")
        if not isinstance(self.require_status, bool):
            raise ValueError("require_status must be boolean")
        if not isinstance(self.strict, bool):
            raise ValueError("strict must be boolean")
        hook_timeout = self.hook_timeout
        if hook_timeout is None:
            hook_timeout = self.timeout + MIN_HOOK_MARGIN
        if isinstance(hook_timeout, bool) or not isinstance(
            hook_timeout, (int, float)
        ):
            raise ValueError("hook timeout must be numeric")
        hook_timeout = float(hook_timeout)
        if not math.isfinite(hook_timeout) or hook_timeout <= 0:
            raise ValueError("hook timeout must be positive")
        # Binary floating point makes (t + 15.0) - t land just under 15.0 for
        # many values, so an exact comparison would reject the margin this
        # class itself derives.  Compare against the sum with a tolerance.
        required = self.timeout + MIN_HOOK_MARGIN
        if hook_timeout < required - _MARGIN_TOLERANCE:
            raise ValueError(
                f"hook timeout {hook_timeout:g}s leaves less than "
                f"{MIN_HOOK_MARGIN:g}s above the {self.timeout:g}s verifier "
                "deadline; the host would cancel the hook and render no "
                f"decision. Use --hook-timeout {math.ceil(required)} "
                "or lower --timeout."
            )
        object.__setattr__(self, "hook_timeout", hook_timeout)
        refusal = self.verifier_refusal
        if refusal is not None:
            if not isinstance(refusal, dict):
                raise ValueError("verifier_refusal must be an object")
            reason = refusal.get("reason")
            hint = refusal.get("hint")
            exit_code = refusal.get("exit_code", None)
            if not isinstance(reason, str) or not reason:
                raise ValueError("verifier_refusal reason must be a string")
            if not isinstance(hint, str):
                raise ValueError("verifier_refusal hint must be a string")
            if exit_code is not None and (
                isinstance(exit_code, bool) or not isinstance(exit_code, int)
            ):
                raise ValueError("verifier_refusal exit_code must be an integer")
            object.__setattr__(
                self,
                "verifier_refusal",
                {"exit_code": exit_code, "reason": reason, "hint": hint},
            )
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise ValueError("policy version must be an integer")
        if self.version != POLICY_VERSION:
            raise ValueError(f"unsupported enrollment policy version: {self.version}")

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["verifier_argv"] = list(self.verifier_argv)
        value["patterns"] = list(self.patterns)
        value["editable"] = list(self.editable)
        value["carry"] = list(self.carry)
        return value

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Policy":
        try:
            verifier_argv = value["verifier_argv"]
            patterns = value.get("patterns", list(HOOK_PATTERNS))
            require_claim = value.get("require_claim", False)
            require_status = value.get("require_status", False)
            supervise = value.get("census", True)
            strict = value.get("strict", False)
            clean = value.get("pristine", True)
            editable = value.get("editable", ["**"])
            carry = value.get("carry", [])
            if not isinstance(clean, bool):
                raise ValueError("pristine must be boolean")
            for name, values in (("editable", editable), ("carry", carry)):
                if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
                    raise ValueError(f"{name} must be a string array")
            if not isinstance(verifier_argv, list) or not all(
                isinstance(item, str) for item in verifier_argv
            ):
                raise ValueError("verifier_argv must be a string array")
            if not isinstance(patterns, list) or not all(
                isinstance(item, str) for item in patterns
            ):
                raise ValueError("patterns must be a string array")
            if not isinstance(require_claim, bool):
                raise ValueError("require_claim must be boolean")
            if not isinstance(require_status, bool):
                raise ValueError("require_status must be boolean")
            if not isinstance(supervise, bool):
                raise ValueError("census must be boolean")
            if not isinstance(strict, bool):
                raise ValueError("strict must be boolean")
            refusal = value.get("verifier_refusal")
            if refusal is not None and not isinstance(refusal, dict):
                raise ValueError("verifier_refusal must be an object")
            return cls(
                repo=str(value["repo"]),
                verifier_argv=tuple(verifier_argv),
                patterns=tuple(patterns),
                timeout=float(value.get("timeout", 300.0)),
                max_blocks=int(value.get("max_blocks", 5)),
                require_claim=require_claim,
                require_status=require_status,
                census=supervise,
                strict=strict,
                pristine=clean,
                editable=tuple(editable),
                carry=tuple(carry),
                hook_timeout=(
                    float(value["hook_timeout"])
                    if value.get("hook_timeout") is not None
                    else None
                ),
                verifier_refusal=refusal,
                version=int(value.get("version", POLICY_VERSION)),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("invalid enrollment policy") from error


def save_policy(policy: Policy) -> Path:
    validate_external_home(policy.repo)
    return _atomic_json(enrollment_path(policy.repo), policy.to_dict())


def load_policy(repo: str | os.PathLike[str]) -> Policy | None:
    repository = _canonical_repo(repo, strict=False)
    value = _read_json(enrollment_path(repository))
    if value is None:
        return None
    policy = Policy.from_dict(value)
    if Path(policy.repo) != repository:
        raise ValueError("enrollment policy repository mismatch")
    return policy


def find_policy(cwd: str | os.PathLike[str]) -> Policy | None:
    """Find an enrollment for ``cwd`` or one of its parents."""
    current = _canonical_repo(cwd, strict=True)
    for candidate in (current, *current.parents):
        policy = load_policy(candidate)
        if policy is not None:
            return policy
    return None


def delete_policy(repo: str | os.PathLike[str]) -> bool:
    path = enrollment_path(repo)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def manifest_to_dict(manifest: Manifest) -> dict[str, Any]:
    return {
        "repo": str(manifest.repo),
        "state_dir": str(manifest.state_dir),
        "snapshot_dir": str(manifest.snapshot_dir),
        "patterns": list(manifest.patterns),
        "entries": {
            relative: {
                "path": entry.path,
                "file_type": entry.file_type,
                "sha256": entry.sha256,
                "mode": entry.mode,
                "snapshot_path": (
                    str(entry.snapshot_path) if entry.snapshot_path else None
                ),
            }
            for relative, entry in manifest.entries.items()
        },
    }


def _safe_relative(value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or value in ("", "."):
        raise ValueError(f"unsafe manifest path: {value}")
    return path


def manifest_from_dict(
    value: dict[str, Any],
    *,
    expected_state_dir: Path | None = None,
    expected_repo: Path | None = None,
) -> Manifest:
    try:
        repo = Path(str(value["repo"])).resolve(strict=True)
        state_dir = Path(str(value["state_dir"])).resolve(strict=True)
        snapshot_dir = Path(str(value["snapshot_dir"])).resolve(strict=True)
        raw_entries = value["entries"]
        patterns = tuple(str(item) for item in value["patterns"])
    except (KeyError, TypeError, OSError) as error:
        raise ValueError("invalid manifest metadata") from error
    if expected_repo is not None and repo != expected_repo.resolve(strict=True):
        raise ValueError("manifest repository mismatch")
    if expected_state_dir is not None and state_dir != expected_state_dir.resolve(
        strict=True
    ):
        raise ValueError("manifest state directory mismatch")
    if not _is_within(snapshot_dir, state_dir):
        raise ValueError("manifest snapshot is outside session state")
    if not isinstance(raw_entries, dict):
        raise ValueError("invalid manifest entries")

    entries: dict[str, ManifestEntry] = {}
    for relative, raw_entry in raw_entries.items():
        if not isinstance(relative, str) or not isinstance(raw_entry, dict):
            raise ValueError("invalid manifest entry")
        relative_path = _safe_relative(relative)
        if raw_entry.get("path") != relative:
            raise ValueError("manifest entry path mismatch")
        file_type = str(raw_entry.get("file_type"))
        if file_type not in {"file", "directory"}:
            raise ValueError(f"unsupported manifest file type: {file_type}")
        snapshot_value = raw_entry.get("snapshot_path")
        snapshot_path = Path(snapshot_value).resolve(strict=True) if snapshot_value else None
        if file_type == "file":
            expected_snapshot = (snapshot_dir / "files" / relative_path).resolve(
                strict=True
            )
            if snapshot_path != expected_snapshot:
                raise ValueError("manifest snapshot path mismatch")
        elif snapshot_path is not None:
            raise ValueError("directory manifest entry has a snapshot")
        entries[relative] = ManifestEntry(
            path=relative,
            file_type=file_type,
            sha256=raw_entry.get("sha256"),
            mode=int(raw_entry.get("mode")),
            snapshot_path=snapshot_path,
        )
    return Manifest(
        repo=repo,
        state_dir=state_dir,
        snapshot_dir=snapshot_dir,
        patterns=patterns,
        entries=entries,
    )


def save_manifest(state_dir: Path, manifest: Manifest) -> Path:
    return _atomic_json(state_dir / "manifest.json", manifest_to_dict(manifest))


def load_manifest(state_dir: Path, repo: Path) -> Manifest | None:
    value = _read_json(state_dir / "manifest.json")
    if value is None:
        return None
    return manifest_from_dict(
        value,
        expected_state_dir=state_dir,
        expected_repo=repo,
    )


def save_session_policy(state_dir: Path, policy: Policy) -> Path:
    return _atomic_json(state_dir / "policy.json", policy.to_dict())


def load_session_policy(state_dir: Path, repo: Path) -> Policy:
    value = _read_json(state_dir / "policy.json")
    if value is None:
        raise ValueError("session policy is missing")
    policy = Policy.from_dict(value)
    if Path(policy.repo) != repo.resolve(strict=True):
        raise ValueError("session policy repository mismatch")
    return policy


@dataclass(frozen=True)
class SessionBinding:
    vendor: str
    session_id: str
    repo: str
    state_dir: str
    audit_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "SessionBinding":
        try:
            fields = {
                name: value[name]
                for name in ("vendor", "session_id", "repo", "state_dir", "audit_path")
            }
            if not all(isinstance(item, str) and item for item in fields.values()):
                raise ValueError("session binding fields must be non-empty strings")
            return cls(
                vendor=fields["vendor"],
                session_id=fields["session_id"],
                repo=fields["repo"],
                state_dir=fields["state_dir"],
                audit_path=fields["audit_path"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("invalid session binding") from error


def save_binding(binding: SessionBinding) -> Path:
    expected = binding_path(binding.vendor, binding.session_id)
    return _atomic_json(expected, binding.to_dict())


# A SessionStart that continues something rather than beginning it.  The
# specification is explicit that these must never re-freeze a changed
# protected tree or reset the retry counter (SPEC 4.8a).
CONTINUATION_SOURCES = frozenset({"resume", "clear", "compact", "fork"})


def adoptable_state(repo: str | os.PathLike[str]) -> Path | None:
    """The most recent unfinished session state for this repository.

    A continuation whose session id TheUstad has not bound would otherwise
    start a fresh baseline from a tree the agent has already been editing.
    Taking over the existing state keeps the manifest, the block count, the
    census baseline and the audit chain that session was working under.

    A session that reached a terminal verdict is not adopted: it is finished,
    and a genuinely new session should baseline for itself.
    """
    root = repository_state_dir(repo)
    if not root.is_dir():
        return None
    candidates = [
        directory
        for directory in root.iterdir()
        if directory.is_dir()
        and (directory / "manifest.json").is_file()
        and terminal_verdict(directory) is None
    ]
    if not candidates:
        return None
    # Most recently touched: the continuation came from the session that was
    # running, and an older baseline would hold the agent to a tree that has
    # legitimately moved on.
    return max(candidates, key=lambda directory: directory.stat().st_mtime)


def load_binding(vendor: str, session_id: str) -> SessionBinding | None:
    value = _read_json(binding_path(vendor, session_id))
    if value is None:
        return None
    binding = SessionBinding.from_dict(value)
    if binding.vendor != vendor or binding.session_id != session_id:
        raise ValueError("session binding identity mismatch")
    expected_state = session_state_dir(binding.repo, vendor, session_id).resolve(
        strict=True
    )
    if Path(binding.state_dir).resolve(strict=True) != expected_state:
        raise ValueError("session binding state directory mismatch")
    audit_path = Path(binding.audit_path).resolve(strict=True)
    if not _is_within(audit_path, expected_state):
        raise ValueError("session audit path is outside session state")
    return binding


def block_count(state_dir: Path) -> int:
    value = _read_json(state_dir / "blocks.json")
    if value is None:
        return 0
    try:
        count = int(value["blocks"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("invalid hook block counter") from error
    if count < 0:
        raise ValueError("invalid hook block counter")
    return count


def bump_blocks(state_dir: Path) -> int:
    count = block_count(state_dir) + 1
    _atomic_json(state_dir / "blocks.json", {"blocks": count})
    return count


def reset_blocks(state_dir: Path) -> None:
    _atomic_json(state_dir / "blocks.json", {"blocks": 0})


def mark_terminal(state_dir: Path, verdict: str) -> None:
    _atomic_json(state_dir / "terminal.json", {"verdict": verdict})


def mark_ended(state_dir: Path) -> None:
    """Record that the host closed this session; nothing will continue it."""
    _atomic_json(state_dir / "ended.json", {"ended": True})


def has_ended(state_dir: Path) -> bool:
    return (state_dir / "ended.json").is_file()


def mark_settled(state_dir: Path, verdict: str, tree_digest: str) -> None:
    """Record that this session's last turn closed on a clean verdict.

    ``tree_digest`` is :func:`theustadlib.freezer.settlement_digest` of the
    protected tree at the moment of the verdict.  It is the only evidence,
    short of the host's own closing Stop, that the tree a session left
    behind is one the verifier passed -- and only while that digest still
    matches.
    """
    if not isinstance(tree_digest, str) or not tree_digest:
        raise ValueError("settlement tree digest is required")
    _atomic_json(
        state_dir / "settled.json",
        {"verdict": verdict, "tree": tree_digest},
    )


def clear_settled(state_dir: Path) -> None:
    """A new turn has begun: the last clean verdict no longer covers the tree."""
    try:
        (state_dir / "settled.json").unlink()
    except FileNotFoundError:
        pass


def is_settled(
    state_dir: Path, current_digest: str | None = None
) -> bool:
    """Whether a clean verdict still covers the tree.

    When ``current_digest`` is given, the stored settlement fingerprint must
    match it: a Stop hook that continued the turn after VERIFIED can leave
    edits with no new prompt to clear the marker, so the digest is what
    keeps those edits from freeing the next baseline.
    """
    try:
        value = _read_json(state_dir / "settled.json")
    except ValueError:
        return False
    if value is None:
        return False
    stored = value.get("tree")
    if not isinstance(stored, str) or not stored:
        return False
    if current_digest is None:
        return True
    return stored == current_digest


# One Grok Stop fire reaches TheUstad twice when its Grok plugin and Claude
# Code's settings hooks are both installed: Grok runs every source's Stop
# handlers, one after another, for the same event.  The first handler to
# claim the fire judges it; the other leaves it to that verdict.
def _stop_path(state_dir: Path, key: str, suffix: str) -> Path:
    if not key or not all(character in "0123456789abcdef" for character in key):
        raise ValueError("stop key must be a hex digest")
    return state_dir / "stops" / f"{key}.{suffix}"


def claim_stop(state_dir: Path, key: str) -> bool:
    """Claim the Stop fire ``key`` for this process; False if already held."""
    path = _stop_path(state_dir, key, "claim")
    _secure_directory(path.parent)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(str(os.getpid()))
    return True


def stop_claimant(state_dir: Path, key: str) -> int | None:
    """The process holding ``key``, or None while it is still writing its pid."""
    try:
        text = _stop_path(state_dir, key, "claim").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def release_stop(state_dir: Path, key: str) -> None:
    try:
        _stop_path(state_dir, key, "claim").unlink()
    except FileNotFoundError:
        pass


def record_stop(state_dir: Path, key: str, exit_code: int) -> None:
    """Record that the claimant judged ``key`` and answered Grok."""
    _atomic_json(_stop_path(state_dir, key, "json"), {"exit_code": exit_code})


def stop_recorded(state_dir: Path, key: str) -> bool:
    return _stop_path(state_dir, key, "json").is_file()


def clear_stops(state_dir: Path) -> None:
    """A new turn has begun: no earlier fire's claim speaks for it."""
    directory = state_dir / "stops"
    if not directory.is_dir():
        return
    for entry in directory.iterdir():
        try:
            entry.unlink()
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            pass


def mark_released(state_dir: Path) -> None:
    """Record that the operator closed this session with ``close-sessions``."""
    _atomic_json(state_dir / "released.json", {"released": True})


def is_released(state_dir: Path) -> bool:
    return (state_dir / "released.json").is_file()


def frees_baseline(
    state_dir: Path, repo: str | os.PathLike[str] | None = None
) -> bool:
    """Whether a closed session left a tree a new baseline may be taken on.

    The operator's ``close-sessions`` frees it outright.  Otherwise the host
    must have closed it AND TheUstad must have recorded a clean end: a last
    turn settled on VERIFIED (or an allowed PASS_NO_CLAIM) whose protected
    tree is unchanged since, or a terminal verdict.  A closing Stop alone is
    no such evidence: the host sends one on SIGINT, SIGTERM and SIGHUP too,
    after any edit.  Settlement without a matching tree digest is not
    evidence either: another Stop hook can continue a turn after VERIFIED
    with no new prompt to clear the marker.
    """
    if is_released(state_dir):
        return True
    if not has_ended(state_dir):
        return False
    try:
        terminal = terminal_verdict(state_dir) is not None
    except ValueError:
        terminal = False
    if terminal:
        return True
    if repo is None:
        return False
    try:
        repository = Path(repo).resolve(strict=True)
        manifest = load_manifest(state_dir, repository)
    except (OSError, ValueError):
        return False
    if manifest is None:
        return False
    try:
        current = settlement_digest(repository, manifest.patterns)
    except (OSError, ValueError):
        return False
    return is_settled(state_dir, current_digest=current)


def held_sessions(vendor: str, repo: str | os.PathLike[str]) -> list[SessionBinding]:
    """``vendor``'s bound sessions in ``repo`` that keep a new baseline back."""
    root = home() / "sessions" / vendor
    if not root.is_dir():
        return []
    repository = Path(repo).resolve(strict=False)
    found = []
    for path in sorted(root.glob("*.json")):
        try:
            value = _read_json(path)
            binding = SessionBinding.from_dict(value) if value is not None else None
        except (TypeError, ValueError):
            continue
        if binding is None or Path(binding.repo).resolve(strict=False) != repository:
            continue
        state_dir = Path(binding.state_dir)
        if (state_dir / "manifest.json").is_file() and not frees_baseline(
            state_dir, binding.repo
        ):
            found.append(binding)
    return found


def live_sessions(vendor: str, repo: str | os.PathLike[str]) -> list[SessionBinding]:
    """``vendor``'s bound sessions in ``repo`` the host has not closed.

    A session that reached a terminal verdict is finished as well.
    """
    root = home() / "sessions" / vendor
    if not root.is_dir():
        return []
    repository = Path(repo).resolve(strict=False)
    found = []
    for path in sorted(root.glob("*.json")):
        try:
            value = _read_json(path)
            binding = SessionBinding.from_dict(value) if value is not None else None
        except (TypeError, ValueError):
            continue
        if binding is None or Path(binding.repo).resolve(strict=False) != repository:
            continue
        state_dir = Path(binding.state_dir)
        if (
            (state_dir / "manifest.json").is_file()
            and terminal_verdict(state_dir) is None
            and not has_ended(state_dir)
        ):
            found.append(binding)
    return found


def terminal_verdict(state_dir: Path) -> str | None:
    value = _read_json(state_dir / "terminal.json")
    if value is None:
        return None
    try:
        return str(value["verdict"])
    except KeyError as error:
        raise ValueError("invalid terminal verdict record") from error


def write_state(path: Path, data: dict[str, Any]) -> Path:
    """Write one JSON state file atomically, private to the user."""
    return _atomic_json(path, data)


def read_state(path: Path) -> dict[str, Any] | None:
    """Read one JSON state file; ``None`` when it does not exist."""
    return _read_json(path)


LAST_VERDICT_FILE = "last_verdict.json"


def save_last_verdict(repo: str | os.PathLike[str], record: dict[str, Any]) -> Path:
    """Record the repository's most recent hook decision outside the repo.

    The audit chain is the authority; this is the one place ``status`` can
    read the latest outcome without walking every chain, so a released
    RETRY_EXHAUSTED or a hook fault cannot pass unnoticed.
    """
    return _atomic_json(repository_state_dir(repo) / LAST_VERDICT_FILE, record)


def load_last_verdict(repo: str | os.PathLike[str]) -> dict[str, Any] | None:
    return _read_json(repository_state_dir(repo) / LAST_VERDICT_FILE)


def audit_paths(repo: str | os.PathLike[str]) -> list[Path]:
    root = repository_state_dir(repo)
    if not root.exists():
        return []
    return sorted(root.glob("*/logs/audit_*.jsonl"))
