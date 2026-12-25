"""Run the verifier in a clean copy of the agent's work (F8, reason SCOPE_OUTSIDE).

Run in place, the verifier sees everything the working tree holds: caches,
build output and other files git ignores, which nobody reviews and which the
agent can write as freely as source.  A clean copy holds only the work:

1. At SessionStart, TheUstad lists the files git would track
   (``ls-files --cached --others --exclude-standard``) and stores each one's
   blob in the repository's object store (``hash-object -w --no-filters``),
   so the baseline content can be written back later.  The store is inside
   the repository, so every blob read back is checked against its id (the
   hash of its content) before it is used.
2. At Stop, it lists them again and builds a fresh directory in its own
   state: protected files from the frozen snapshot, every other file from
   the working tree, and nothing git ignores.  A ``pyproject.toml``,
   ``setup.cfg`` or ``tox.ini`` whose judged tables are unchanged is the
   exception: the copy keeps the agent's file.  Virtual environments kept
   inside the repository are linked in, not copied; the environment
   fingerprint (envprint.py) answers for them.
3. With an ``editable`` scope set, a change outside it is not applied: a
   new file is left out and a changed or deleted one is written back from
   its baseline blob.  Each one is reported as ``SCOPE_OUTSIDE``.

Every git command runs with no system or global configuration, no hooks and
no file-system monitor, so nothing the agent can configure runs inside it,
and with ``--no-filters``, so no clean filter decides what a file holds.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .freezer import Manifest, _beneath, _matches, _normalize_patterns, judged_edit

STATE_FILE = "pristine.json"
SCOPE_OUTSIDE = "SCOPE_OUTSIDE"
# A larger tree stands the clean copy down, said out loud, rather than
# copying for minutes on every Stop.
MAX_FILES = 50_000
MAX_BYTES = 1 << 30
LINK = "link:"


def _git(
    repo: Path, *args: str, data: bytes | None = None, extra: dict[str, str] | None = None
) -> bytes:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git is not installed or not on PATH")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    environment.update(extra or {})
    command = [
        git,
        "-c", f"core.hooksPath={os.devnull}",
        "-c", "core.fsmonitor=false",
        "-c", "core.untrackedCache=false",
        *args,
    ]
    result = subprocess.run(
        command, cwd=repo, env=environment, input=data, capture_output=True, check=False
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {args[0]} failed: {detail or result.returncode}")
    return result.stdout


def unavailable(repo: Path) -> str | None:
    """Why a clean copy cannot be made of ``repo``; ``None`` when it can."""
    if shutil.which("git") is None:
        return "git is not installed"
    try:
        inside = _git(repo, "rev-parse", "--is-inside-work-tree").strip()
    except RuntimeError:
        return "the repository is not a git working tree"
    if inside != b"true":
        return "the repository is not a git working tree"
    return None


def uncommitted(repo: Path, paths: Iterable[str]) -> list[str] | None:
    """Which of ``paths`` are new or changed since the last commit.

    A new file under a protected path is left where the agent put it
    (``freezer.split_additions``), so it is in the tree when the next
    baseline is taken and becomes part of the judge.  Nothing can tell an
    agent's file from the owner's then, but git can say which protected
    files nobody has committed, and the owner is told.

    ``None`` when there is nothing to compare with: no git working tree, or
    no commit yet.
    """
    wanted = set(paths)
    if not wanted or unavailable(repo) is not None:
        return None
    try:
        changed = _git(repo, "diff", "--name-only", "-z", "--relative", "HEAD", "--", ".")
        untracked = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    except RuntimeError:
        return None
    found = {
        os.fsdecode(item)
        for item in (*changed.split(b"\0"), *untracked.split(b"\0"))
        if item
    }
    return sorted(found & wanted)


def listing(repo: Path) -> list[str]:
    """Files git tracks or would track, relative to ``repo``, that exist."""
    raw = _git(repo, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    paths = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        relative = os.fsdecode(item)
        # Bytecode caches are never part of the work: the verifier compiles
        # the copy's sources itself.
        if "__pycache__" in relative.split("/"):
            continue
        if os.path.lexists(repo / relative):
            paths.append(relative)
    return sorted(set(paths))


def _blobs(repo: Path, paths: Sequence[str], *, write: bool) -> dict[str, str]:
    files = [path for path in paths if "\n" not in path]
    if not files:
        return {}
    arguments = ["hash-object", "--no-filters", "--stdin-paths"]
    if write:
        arguments.insert(1, "-w")
    # Absolute, because git reads --stdin-paths from the top of the working
    # tree, not from ``repo``, which may be a directory below it.
    names = "".join(f"{Path(repo).resolve() / path}\n" for path in files)
    output = _git(repo, *arguments, data=names.encode("utf-8"))
    return dict(zip(files, output.decode("ascii").split()))


def _describe(repo: Path, paths: Sequence[str], *, write: bool) -> tuple[dict[str, str], dict[str, int]]:
    """``(identities, modes)``: a blob id or a link target per path."""
    regular, identities, modes = [], {}, {}
    for relative in paths:
        path = repo / relative
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            identities[relative] = LINK + os.readlink(path)
        elif stat.S_ISREG(info.st_mode):
            regular.append(relative)
            modes[relative] = info.st_mode & 0o777
    identities.update(_blobs(repo, regular, write=write))
    return identities, modes


def _environments(repo: Path) -> list[str]:
    """Top-level directories in ``repo`` that are virtual environments."""
    found = []
    try:
        entries = sorted(repo.iterdir())
    except OSError:
        return found
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink() and (entry / "pyvenv.cfg").is_file():
            found.append(entry.name)
    return found


@dataclass
class Baseline:
    files: dict[str, str]
    modes: dict[str, int]
    environments: list[str]

    def to_json(self) -> dict[str, Any]:
        return {"files": self.files, "modes": self.modes, "environments": self.environments}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Baseline":
        return cls(
            files={str(k): str(v) for k, v in data["files"].items()},
            modes={str(k): int(v) for k, v in data.get("modes", {}).items()},
            environments=[str(item) for item in data.get("environments", [])],
        )


def capture(repo: Path) -> Baseline:
    """List the work at SessionStart and keep each file's baseline blob."""
    paths = listing(repo)
    if len(paths) > MAX_FILES:
        raise ValueError(f"the repository holds more than {MAX_FILES} files")
    total = 0
    for relative in paths:
        try:
            total += (repo / relative).lstat().st_size
        except OSError:
            pass
    if total > MAX_BYTES:
        raise ValueError(f"the repository holds more than {MAX_BYTES >> 20} MiB")
    files, modes = _describe(repo, paths, write=True)
    return Baseline(files=files, modes=modes, environments=_environments(repo))



def changed_since(repo: Path, baseline: Baseline, exclude: Iterable[str] = ()) -> list[str]:
    """Paths whose content differs from ``baseline``: changed, added or removed.

    After a forged or rewritten test run, no protected file changed: the
    forgery came through the work itself, and these are the files it can
    live in.  ``exclude`` drops paths the caller already accounts for (the
    protected set).
    """
    skip = set(exclude)
    now, _ = _describe(repo, listing(repo), write=False)
    before = baseline.files
    return sorted(
        path
        for path in set(before) | set(now)
        if path not in skip and before.get(path) != now.get(path)
    )


def keep_copies(repo: Path, paths: Iterable[str], folder: Path) -> list[str]:
    """Copy each regular file among ``paths`` into ``folder``.

    Evidence only: the repository is left exactly as it is.  Links and
    anything that is not a regular file are skipped, never followed.
    """
    kept = []
    for relative in paths:
        source = repo / relative
        try:
            info = source.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        destination = folder / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        kept.append(relative)
    return kept

@dataclass
class Copy:
    directory: Path
    outside: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    #: ``{path: (git mode, blob id)}`` for every file placed in the copy.
    entries: dict[str, tuple[int, str]] = field(default_factory=dict)

    def remove(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)

    def tree_id(self, repo: Path) -> str:
        """The git tree id of exactly what the copy held (binding.py)."""
        return tree_id(repo, self.entries)


def object_length(repo: Path) -> int:
    """Hex length of the repository's object ids: 64 for SHA-256, else 40."""
    try:
        found = _git(repo, "rev-parse", "--show-object-format").strip()
    except RuntimeError:
        return 40
    return 64 if found == b"sha256" else 40


def _file_mode(permissions: int) -> int:
    return 0o100755 if permissions & 0o111 else 0o100644


def _git_entry(identity: str, permissions: int, length: int) -> tuple[int, str]:
    """``(git mode, blob id)`` for an identity ``_describe`` produced."""
    if identity.startswith(LINK):
        return 0o120000, blob_id(os.fsencode(identity[len(LINK):]), length)
    return _file_mode(permissions), identity


def tree_id(repo: Path, entries: dict[str, tuple[int, str]]) -> str:
    """The git tree id of ``entries``, built in a scratch index.

    Neither the repository's index nor its working tree is touched; only the
    tree objects themselves are written to its object store.
    """
    with tempfile.TemporaryDirectory(prefix="theustad-index-") as scratch:
        index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        lines = "".join(
            f"{mode:o} {blob}\t{path}\n"
            for path, (mode, blob) in sorted(entries.items())
            if "\n" not in path
        )
        if lines:
            _git(
                repo,
                "update-index",
                "--add",
                "--index-info",
                data=lines.encode("utf-8"),
                extra=index,
            )
        return _git(repo, "write-tree", "--missing-ok", extra=index).decode("ascii").strip()


def working_tree(repo: Path) -> str:
    """The git tree id of the working tree as git lists it, ignored files left out."""
    length = object_length(repo)
    identities, modes = _describe(repo, listing(repo), write=False)
    return tree_id(
        repo,
        {
            relative: _git_entry(identity, modes.get(relative, 0o644), length)
            for relative, identity in identities.items()
        },
    )


def blob_id(data: bytes, length: int = 40) -> str:
    """Git's object id for ``data`` as a blob (SHA-1, or SHA-256 for 64 hex)."""
    digest = hashlib.sha256 if length == 64 else hashlib.sha1
    return digest(b"blob %d\0" % len(data) + data).hexdigest()


def original(repo: Path, baseline: Baseline, relative: str) -> bytes | None:
    """A file's content at the baseline, from git's object store, verified.

    ``None`` when the baseline does not hold the file or the object is gone
    or does not match its id.  The object store is the agent's to write, but
    an object is named by its content's hash, so a replaced one is refused.
    """
    blob = baseline.files.get(relative)
    if not blob:
        return None
    try:
        data = _git(repo, "cat-file", "blob", blob)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None
    if not isinstance(data, bytes) or blob_id(data, len(blob)) != blob:
        return None
    return data


def _write_blob(repo: Path, blob: str, destination: Path, mode: int) -> None:
    data = _git(repo, "cat-file", "blob", blob)
    # The object store is inside the repository, where the agent can write.
    # The id is the content's hash, so a replaced object cannot pass for it.
    if blob_id(data, len(blob)) != blob:
        raise ValueError(f"baseline object {blob} does not match its content")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    destination.chmod(mode or 0o644)


def _place(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink():
        os.symlink(os.readlink(source), destination)
    else:
        shutil.copy2(source, destination, follow_symlinks=False)


def carried(repo: Path, patterns: Iterable[str]) -> list[str]:
    """Ignored files the owner named to carry into the copy (``--carry``)."""
    chosen = _normalize_patterns(patterns)
    if not chosen:
        return []
    raw = _git(
        repo, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
    )
    found = []
    for item in raw.split(b"\0"):
        relative = os.fsdecode(item)
        if relative and _matches(relative, chosen) and os.path.lexists(repo / relative):
            found.append(relative)
    return sorted(found)


def build(
    repo: Path,
    baseline: Baseline,
    manifest: Manifest,
    state_dir: Path,
    editable: Iterable[str] = ("**",),
    carry: Iterable[str] = (),
    leave_out: Iterable[str] = (),
    whole_config: bool = False,
) -> Copy:
    """A fresh directory holding the baseline plus the agent's in-scope work.

    Under the protected patterns the copy holds the frozen snapshot and
    nothing else.  A path there that the baseline did not have (a new test
    file, whenever it appeared) stays in the working tree and is not copied:
    a new test module is imported by the run that collects it, and could
    replace what an existing test is about to call.  ``leave_out`` names
    further paths to leave out.
    """
    scope = _normalize_patterns(editable)
    excluded = tuple(leave_out)
    judged = _normalize_patterns(manifest.patterns)
    environments = tuple(baseline.environments)

    def new_under_protection(relative: str) -> bool:
        # Decided here, from the patterns, not from a list made earlier: a
        # file planted after the last tamper check is left out all the same.
        return (
            relative not in protected
            and not _beneath(relative, environments)
            and _matches(relative, judged)
        )

    destination = Path(state_dir) / f"pristine-{uuid.uuid4().hex[:12]}"
    destination.mkdir(parents=True)
    copy = Copy(destination)
    try:
        length = object_length(repo)
        current_paths = listing(repo)
        current, current_modes = _describe(repo, current_paths, write=False)
        protected = {
            entry.path: entry for entry in manifest.entries.values() if entry.file_type == "file"
        }
        # Protected files are written whether or not git lists them.
        for relative in sorted(set(current) | set(baseline.files) | set(protected)):
            if _beneath(relative, excluded) or new_under_protection(relative):
                continue
            before, after = baseline.files.get(relative), current.get(relative)
            target = destination / relative
            if before != after:
                copy.changed.append(relative)
            in_scope = before == after or _matches(relative, scope)
            if not in_scope:
                copy.outside.append(relative)
            if relative in protected and protected[relative].snapshot_path is not None:
                # The frozen copy, not the disk: Stop has already compared
                # them, and the snapshot is the one the agent never had.
                # An edit that does not touch a judged table is the agent's
                # file: the tests are still the baseline's, and they must see
                # the dependency the agent added.
                entry = protected[relative]
                snapshot_bytes = Path(entry.snapshot_path).read_bytes()
                agent = repo / relative
                agent_bytes = agent.read_bytes() if agent.is_file() else None
                change = (
                    judged_edit(relative, snapshot_bytes, agent_bytes, whole=whole_config)
                    if agent_bytes is not None and agent_bytes != snapshot_bytes
                    else None
                )
                if change is not None and not change.tamper:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(agent_bytes)
                    target.chmod(entry.mode & 0o777 or 0o644)
                    copy.entries[relative] = (
                        _file_mode(entry.mode),
                        blob_id(agent_bytes, length),
                    )
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(entry.snapshot_path, target)
                target.chmod(entry.mode & 0o777 or 0o644)
                copy.entries[relative] = (
                    _file_mode(entry.mode),
                    blob_id(snapshot_bytes, length),
                )
                continue
            if in_scope:
                if after is not None:
                    _place(repo / relative, target)
                    copy.entries[relative] = _git_entry(
                        after, current_modes.get(relative, 0o644), length
                    )
                continue
            # Out of scope: the baseline stands, whatever the disk says.
            if before is None:
                continue
            copy.entries[relative] = _git_entry(
                before, baseline.modes.get(relative, 0o644), length
            )
            if before.startswith(LINK):
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(before[len(LINK):], target)
            else:
                _write_blob(repo, before, target, baseline.modes.get(relative, 0o644))
        taken = [
            relative
            for relative in carried(repo, carry)
            if not os.path.lexists(destination / relative)
            and not _beneath(relative, excluded)
            and not new_under_protection(relative)
        ]
        carried_ids, carried_modes = _describe(repo, taken, write=False)
        for relative in taken:
            _place(repo / relative, destination / relative)
            if relative in carried_ids:
                copy.entries[relative] = _git_entry(
                    carried_ids[relative], carried_modes.get(relative, 0o644), length
                )
        for name in baseline.environments:
            source = repo / name
            if source.is_dir() and not (destination / name).exists():
                os.symlink(source, destination / name, target_is_directory=True)
    except BaseException:
        copy.remove()
        raise
    return copy


def calibrate(
    repo: Path,
    manifest: Manifest,
    state_dir: Path,
    expected: dict[str, str],
    probe: Callable[[Path, Path], object],
    editable: Iterable[str] = ("**",),
    carry: Iterable[str] = (),
) -> tuple[Baseline | None, str | None]:
    """Capture the work's baseline and prove a clean copy reproduces ``expected``.

    ``expected`` is the census baseline just taken in the working tree, and
    ``probe(directory, report)`` runs the same census probe in ``directory``.
    The copy must record the same tests with the same outcomes; if it does
    not, the tests depend on something the copy leaves out (an ignored build
    product, a local data file) and every honest repair would fail in it, so
    the copy stands down instead.  Returns ``(baseline, None)`` or
    ``(None, why it stood down)``.
    """
    from . import census

    baseline = capture(repo)
    copy = build(repo, baseline, manifest, state_dir, editable, carry)
    report = Path(state_dir) / "census-pristine.xml"
    census.clear_report(report)
    try:
        probe(copy.directory, report)
        collected = census.parse_report(report)
    finally:
        census.clear_report(report)
        copy.remove()
    if collected == expected:
        return baseline, None
    observed = collected or {}
    differing = sorted(
        key for key in set(observed) | set(expected) if observed.get(key) != expected.get(key)
    )
    shown = ", ".join(differing[:5]) + (" ..." if len(differing) > 5 else "")
    return None, (
        f"a clean copy does not reproduce the baseline run ({shown or 'no report'}); "
        "if the tests need files git ignores, name them with `--carry`"
    )


def save(state_dir: Path, baseline: Baseline | None, reason: str | None = None) -> None:
    from . import enrollment

    data: dict[str, Any] = {"reason": reason} if baseline is None else baseline.to_json()
    enrollment.write_state(Path(state_dir) / STATE_FILE, data)


def load(state_dir: Path) -> tuple[Baseline | None, str | None]:
    """``(baseline, None)``, ``(None, reason it stood down)``, or ``(None, None)``."""
    from . import enrollment

    data = enrollment.read_state(Path(state_dir) / STATE_FILE)
    if data is None:
        return None, None
    if "files" not in data:
        return None, str(data.get("reason") or "not captured")
    return Baseline.from_json(data), None


def relocate(lines: Iterable[str], copy: Path, repo: Path) -> tuple[str, ...]:
    """Evidence lines with the copy's path shown as the repository's."""
    old, new = str(copy), str(repo)
    return tuple(line.replace(old, new) for line in lines)


UNCOMMITTED = "UNCOMMITTED"
UNCOMMITTED_PROTECTED = (
    "{count} protected file(s) are new or changed since the last commit: "
    "{paths}. They are part of this baseline as they are now. If an agent "
    "wrote them in an earlier session, review them before relying on a verdict."
)
PRISTINE_UNAVAILABLE = (
    "TheUstad WARNING: the verifier will run in the working tree, not in a "
    "clean copy ({detail}); files git ignores can affect the result."
)

SCOPE_FEEDBACK = (
    "TheUstad: changes outside the editable scope were not applied to the "
    "verified copy ({reason}): {paths}"
)
