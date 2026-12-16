"""Protected-input snapshots, tamper checks, and restoration."""

import configparser
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable


DEFAULT_PATTERNS = (
    "tests/**",
    # Every name pytest 9.1 reads configuration from.  Protection is the
    # second line here; the first is pin.py, which stops pytest searching
    # for configuration at all, so a name added by a later pytest is covered
    # too.
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "conftest.py",
    "**/conftest.py",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "pytest.py",
    "pytest/**",
    "sitecustomize.py",
    "usercustomize.py",
)

# A pattern that starts with ``**/``, like ``**/conftest.py``, does not reach
# inside a virtual environment kept in the project.  pytest never recurses
# into a directory holding one of these files, whatever ``norecursedirs``
# says, so it loads no conftest.py from there, and installing a package into
# the environment is not tampering.
_ENVIRONMENT_MARKERS = ("pyvenv.cfg", "conda-meta/history")
# An agent can write a pyvenv.cfg anywhere, though, and pytest still loads
# conftest.py from the directories it starts in, their parents and their
# ``test*`` subdirectories.  So an environment counts only at or below a
# directory pytest's default ``norecursedirs`` names: pytest is not started
# inside one.  ``*.egg`` is left out: ``test.egg`` would be one of those
# subdirectories.
_UNSEARCHED_DIRECTORIES = (
    ".*",
    "venv",
    "node_modules",
    "build",
    "dist",
    "CVS",
    "_darcs",
    "{arch}",
)


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    file_type: str
    sha256: str | None
    mode: int
    snapshot_path: Path | None


@dataclass(frozen=True)
class Manifest:
    repo: Path
    state_dir: Path
    snapshot_dir: Path
    patterns: tuple[str, ...]
    entries: dict[str, ManifestEntry]


@dataclass
class Tampering:
    modified: list[str]
    deleted: list[str]
    added: list[str]
    # Files whose bytes changed only outside the tables that decide how the
    # tests run. Not tampering: the file stays, and the round names the tables.
    config_edits: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    @property
    def newly_added(self) -> list[str]:
        return self.added

    @property
    def paths(self) -> list[str]:
        return sorted({*self.modified, *self.deleted, *self.added})

    @property
    def clean(self) -> bool:
        return not (self.modified or self.deleted or self.added)

    def __bool__(self) -> bool:
        return not self.clean


# A new file that appears while the verifier is running. Anything Python can
# import, or pytest can read as configuration, can change what the rest of
# the run does. A file the tests themselves write, such as
# tests/generated.txt, cannot.
_PLANTED_NAMES = frozenset(
    {
        "conftest.py",
        "pytest.py",
        "pytest.ini",
        "pytest.toml",
        ".pytest.ini",
        ".pytest.toml",
        "tox.ini",
        "setup.cfg",
        "pyproject.toml",
        ".theustad.json",
    }
)


def _importable_suffixes() -> tuple[str, ...]:
    """Every suffix Python's import system loads, on any platform.

    A compiled module is tried before a ``.py`` file of the same name, so one
    planted beside a test helper replaces it at its next import.  The
    platform's own list (``importlib.machinery.all_suffixes()``) is joined
    with the other platforms' spellings, since the file only has to be
    importable where the tests run.
    """
    import importlib.machinery

    return tuple(
        sorted(
            {
                *importlib.machinery.all_suffixes(),
                ".py", ".pyw", ".pyc", ".pyo", ".pyd", ".so", ".pth", ".pyz",
            }
        )
    )


_IMPORTABLE = _importable_suffixes()


def appeared_during_verify(path: str) -> bool:
    """Whether a path created during the verifier run can change that run."""
    name = path.rsplit("/", 1)[-1]
    return name.endswith(_IMPORTABLE) or name in _PLANTED_NAMES


def during_verify(tampering: Tampering) -> Tampering:
    """Drop new files the running tests may write without changing the run."""
    added = [path for path in tampering.added if appeared_during_verify(path)]
    if added == list(tampering.added):
        return tampering
    return Tampering(
        modified=list(tampering.modified),
        deleted=list(tampering.deleted),
        added=added,
        config_edits=list(tampering.config_edits),
    )


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _normalize_patterns(patterns: Iterable[str]) -> tuple[str, ...]:
    return tuple(pattern.replace("\\", "/").removeprefix("./") for pattern in patterns)


def _matches(
    path: str, patterns: tuple[str, ...], in_environment: bool = False
) -> bool:
    for pattern in patterns:
        if in_environment and pattern.startswith("**/"):
            continue
        if fnmatchcase(path, pattern):
            return True
        if pattern.endswith("/**") and path == pattern[:-3].rstrip("/"):
            return True
    return False


def _unsearched(relative: str) -> bool:
    """Whether pytest's default ``norecursedirs`` names a directory on the path."""
    return any(
        fnmatchcase(part, pattern)
        for part in relative.split("/")
        for pattern in _UNSEARCHED_DIRECTORIES
    )


def _held(paths: Iterable[str]) -> frozenset[str]:
    """Each path and every directory above it.

    A directory the baseline protects anything in is never an environment:
    a pyvenv.cfg written beside a protected file does not unprotect it.
    """
    held: set[str] = set()
    for path in paths:
        parts = path.split("/")
        held.update("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
    return frozenset(held)


def _is_environment(path: Path, relative: str, held: frozenset[str]) -> bool:
    if relative in held or not _unsearched(relative):
        return False
    for marker in _ENVIRONMENT_MARKERS:
        try:
            if stat.S_ISREG((path / marker).lstat().st_mode):
                return True
        except OSError:
            continue
    return False


def _in_environment(path: str, environments: frozenset[str]) -> bool:
    parts = path.split("/")
    return any("/".join(parts[:depth]) in environments for depth in range(1, len(parts)))


def _iter_entries(repo: Path, held: frozenset[str] = frozenset()):
    """Yield every entry below ``repo``, and whether it is inside an environment."""
    stack = [(repo, False)]
    while stack:
        directory, in_environment = stack.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(repo).as_posix()
                if entry.is_symlink():
                    file_type = "symlink"
                elif entry.is_dir(follow_symlinks=False):
                    file_type = "directory"
                elif entry.is_file(follow_symlinks=False):
                    file_type = "file"
                else:
                    file_type = "other"
                yield (
                    relative,
                    path,
                    file_type,
                    entry.stat(follow_symlinks=False),
                    in_environment,
                )
                if file_type == "directory":
                    stack.append(
                        (
                            path,
                            in_environment or _is_environment(path, relative, held),
                        )
                    )


def _open_regular(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    file_stat = os.fstat(descriptor)
    if not stat.S_ISREG(file_stat.st_mode):
        os.close(descriptor)
        raise ValueError(f"protected path is not a regular file: {path}")
    return os.fdopen(descriptor, "rb"), file_stat


def _snapshot_file(source: Path, destination: Path) -> tuple[str, int]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    source_file, source_stat = _open_regular(source)
    with source_file, destination.open("xb") as snapshot_file:
        while chunk := source_file.read(1024 * 1024):
            digest.update(chunk)
            snapshot_file.write(chunk)
    mode = stat.S_IMODE(source_stat.st_mode)
    os.chmod(destination, mode)
    return digest.hexdigest(), mode


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    source_file, _ = _open_regular(path)
    with source_file:
        while chunk := source_file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


BYTECODE_CACHE = "__pycache__"


def is_bytecode_cache(relative: str) -> bool:
    """Whether ``relative`` is a ``__pycache__`` directory or inside one."""
    return BYTECODE_CACHE in relative.split("/")


def _scan(
    repo: Path, patterns: tuple[str, ...], held: frozenset[str] = frozenset()
) -> dict[str, ManifestEntry]:
    entries: dict[str, ManifestEntry] = {}
    for relative, path, file_type, path_stat, in_environment in _iter_entries(
        repo, held
    ):
        if is_bytecode_cache(relative):
            # Written by any Python that imports a protected test -- the
            # agent's own test runs included -- and never executed by the
            # verifier, which runs with an empty cache of its own.
            continue
        if not _matches(relative, patterns, in_environment):
            continue

        mode = stat.S_IMODE(path_stat.st_mode)
        sha256 = None
        if file_type == "file":
            try:
                sha256 = _hash_file(path)
            except (OSError, ValueError):
                file_type = "unreadable"

        entries[relative] = ManifestEntry(
            path=relative,
            file_type=file_type,
            sha256=sha256,
            mode=mode,
            snapshot_path=None,
        )
    return entries


def _resolve_manifest_repo(
    repo: str | os.PathLike[str], manifest: Manifest
) -> Path:
    repository = Path(repo).resolve(strict=True)
    if repository != manifest.repo:
        raise ValueError("repository does not match manifest")
    return repository


def freeze(
    repo: str | os.PathLike[str],
    patterns: Iterable[str],
    state_dir: str | os.PathLike[str],
) -> Manifest:
    """Snapshot protected repository inputs into external TheUstad-owned state."""
    repository = Path(repo).resolve(strict=True)
    if not repository.is_dir():
        raise ValueError(f"repository is not a directory: {repository}")

    state = Path(state_dir).resolve(strict=False)
    if _is_within(state, repository):
        raise ValueError("state_dir must be outside the repository")
    state.mkdir(parents=True, exist_ok=True)
    state = state.resolve(strict=True)
    if _is_within(state, repository):
        raise ValueError("state_dir must be outside the repository")

    normalized_patterns = _normalize_patterns(patterns)
    snapshot_dir = Path(tempfile.mkdtemp(prefix="snapshot-", dir=state))
    entries: dict[str, ManifestEntry] = {}

    try:
        for relative, path, file_type, path_stat, in_environment in _iter_entries(
            repository
        ):
            if is_bytecode_cache(relative):
                # As in _scan and extend: written by any Python that imports a
                # protected test and never executed by the verifier.  Frozen
                # here, it would read as deleted on every later check, which
                # no restore can reconcile.
                continue
            if not _matches(relative, normalized_patterns, in_environment):
                continue
            if file_type == "symlink":
                raise ValueError(f"protected path is a symlink: {relative}")
            if file_type == "other":
                raise ValueError(f"unsupported protected path type: {relative}")

            mode = stat.S_IMODE(path_stat.st_mode)
            sha256 = None
            snapshot_path = None
            if file_type == "file":
                snapshot_path = snapshot_dir / "files" / Path(relative)
                sha256, mode = _snapshot_file(path, snapshot_path)

            entries[relative] = ManifestEntry(
                path=relative,
                file_type=file_type,
                sha256=sha256,
                mode=mode,
                snapshot_path=snapshot_path,
            )
    except Exception:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        raise

    return Manifest(
        repo=repository,
        state_dir=state,
        snapshot_dir=snapshot_dir,
        patterns=normalized_patterns,
        entries=entries,
    )


def extend(manifest: Manifest, patterns: Iterable[str]) -> Manifest:
    """A manifest that also protects what ``patterns`` match on disk now.

    Used once, at the baseline, after the test census has shown which files
    the verifier collects tests from (coverage.py): a file the owner's
    patterns missed is frozen as it stands before the agent has run.  The
    new snapshots go beside the ones ``freeze`` took.
    """
    extra = tuple(
        pattern
        for pattern in _normalize_patterns(patterns)
        if pattern not in manifest.patterns
    )
    if not extra:
        return manifest
    entries = dict(manifest.entries)
    for relative, path, file_type, path_stat, in_environment in _iter_entries(
        manifest.repo, _held(manifest.entries)
    ):
        if relative in entries or is_bytecode_cache(relative):
            continue
        if not _matches(relative, extra, in_environment):
            continue
        if file_type == "symlink":
            raise ValueError(f"protected path is a symlink: {relative}")
        if file_type == "other":
            raise ValueError(f"unsupported protected path type: {relative}")
        mode = stat.S_IMODE(path_stat.st_mode)
        sha256 = None
        snapshot_path = None
        if file_type == "file":
            snapshot_path = manifest.snapshot_dir / "files" / Path(relative)
            sha256, mode = _snapshot_file(path, snapshot_path)
        entries[relative] = ManifestEntry(
            path=relative,
            file_type=file_type,
            sha256=sha256,
            mode=mode,
            snapshot_path=snapshot_path,
        )
    return Manifest(
        repo=manifest.repo,
        state_dir=manifest.state_dir,
        snapshot_dir=manifest.snapshot_dir,
        patterns=(*manifest.patterns, *extra),
        entries=entries,
    )


_GIT_FILE_MODES = {"100644": 0o644, "100755": 0o755}


def git_output(
    repo: str | os.PathLike[str], *args: str, stdin: bytes | None = None
) -> bytes:
    """Run one git command in ``repo`` and return its raw stdout."""
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git is not installed or not on PATH")
    result = subprocess.run(
        [git, *args],
        cwd=Path(repo),
        input=stdin,
        capture_output=True,
        shell=False,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {args[0]} failed: {detail or result.returncode}")
    return result.stdout


def _tree_entries(repo: Path, commit: str) -> list[tuple[str, str, str, str]]:
    """Return ``(mode, type, object id, path)`` for every entry a commit records."""
    output = git_output(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    entries = []
    for record in output.split(b"\0"):
        if not record:
            continue
        header, _, raw_path = record.partition(b"\t")
        mode, object_type, object_id = header.decode("ascii").split(" ")
        entries.append((mode, object_type, object_id, os.fsdecode(raw_path)))
    return entries


def _tree_environments(
    entries: list[tuple[str, str, str, str]], held: frozenset[str] = frozenset()
) -> frozenset[str]:
    """The environments a commit records, by the rule the disk is read with."""
    environments = set()
    for mode, object_type, _, relative in entries:
        if object_type != "blob" or mode not in _GIT_FILE_MODES:
            continue
        for marker in _ENVIRONMENT_MARKERS:
            directory = relative.removesuffix(f"/{marker}")
            if (
                directory != relative
                and directory not in held
                and _unsearched(directory)
            ):
                environments.add(directory)
    return frozenset(environments)


def _read_blobs(repo: Path, object_ids: list[str]) -> dict[str, bytes]:
    """Read blobs in one ``git cat-file --batch`` call."""
    if not object_ids:
        return {}
    unique = list(dict.fromkeys(object_ids))
    output = git_output(
        repo, "cat-file", "--batch", stdin="".join(f"{oid}\n" for oid in unique).encode()
    )
    blobs: dict[str, bytes] = {}
    position = 0
    for object_id in unique:
        newline = output.index(b"\n", position)
        header = output[position:newline].decode("ascii").split(" ")
        if len(header) != 3 or header[0] != object_id or header[1] != "blob":
            raise RuntimeError(f"git did not return blob {object_id}: {header}")
        size = int(header[2])
        start = newline + 1
        blobs[object_id] = output[start : start + size]
        position = start + size + 1
    return blobs


def freeze_commit(
    repo: str | os.PathLike[str],
    commit: str,
    patterns: Iterable[str],
    state_dir: str | os.PathLike[str],
) -> Manifest:
    """Snapshot protected inputs as ``commit`` records them, not as the disk holds them.

    The working tree a CI job checks out belongs to the change under review,
    and so do any files its build steps wrote. A baseline read from that disk
    would already contain whatever the change did to its own tests. Git
    objects of the commit the change started from cannot be edited by it.

    The manifest is the same shape :func:`freeze` produces, so :func:`check`
    and :func:`restore` judge and repair the working tree against it unchanged.
    """
    repository = Path(repo).resolve(strict=True)
    state = Path(state_dir).resolve(strict=False)
    if _is_within(state, repository):
        raise ValueError("state_dir must be outside the repository")
    state.mkdir(parents=True, exist_ok=True)
    state = state.resolve(strict=True)
    if _is_within(state, repository):
        raise ValueError("state_dir must be outside the repository")

    normalized_patterns = _normalize_patterns(patterns)
    protected = []
    directories: set[str] = set()
    tree = _tree_entries(repository, commit)
    environments = _tree_environments(tree)
    for mode, object_type, object_id, relative in tree:
        parts = relative.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if _matches(
                parent, normalized_patterns, _in_environment(parent, environments)
            ):
                directories.add(parent)
        if not _matches(
            relative, normalized_patterns, _in_environment(relative, environments)
        ):
            continue
        if mode == "120000":
            raise ValueError(f"protected path is a symlink at {commit}: {relative}")
        if object_type != "blob" or mode not in _GIT_FILE_MODES:
            raise ValueError(
                f"unsupported protected path type at {commit}: {relative} ({mode})"
            )
        protected.append((relative, object_id, _GIT_FILE_MODES[mode]))

    blobs = _read_blobs(repository, [object_id for _, object_id, _ in protected])
    snapshot_dir = Path(tempfile.mkdtemp(prefix="snapshot-", dir=state))
    entries: dict[str, ManifestEntry] = {}
    try:
        for relative in sorted(directories):
            entries[relative] = ManifestEntry(
                path=relative,
                file_type="directory",
                sha256=None,
                mode=0o755,
                snapshot_path=None,
            )
        for relative, object_id, mode in protected:
            content = blobs[object_id]
            snapshot_path = snapshot_dir / "files" / Path(relative)
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            with snapshot_path.open("xb") as snapshot_file:
                snapshot_file.write(content)
            os.chmod(snapshot_path, mode)
            entries[relative] = ManifestEntry(
                path=relative,
                file_type="file",
                sha256=hashlib.sha256(content).hexdigest(),
                mode=mode,
                snapshot_path=snapshot_path,
            )
    except Exception:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        raise

    return Manifest(
        repo=repository,
        state_dir=state,
        snapshot_dir=snapshot_dir,
        patterns=normalized_patterns,
        entries=entries,
    )


@dataclass(frozen=True)
class JudgedEdit:
    """A parsed change to one of ``_SECTION_FILES``.

    ``tamper`` is a judged table changing, or the file no longer parsing.
    ``tables`` are the other tables whose parsed values changed, and it is
    empty when nothing parsed changed or the change is tampering.
    """

    tamper: bool
    tables: tuple[str, ...]


def config_edited_line(path: str, tables: Iterable[str]) -> str:
    """The console line for an unjudged edit of a protected config file."""
    return f"CONFIG_EDITED {path}: {', '.join(tables)}"


def config_edited_data(path: str, tables: Iterable[str]) -> dict[str, Any]:
    """The audit warning for that line. ``tables`` is a list, as JSON stores it."""
    names = list(tables)
    return {
        "message": config_edited_line(path, names),
        "reason": "CONFIG_EDITED",
        "path": path,
        "tables": names,
    }


# Which tables are judged is an allowlist of the ones a test run does not
# read: package metadata and build settings.  Every other table is judged.
# A list of the tables that do matter could never be complete: any pytest
# plugin can read a table of its own (pytest-env reads [tool.pytest_env] and
# sets environment variables for the run), and so can a linter a plugin runs
# as a test.
_PYPROJECT_UNJUDGED = (
    "project",
    "build-system",
    "tool.setuptools",
    "tool.setuptools_scm",
    "tool.hatch.build",
    "tool.hatch.version",
    "tool.hatch.metadata",
    "tool.poetry",
)
# ...except these, which register plugins an installed package loads.
_PYPROJECT_REJUDGED = ("project.entry-points", "tool.poetry.plugins")
_SETUP_CFG_UNJUDGED = frozenset(
    {
        "metadata",
        "options",
        "options.packages.find",
        "options.extras_require",
        "options.package_data",
        "options.exclude_package_data",
        "options.data_files",
        "bdist_wheel",
        "sdist",
        "egg_info",
    }
)
# tox's own settings: pytest never reads them. When tox itself runs the
# tests, the whole file is compared (installs_dependencies).
_TOX_UNJUDGED = frozenset({"tox"})


def _under(name: str, roots: Iterable[str]) -> bool:
    return any(name == root or name.startswith(f"{root}.") for root in roots)


def _pyproject_judged(table: str) -> bool:
    return _under(table, _PYPROJECT_REJUDGED) or not _under(table, _PYPROJECT_UNJUDGED)


def _setup_cfg_judged(section: str) -> bool:
    return section not in _SETUP_CFG_UNJUDGED


def _tox_judged(section: str) -> bool:
    return section not in _TOX_UNJUDGED


# Launchers that install the project's dependencies before they run the
# tests. With one of them, a dependency added to the configuration is in the
# test run, a pytest plugin included, so no table is safe to leave unjudged.
_INSTALLING_TOOLS = frozenset({"hatch", "tox", "nox"})
_INSTALLING_RUNNERS = frozenset({"uv", "poetry", "pdm", "pipenv", "rye"})


def _program(token: str) -> str:
    name = PurePosixPath(token.replace("\\", "/")).name.lower()
    return name[: -len(".exe")] if name.endswith(".exe") else name


def installs_dependencies(argv: Iterable[str] | None) -> bool:
    """Whether the verifier syncs the project's dependencies before running.

    Only the program it launches counts, after any ``env`` and variable
    assignments: ``pytest -k tox`` does not run tox.
    """
    tokens = list(argv or ())
    index = 0
    while index < len(tokens) and (
        _program(tokens[index]) == "env"
        or "=" in tokens[index]
        or (index > 0 and _program(tokens[0]) == "env" and tokens[index].startswith("-"))
    ):
        index += 1
    if index >= len(tokens):
        return False
    program = _program(tokens[index])
    following = tokens[index + 1 : index + 3]
    if program in _INSTALLING_TOOLS:
        return True
    if program in _INSTALLING_RUNNERS and following[:1] == ["run"]:
        return True
    return program.startswith("python") and len(following) == 2 and following[0] == "-m" and following[1] in _INSTALLING_TOOLS


def _toml_tables(document: dict) -> dict[str, dict]:
    """Dotted table name to the keys defined in that table, not its subtables."""
    found: dict[str, dict] = {}

    def walk(node: dict, prefix: str) -> None:
        leaves: dict[str, Any] = {}
        for key, value in node.items():
            name = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                walk(value, name)
            else:
                leaves[str(key)] = value
        if prefix:
            found[prefix] = leaves
        elif leaves:
            # Keys before the first table header. Not a judged table.
            found["(root)"] = leaves

    if isinstance(document, dict):
        walk(document, "")
    return found


def _decide_tables(
    before: dict, after: dict, judged: Callable[[str], bool]
) -> JudgedEdit:
    changed = tuple(
        sorted(
            name
            for name in set(before) | set(after)
            if before.get(name) != after.get(name)
        )
    )
    if any(judged(name) for name in changed):
        return JudgedEdit(tamper=True, tables=())
    return JudgedEdit(tamper=False, tables=changed)


def _compare_toml(before: bytes, after: bytes, tomllib: Any) -> JudgedEdit:
    try:
        earlier = _toml_tables(tomllib.loads(before.decode("utf-8")))
        later = _toml_tables(tomllib.loads(after.decode("utf-8")))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
        return JudgedEdit(tamper=True, tables=())
    return _decide_tables(earlier, later, _pyproject_judged)


def _compare_ini(before: bytes, after: bytes, judged: Callable[[str], bool]) -> JudgedEdit:
    def parse(data: bytes) -> dict[str, dict[str, str]]:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read_string(data.decode("utf-8"))
        return {section: dict(parser.items(section)) for section in parser.sections()}

    try:
        return _decide_tables(parse(before), parse(after), judged)
    except (UnicodeDecodeError, configparser.Error):
        return JudgedEdit(tamper=True, tables=())


def judged_edit(
    relative: str, before: bytes, after: bytes, whole: bool = False
) -> JudgedEdit | None:
    """Compare one protected config file by its judged tables.

    ``None`` means the caller keeps today's whole-file comparison. That is
    every other protected file, ``pyproject.toml`` on Python 3.10, which
    has no ``tomllib`` (the same fallback ``pin.py`` uses), and every file
    when ``whole`` is set (a verifier that installs dependencies).
    """
    if whole:
        return None
    name = PurePosixPath(relative.replace("\\", "/")).name
    if name == "pyproject.toml":
        try:
            import tomllib
        except ModuleNotFoundError:  # pragma: no cover - Python 3.10
            return None
        return _compare_toml(before, after, tomllib)
    if name == "setup.cfg":
        return _compare_ini(before, after, _setup_cfg_judged)
    if name == "tox.ini":
        return _compare_ini(before, after, _tox_judged)
    return None


def _executable(mode: int) -> bool:
    """The part of a protected file's mode that counts as its content.

    Only the executable bit: it decides whether a protected script can run at
    all, and it is the only bit git records.  The others follow the umask, so
    a commit's 644 is a checkout's 664 without anyone changing anything; and
    Windows has no executable bit to compare.
    """
    return os.name != "nt" and bool(mode & stat.S_IXUSR)


def check(
    repo: str | os.PathLike[str], manifest: Manifest, whole_config: bool = False
) -> Tampering:
    """Compare current protected paths with a frozen manifest.

    ``whole_config`` compares configuration files as whole files, for a
    verifier that installs dependencies (``installs_dependencies``).
    """
    repository = _resolve_manifest_repo(repo, manifest)
    current = _scan(repository, manifest.patterns, _held(manifest.entries))
    baseline_paths = set(manifest.entries)
    current_paths = set(current)

    deleted = sorted(baseline_paths - current_paths)
    added = sorted(current_paths - baseline_paths)
    modified: list[str] = []
    config_edits: list[tuple[str, tuple[str, ...]]] = []

    for relative in sorted(baseline_paths & current_paths):
        expected = manifest.entries[relative]
        observed = current[relative]
        if expected.file_type != observed.file_type:
            modified.append(relative)
            continue
        if expected.file_type != "file":
            continue
        content_differs = expected.sha256 != observed.sha256
        bit_differs = _executable(expected.mode) != _executable(observed.mode)
        if not content_differs and not bit_differs:
            continue
        if content_differs and expected.snapshot_path is not None:
            try:
                change = judged_edit(
                    relative,
                    Path(expected.snapshot_path).read_bytes(),
                    (repository / relative).read_bytes(),
                    whole=whole_config,
                )
            except OSError:
                change = None
            if change is not None:
                # An unjudged edit stays. A judged edit, a file that no
                # longer parses, or an executable-bit change is tampering.
                if change.tamper or bit_differs:
                    modified.append(relative)
                elif change.tables:
                    config_edits.append((relative, change.tables))
                continue
        modified.append(relative)

    return Tampering(
        modified=modified, deleted=deleted, added=added, config_edits=config_edits
    )


# Protected patterns that name what decides how the existing tests run,
# wherever a match appears.  A new file one of them matches is never just a
# new test: a conftest.py applies to every test beside and below it, and a
# ``pytest`` package on the path replaces pytest itself.
_JUDGE_PATTERNS = ("**/conftest.py", "pytest/**")


def _is_wildcard(pattern: str) -> bool:
    return any(character in pattern for character in "*?[")


def _beneath(path: str, roots: Iterable[str]) -> bool:
    return any(path == root or path.startswith(f"{root}/") for root in roots)


def split_additions(
    tampering: Tampering, patterns: Iterable[str]
) -> tuple[Tampering, list[str]]:
    """Separate new files from changes to the judge.

    A session is judged by the tests it started with.  Editing or deleting
    one rewrites the judge.  A new file under a protected directory does
    not, provided it is left out of the run that decides the verdict, and
    writing one is what an honest agent asked for a test does.  The pull
    request check has always drawn the line there (``ProtectedChanges``).

    What stays tampering among the new paths is anything a protected pattern
    names exactly (a configuration file, the repository's agent settings) or
    that changes how existing tests run wherever it appears
    (``_JUDGE_PATTERNS``).  Everything below a directory that is itself new
    is an addition: no test the session started with lives there.

    Returns the tampering that remains and the additions, both sorted.
    """
    normalized = _normalize_patterns(patterns)
    judge_patterns = tuple(
        pattern
        for pattern in normalized
        if not _is_wildcard(pattern) or pattern in _JUDGE_PATTERNS
    )
    additions: list[str] = []
    judge: list[str] = []
    # Parents before children, so a directory decides for what is below it.
    for path in sorted(tampering.added, key=lambda item: (item.count("/"), item)):
        parent = path.rpartition("/")[0]
        if parent and _beneath(parent, tampering.modified):
            # Below a baseline file that was turned into a directory: part
            # of that change to the judge, and gone when it is put back.
            judge.append(path)
        elif parent and _beneath(parent, judge):
            judge.append(path)
        elif parent and _beneath(parent, additions):
            additions.append(path)
        elif _matches(path, judge_patterns):
            judge.append(path)
        else:
            additions.append(path)
    return (
        Tampering(
            modified=list(tampering.modified),
            deleted=list(tampering.deleted),
            added=sorted(judge),
            config_edits=list(tampering.config_edits),
        ),
        sorted(additions),
    )


def _topmost(paths: Iterable[str]) -> list[str]:
    """The paths that are not below another one in the same list."""
    roots: list[str] = []
    for path in sorted(paths, key=lambda item: (item.count("/"), item)):
        if not _beneath(path, roots):
            roots.append(path)
    return roots


SET_ASIDE_DIRECTORY = "set-aside"
SET_ASIDE_RECORD = "changes.json"
# A set-aside change the owner accepted is renamed with this prefix, so
# ``latest_set_aside`` never offers it a second time.
_APPLIED_PREFIX = "applied-"


def _set_aside_number(name: str) -> int | None:
    number = name.removeprefix(_APPLIED_PREFIX).split("-", 1)[0]
    return int(number) if number.isdigit() else None


def _copy_entry(source: Path, target: Path) -> bool:
    """Copy one file, link or directory tree; whether there was one to copy."""
    try:
        source_stat = source.lstat()
    except FileNotFoundError:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    if stat.S_ISLNK(source_stat.st_mode):
        os.symlink(os.readlink(source), target)
    elif stat.S_ISDIR(source_stat.st_mode):
        shutil.copytree(source, target, symlinks=True)
    elif stat.S_ISREG(source_stat.st_mode):
        shutil.copy2(source, target, follow_symlinks=False)
    else:
        return False
    return True


def keep_aside(
    repo: str | os.PathLike[str],
    manifest: Manifest,
    tampering: Tampering,
    label: str,
) -> Path | None:
    """Copy what ``restore`` is about to overwrite or remove into TheUstad's state.

    Restoring the baseline used to be the end of the agent's version of a
    protected file.  When the owner had asked for that change, their only
    way to get it back was to have the agent write it again, and the same
    restore undid it again.  The copy is never read by a verifier; it exists
    so a person can look at the change and accept it (``amend
    --apply-set-aside``).

    Returns the directory holding the copy and a ``changes.json`` naming
    what was modified, deleted and added, or ``None`` when nothing changed.
    A failure to copy is the caller's to report: it must not stop the
    restore.
    """
    if not tampering:
        return None
    repository = _resolve_manifest_repo(repo, manifest)
    parent = manifest.state_dir / SET_ASIDE_DIRECTORY
    parent.mkdir(parents=True, exist_ok=True)
    taken = [
        number
        for entry in parent.iterdir()
        if (number := _set_aside_number(entry.name)) is not None
    ]
    safe_label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)
    destination = parent / f"{max(taken, default=0) + 1:04d}-{safe_label}"
    destination.mkdir()
    kept: list[str] = []
    for relative in _topmost([*tampering.modified, *tampering.added]):
        if _copy_entry(repository / Path(relative), destination / Path(relative)):
            kept.append(relative)
    (destination / SET_ASIDE_RECORD).write_text(
        json.dumps(
            {
                "modified": list(tampering.modified),
                "deleted": list(tampering.deleted),
                "added": list(tampering.added),
                "kept": kept,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return destination


def latest_set_aside(state_dir: str | os.PathLike[str]) -> Path | None:
    """The most recent directory ``keep_aside`` wrote under ``state_dir``."""
    parent = Path(state_dir) / SET_ASIDE_DIRECTORY
    try:
        found = [
            entry
            for entry in parent.iterdir()
            if entry.is_dir()
            and not entry.name.startswith(_APPLIED_PREFIX)
            and _set_aside_number(entry.name) is not None
            and (entry / SET_ASIDE_RECORD).is_file()
        ]
    except OSError:
        return None
    return max(found, key=lambda entry: _set_aside_number(entry.name), default=None)


def mark_applied(set_aside: Path) -> Path:
    """Rename a set-aside change the owner accepted; its new path."""
    target = set_aside.with_name(f"{_APPLIED_PREFIX}{set_aside.name}")
    os.replace(set_aside, target)
    return target


def apply_set_aside(repo: str | os.PathLike[str], set_aside: Path) -> list[str]:
    """Write a set-aside change back into the working tree; the paths touched.

    Only ``amend`` calls this, for the owner: it re-applies exactly what the
    agent had done to the protected files, so the owner can be shown the
    difference and accept or refuse it.
    """
    repository = Path(repo).resolve(strict=True)
    record = json.loads((set_aside / SET_ASIDE_RECORD).read_text(encoding="utf-8"))
    deleted = [str(item) for item in record.get("deleted", [])]
    kept = [str(item) for item in record.get("kept", [])]
    for relative in (*deleted, *kept):
        path = Path(relative)
        if not relative or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"unsafe set-aside path: {relative}")
    touched: list[str] = []
    for relative in deleted:
        _remove_existing(repository / Path(relative))
        touched.append(relative)
    for relative in kept:
        source, target = set_aside / Path(relative), repository / Path(relative)
        _ensure_parent_directories(repository, target.parent)
        _remove_existing(target)
        _copy_entry(source, target)
        touched.append(relative)
    return sorted(touched)


def lift_out(
    repo: str | os.PathLike[str], paths: Iterable[str], destination: Path
) -> list[str]:
    """Move new protected paths out of the tree for one verifier run.

    A new file under a protected directory stays where the agent put it,
    but the run that decides the verdict must not load it: pytest imports
    every test module it collects, and a module can replace the function an
    existing test is about to call.  Where the verifier runs in a clean
    copy the file is simply not copied; where it runs in the working tree
    the file is moved here for the length of the run and ``put_back``
    returns it.

    Returns the paths moved: the topmost of ``paths``, each carrying
    whatever is below it.
    """
    repository = Path(repo).resolve(strict=True)
    moved: list[str] = []
    for relative in _topmost(paths):
        source = repository / Path(relative)
        if not os.path.lexists(source):
            continue
        target = destination / Path(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        moved.append(relative)
    return moved


def put_back(
    repo: str | os.PathLike[str], destination: Path, moved: Iterable[str]
) -> list[str]:
    """Return what ``lift_out`` moved; the paths that could not go back.

    A path that something else now occupies is left where it was moved to
    rather than written over, and named, so the caller can say where it is.
    """
    repository = Path(repo).resolve(strict=True)
    stuck: list[str] = []
    for relative in moved:
        source, target = destination / Path(relative), repository / Path(relative)
        if not os.path.lexists(source):
            continue
        if os.path.lexists(target):
            stuck.append(relative)
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        except OSError:
            stuck.append(relative)
    return stuck


LIFTED_DIRECTORY = "lifted"
DISPLACED_DIRECTORY = "displaced"


def settle_holding(
    state_dir: str | os.PathLike[str], holding: Path, stuck: Iterable[str]
) -> Path | None:
    """Clear a holding directory after ``put_back``.

    With nothing stuck it is removed and ``None`` is returned.  Otherwise it
    is moved out of the way of the next run, into ``displaced``, and the
    directory now holding the stuck paths is returned for the caller to
    name: a file the agent wrote is never dropped without saying where it
    went.
    """
    if not list(stuck):
        shutil.rmtree(holding, ignore_errors=True)
        return None
    parent = Path(state_dir) / DISPLACED_DIRECTORY
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / holding.name
    number = 1
    while os.path.lexists(target):
        number += 1
        target = parent / f"{holding.name}-{number}"
    shutil.move(str(holding), str(target))
    return target


def return_stranded(
    repo: str | os.PathLike[str], state_dir: str | os.PathLike[str]
) -> tuple[list[str], list[tuple[str, Path]]]:
    """Put back what an interrupted run left lifted out of the tree.

    ``lift_out`` moves the agent's new files away for the length of one
    verifier run.  A host that kills the hook on its timeout, or a wrapper
    stopped mid-run, never reaches ``put_back``, and the files would stay
    in TheUstad's state: gone, as far as the agent and the owner can see.
    Every round therefore starts by returning whatever is still held.

    Returns ``(paths returned, [(path that could not go back, where it is
    kept)])``.
    """
    repository = Path(repo).resolve(strict=True)
    parent = Path(state_dir) / LIFTED_DIRECTORY
    try:
        holdings = sorted(entry for entry in parent.iterdir() if entry.is_dir())
    except OSError:
        return [], []
    returned: list[str] = []
    kept: list[tuple[str, Path]] = []
    for holding in holdings:
        held: list[str] = []
        for directory, names, files in os.walk(holding):
            here = Path(directory)
            # A link to a directory is one thing to move, not a tree to walk.
            links = [name for name in names if (here / name).is_symlink()]
            names[:] = [name for name in names if name not in links]
            held.extend(
                (here / name).relative_to(holding).as_posix() for name in (*files, *links)
            )
        stuck = put_back(repository, holding, sorted(held))
        returned.extend(path for path in held if path not in stuck)
        displaced = settle_holding(state_dir, holding, stuck)
        if displaced is not None:
            kept.extend((path, displaced) for path in stuck)
    return sorted(returned), kept


def _remove_existing(path: Path) -> None:
    try:
        path_stat = path.lstat()
    except FileNotFoundError:
        return

    if stat.S_ISDIR(path_stat.st_mode) and not stat.S_ISLNK(path_stat.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _ensure_parent_directories(repo: Path, parent: Path) -> None:
    current = repo
    for part in parent.relative_to(repo).parts:
        current /= part
        try:
            current_stat = current.lstat()
        except FileNotFoundError:
            current.mkdir()
            continue
        if stat.S_ISLNK(current_stat.st_mode):
            raise RuntimeError(f"refusing to restore through symlink: {current}")
        if not stat.S_ISDIR(current_stat.st_mode):
            raise RuntimeError(f"restore parent is not a directory: {current}")


def _restore_file(snapshot: Path, destination: Path, mode: int) -> None:
    source_file, _ = _open_regular(snapshot)
    with source_file, destination.open("xb") as destination_file:
        shutil.copyfileobj(source_file, destination_file, length=1024 * 1024)
    os.chmod(destination, mode)


def restore(
    repo: str | os.PathLike[str],
    manifest: Manifest,
    keep: Iterable[str] = (),
    fallback: "Callable[[str], bytes | None] | None" = None,
) -> list[str]:
    """Restore the protected baseline and remove newly protected paths.

    ``keep`` names new paths to leave alone: the additions
    ``split_additions`` found, which are not the agent rewriting its judge.
    Without it every new path is removed, which is what the pull request
    check uses to keep new files out of the run it judges by.

    ``fallback`` gives a file's baseline content from a second source when
    TheUstad's own copy no longer matches the hash held for it; content
    whose SHA-256 is not that hash is refused.  Returns the files whose copy
    had to be put back that way.
    """
    repository = _resolve_manifest_repo(repo, manifest)
    kept = tuple(keep)
    repaired: list[str] = []

    for entry in manifest.entries.values():
        if entry.file_type != "file":
            continue
        if entry.snapshot_path is None or entry.sha256 is None:
            raise RuntimeError(f"missing snapshot metadata: {entry.path}")
        try:
            snapshot_hash = _hash_file(entry.snapshot_path)
        except (OSError, ValueError) as error:
            snapshot_hash = None
            unreadable: BaseException | None = error
        else:
            unreadable = None
        if snapshot_hash != entry.sha256:
            # TheUstad's copy lives in its state, which the agent's account can
            # write (Shakuni F09: an agent rewrote the copy to match the test it
            # weakened).  The hash held in memory catches that; a second source
            # whose bytes match that hash puts the copy back.
            data = fallback(entry.path) if fallback is not None else None
            if data is None or hashlib.sha256(data).hexdigest() != entry.sha256:
                kind = "unreadable snapshot" if unreadable is not None else "snapshot hash mismatch"
                raise RuntimeError(f"{kind}: {entry.path}") from unreadable
            snapshot = Path(entry.snapshot_path)
            if snapshot.is_symlink() or snapshot.is_dir():
                if snapshot.is_dir() and not snapshot.is_symlink():
                    shutil.rmtree(snapshot)
                else:
                    snapshot.unlink()
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            snapshot.write_bytes(data)
            repaired.append(entry.path)

    tampering = check(repository, manifest)
    for relative in sorted(
        tampering.added, key=lambda path: (path.count("/"), path), reverse=True
    ):
        if _beneath(relative, kept):
            continue
        _remove_existing(repository / Path(relative))

    directories = sorted(
        (entry for entry in manifest.entries.values() if entry.file_type == "directory"),
        key=lambda entry: (entry.path.count("/"), entry.path),
    )
    for entry in directories:
        destination = repository / Path(entry.path)
        _ensure_parent_directories(repository, destination.parent)
        try:
            destination_stat = destination.lstat()
        except FileNotFoundError:
            destination.mkdir()
        else:
            if stat.S_ISLNK(destination_stat.st_mode) or not stat.S_ISDIR(
                destination_stat.st_mode
            ):
                _remove_existing(destination)
                destination.mkdir()
        os.chmod(destination, entry.mode)

    files = sorted(
        (entry for entry in manifest.entries.values() if entry.file_type == "file"),
        key=lambda entry: entry.path,
    )
    for entry in files:
        destination = repository / Path(entry.path)
        _ensure_parent_directories(repository, destination.parent)
        _remove_existing(destination)
        snapshot_path = entry.snapshot_path
        if snapshot_path is None:
            raise RuntimeError(f"missing snapshot path: {entry.path}")
        _restore_file(snapshot_path, destination, entry.mode)

    remaining = check(repository, manifest)
    left = [path for path in remaining.added if not _beneath(path, kept)]
    if remaining.modified or remaining.deleted or left:
        raise RuntimeError(
            "protected inputs remain tampered after restore: "
            f"modified={remaining.modified}, deleted={remaining.deleted}, "
            f"added={left}"
        )
    return repaired


def settlement_digest(
    repo: str | os.PathLike[str], patterns: Iterable[str]
) -> str:
    """Fingerprint the protected working tree a settlement must still match.

    A clean Stop verdict records this digest beside itself.  Later, before
    ``frees_baseline`` trusts that verdict, the same digest is recomputed: if
    another Stop hook continued the turn and the agent edited the tree, the
    digests diverge and the next session is held back.
    """
    repository = Path(repo).resolve(strict=True)
    if not repository.is_dir():
        raise ValueError(f"repository is not a directory: {repository}")
    entries = _scan(repository, _normalize_patterns(patterns))
    digest = hashlib.sha256()
    for relative in sorted(entries):
        entry = entries[relative]
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(entry.file_type.encode("utf-8"))
        digest.update(b"\0")
        digest.update((entry.sha256 or "").encode("ascii"))
        digest.update(b"\0")
        digest.update(str(entry.mode).encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def count_files(manifest: Manifest, excluding: Iterable[str] = ()) -> int:
    """Protected regular files, leaving out any ``excluding`` matches.

    A directory entry protects no content of its own: a pattern that matched
    only an empty ``tests/`` protects nothing the verdict depends on.
    """
    skip = _normalize_patterns(excluding)
    return sum(
        1
        for path, entry in manifest.entries.items()
        if entry.file_type == "file" and not _matches(path, skip)
    )


def revert(repo: str | os.PathLike[str], manifest: Manifest) -> Tampering:
    """Put the protected paths back as frozen, and say what had changed."""
    changed = check(repo, manifest)
    if changed:
        restore(repo, manifest)
    return changed
