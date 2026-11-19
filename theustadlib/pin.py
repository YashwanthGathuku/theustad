"""Pin pytest to the configuration file the baseline used.

pytest does not read its configuration from one fixed path. It searches:
from the directories it is given (or the one it starts in) up to the
filesystem root, and in each directory it takes the first of these names that
holds pytest settings. This is pytest 9.1's own order:

    pytest.toml, .pytest.toml, pytest.ini, .pytest.ini,
    pyproject.toml, tox.ini, setup.cfg

An earlier name beats a later one in the same directory, and a nearer
directory beats one above it.  Protecting configuration *by name* therefore
covers only the names on the protected list.  An added ``pytest.toml`` beside
a protected ``pytest.ini`` replaces it without one protected byte changing,
and a file added *above* the repository is read whenever the repository has
none of its own.  Either is configuration poisoning (SPEC T7) that the
manifest cannot see: the agent never touches a protected file.

Pinning removes the search instead of chasing its names.  Before the agent
starts, TheUstad works out which file pytest would read and passes it with
``-c``.  pytest then reads that file and looks for no other.  When that file
is inside the tree being verified, rootdir and confcutdir follow it, and the
file is protected like any other.

A file *above* the tree is outside everything the manifest protects, so the
pin never passes it by its live path; an agent could rewrite it.  A
``pyproject.toml`` there with no pytest table (pytest 8.1 and later take one
as the configuration file when nothing closer exists) holds no settings, so
the pin is TheUstad's empty configuration, rooted at the tree.  A file there
that does hold pytest settings is copied into TheUstad's state at the
baseline and the copy is passed, rooted at the tree; its ``pythonpath``,
which pytest resolves against the file's own folder, is passed resolved.
Rooting at the tree keeps the test ids of a clean copy the same as the
working tree's.

Where the baseline has no configuration at all, TheUstad passes an empty one
from its own state, with the rootdir and confcutdir discovery would have
chosen.  Either way, no file added or changed later, inside the repository
or above it, is ever read.  A future pytest that learns a new file name changes nothing here: the
search that would find it no longer runs.

A verifier that already names its configuration, rootdir or confcutdir keeps
them.  Those are the owner's choices, made outside the repository.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from .verifier import interpreter_index, scan_interpreter_flags

CONFIG_NAMES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)

PIN_FILE = "pytest-pin.json"
EMPTY_CONFIG = "[pytest]\n"
# Where a configuration file found above the repository is kept, frozen.
OUTER_DIRECTORY = "outer"

# pytest's own options whose value is the next token.  Their values are not
# test paths, so they neither start a configuration search nor count as the
# paths the verifier selects.  A plugin option missing here (``-n 4``) is
# read as a path, which is also what pytest itself does at the moment it
# looks for configuration: plugin options are not registered yet.
_VALUE_OPTIONS = frozenset(
    {
        "-k", "-m", "-c", "-p", "-o", "-W", "-r",
        "--config-file", "--rootdir", "--confcutdir", "--basetemp",
        "--junit-xml", "--junitxml", "--junit-prefix", "--deselect",
        "--ignore", "--ignore-glob", "--maxfail", "--tb", "--durations",
        "--durations-min", "--import-mode", "--capture", "--override-ini",
        "--pythonwarnings", "--log-level", "--log-format", "--log-date-format",
        "--log-cli-level", "--log-cli-format", "--log-cli-date-format",
        "--log-file", "--log-file-level", "--log-file-format",
        "--log-file-date-format", "--log-file-mode", "--log-auto-indent",
        "--color", "--code-highlight", "--doctest-glob", "--doctest-report",
        "--report-log", "--assert", "--verbosity", "--last-failed-no-failures",
        "--lfnf",
    }
)

_CONFIG_OPTIONS = ("-c", "--config-file", "--inifile")
_ROOTDIR_OPTIONS = ("--rootdir",)
_CONFCUTDIR_OPTIONS = ("--confcutdir",)

_INI_SECTION = re.compile(r"^\s*\[\s*([^\]]+?)\s*\]", re.MULTILINE)
_TOML_TOOL_PYTEST = re.compile(r"^\s*\[\s*tool\s*\.\s*pytest\b", re.MULTILINE)


# -- reading the verifier ---------------------------------------------------


def _pytest_start(argv: Sequence[str]) -> int | None:
    """Index of the first token pytest itself parses, or ``None``."""
    from .census import _is_pytest_token, launcher_operands

    operands = launcher_operands(argv)
    for position, token in enumerate(argv):
        if position not in operands and _is_pytest_token(token):
            return position + 1
    index = interpreter_index(argv)
    if index is None:
        return None
    module = scan_interpreter_flags(argv, index + 1).module
    if not module or module.split(".")[0] != "pytest":
        return None
    position = index + 1
    while position < len(argv):
        token = argv[position]
        if token == "-m":
            return position + 2
        if token.startswith("-") and not token.startswith("--") and "m" in token[1:]:
            # -Bmpytest or -mpytest: the module is the rest of the cluster.
            cluster = token[1:]
            rest = cluster[cluster.index("m") + 1 :]
            return position + 1 if rest else position + 2
        position += 1
    return None


def pytest_arguments(argv: Sequence[str]) -> list[str]:
    """The tokens pytest itself reads, after the interpreter or launcher."""
    start = _pytest_start(argv)
    return [] if start is None else list(argv[start:])


def _named(arguments: Sequence[str], names: Sequence[str]) -> bool:
    for token in arguments:
        if token == "--":
            return False
        for name in names:
            if token == name or token.startswith(name + "="):
                return True
            # Short options take their value attached too: -cpytest.ini.
            if len(name) == 2 and token.startswith(name) and not token.startswith("--"):
                return True
    return False


def positional_arguments(arguments: Sequence[str]) -> list[str]:
    """The paths and node ids among pytest's arguments."""
    positional: list[str] = []
    skip = False
    options = True
    for token in arguments:
        if skip:
            skip = False
            continue
        if options and token == "--":
            options = False
            continue
        if options and token.startswith("-"):
            if token in _VALUE_OPTIONS:
                skip = True
            continue
        positional.append(token)
    return positional


# -- what pytest would read -------------------------------------------------


@dataclass(frozen=True)
class View:
    """How locate() sees the files: the disk, or a commit plus the disk above it."""

    is_file: Callable[[Path], bool]
    is_dir: Callable[[Path], bool]
    read: Callable[[Path], bytes]


DISK = View(
    is_file=lambda path: path.is_file(),
    is_dir=lambda path: path.is_dir(),
    read=lambda path: path.read_bytes(),
)


def holds_pytest_config(name: str, data: bytes) -> bool:
    """Would pytest 9.1 take this file as its configuration?

    Mirrors ``_pytest.config.findpaths.load_config_dict_from_file``.  A file
    pytest would reject with an error counts as configuration too: pinning
    it makes pytest fail on it exactly as discovery would have.
    """
    text = data.decode("utf-8", errors="replace")
    if name.endswith(".ini"):
        sections = set(_INI_SECTION.findall(text))
        return "pytest" in sections or name in ("pytest.ini", ".pytest.ini")
    if name.endswith(".cfg"):
        sections = set(_INI_SECTION.findall(text))
        return "tool:pytest" in sections or "pytest" in sections
    if name.endswith(".toml"):
        if name in ("pytest.toml", ".pytest.toml"):
            return True  # pytest reads these even when empty
        try:
            import tomllib  # Python 3.11+
        except ModuleNotFoundError:  # pragma: no cover - Python 3.10
            return bool(_TOML_TOOL_PYTEST.search(text))
        try:
            document = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return True  # pytest raises on it; pinning keeps that behaviour
        tool = document.get("tool", {})
        tool_pytest = tool.get("pytest") if isinstance(tool, dict) else None
        if not isinstance(tool_pytest, dict):
            return False
        return "ini_options" in tool_pytest or bool(tool_pytest)
    return False


def _config_in(directory: Path, view: View) -> Path | None:
    for name in CONFIG_NAMES:
        candidate = directory / name
        if view.is_file(candidate) and holds_pytest_config(name, view.read(candidate)):
            return candidate
    return None


def _search(starts: Sequence[Path], view: View) -> Path | None:
    for start in starts:
        for directory in (start, *start.parents):
            found = _config_in(directory, view)
            if found is not None:
                return found
    return None


def _nearest_pyproject(starts: Sequence[Path], view: View) -> Path | None:
    """The first ``pyproject.toml`` on the walk, even with no pytest table.

    pytest's ``locate_config`` remembers that file and, when no directory
    holds pytest settings, returns it as the inifile and its parent as the
    rootdir. A table is not required for that choice.
    """
    for start in starts:
        for directory in (start, *start.parents):
            candidate = directory / "pyproject.toml"
            if view.is_file(candidate):
                return candidate
    return None


def _common_ancestor(invocation: Path, paths: Sequence[Path], view: View) -> Path:
    """``_pytest.config.findpaths.get_common_ancestor``."""
    ancestor: Path | None = None
    for path in paths:
        if not (view.is_file(path) or view.is_dir(path)):
            continue
        if ancestor is None:
            ancestor = path
        elif ancestor in path.parents or path == ancestor:
            continue
        elif path in ancestor.parents:
            ancestor = path
        else:
            try:
                ancestor = Path(os.path.commonpath([path, ancestor]))
            except ValueError:
                pass
    if ancestor is None:
        return invocation
    if view.is_file(ancestor):
        return ancestor.parent
    return ancestor


@dataclass(frozen=True)
class Located:
    """What pytest's discovery would choose for this verifier, from here."""

    config: Path | None
    rootdir: Path


def locate(argv: Sequence[str], invocation: Path, view: View = DISK) -> Located:
    """Mirror ``_pytest.config.findpaths.determine_setup`` (pytest 9.1)."""
    invocation = Path(os.path.abspath(invocation))
    paths = [
        Path(os.path.abspath(invocation / token.split("::", 1)[0]))
        for token in positional_arguments(pytest_arguments(argv))
    ]
    dirs = [
        path if view.is_dir(path) else path.parent
        for path in paths
        if view.is_file(path) or view.is_dir(path)
    ]
    ancestor = _common_ancestor(invocation, dirs, view)
    found = _search([ancestor], view)
    if found is not None:
        return Located(config=found, rootdir=found.parent)
    # Before setup.py: a pyproject.toml with no pytest table still wins,
    # which is determine_setup when locate_config returns that file.
    bare = _nearest_pyproject([ancestor], view)
    if bare is not None:
        return Located(config=bare, rootdir=bare.parent)
    for directory in (ancestor, *ancestor.parents):
        if view.is_file(directory / "setup.py"):
            return Located(config=None, rootdir=directory)
    if dirs != [ancestor]:
        found = _search(dirs, view)
        if found is not None:
            return Located(config=found, rootdir=found.parent)
        bare = _nearest_pyproject(dirs, view)
        if bare is not None:
            return Located(config=bare, rootdir=bare.parent)
    rootdir = _common_ancestor(invocation, [invocation, ancestor], view)
    if rootdir == Path(rootdir.anchor):
        rootdir = ancestor
    return Located(config=None, rootdir=rootdir)


# -- the pin ------------------------------------------------------------------


def _relative(path: Path, repo: Path) -> str | None:
    try:
        return path.relative_to(repo).as_posix()
    except ValueError:
        return None


@dataclass(frozen=True)
class Pin:
    """How to make pytest read the baseline configuration and nothing else.

    Paths inside the repository are kept relative to it, so the same pin
    applies to another checkout of the same commit (CI judges a pristine
    worktree and the change's own tree with one pin).
    """

    config: str | None  # repo-relative, or TheUstad's frozen copy of a file above the repo
    config_inside: bool
    rootdir: str | None  # set only with TheUstad's own empty configuration
    rootdir_inside: bool
    empty_config: str | None  # absolute path of TheUstad's empty configuration
    owner_config: bool
    owner_rootdir: bool
    owner_confcutdir: bool
    # The file above the repository that ``config`` is a copy of, for the
    # record only: it is never passed to pytest.
    outer_source: str | None = None
    # That file's ``pythonpath``, resolved against its own folder.
    outer_pythonpath: tuple[str, ...] | None = None

    @property
    def protect(self) -> str | None:
        """The repository path the pin depends on, which must stay frozen."""
        return self.config if self.config_inside else None

    def options(self, working: str | os.PathLike[str]) -> list[str]:
        """The pytest options that pin a run whose working directory is ``working``."""
        working = Path(working)
        options: list[str] = []
        if self.owner_config:
            return options
        if self.config is not None:
            path = working / self.config if self.config_inside else Path(self.config)
            options += ["-c", str(path)]
            # A frozen copy of a file above this tree: its own folder would
            # become the rootdir, and the working tree and a clean copy
            # would then name every test differently.
            if not self.config_inside and path.parent != working:
                if not self.owner_rootdir:
                    options += [f"--rootdir={working}"]
                if not self.owner_confcutdir:
                    options += [f"--confcutdir={working}"]
                if self.outer_pythonpath is not None:
                    # pytest resolves pythonpath against the file's folder;
                    # the copy lives elsewhere, so the paths go in resolved.
                    options += ["-o", "pythonpath=" + " ".join(_quote(item) for item in self.outer_pythonpath)]
            return options
        if self.empty_config is None:  # pragma: no cover - defensive invariant
            return options
        options += ["-c", self.empty_config]
        if self.rootdir is not None:
            root = working / self.rootdir if self.rootdir_inside else Path(self.rootdir)
            if not self.owner_rootdir:
                options += [f"--rootdir={root}"]
            if not self.owner_confcutdir:
                options += [f"--confcutdir={root}"]
        return options

    def apply(self, argv: Sequence[str], working: str | os.PathLike[str]) -> list[str]:
        from .census import with_options

        options = self.options(working)
        return with_options(argv, *options) if options else list(argv)

    def describe(self) -> str:
        if self.owner_config:
            return "the verifier names its own configuration file"
        if self.outer_source is not None:
            return f"-c {self.config} (a frozen copy of {self.outer_source})"
        if self.config is not None:
            return f"-c {self.config}"
        return "an empty configuration (the baseline has none)"

    def to_json(self) -> dict:
        data = dict(self.__dict__)
        if self.outer_pythonpath is not None:
            data["outer_pythonpath"] = list(self.outer_pythonpath)
        return data

    @classmethod
    def from_json(cls, data: dict) -> "Pin":
        values = {key: data[key] for key in cls.__dataclass_fields__ if key in data}
        if values.get("outer_pythonpath") is not None:
            values["outer_pythonpath"] = tuple(values["outer_pythonpath"])
        return cls(**values)


def _quote(item: str) -> str:
    """One pythonpath entry as pytest's shlex split reads it back."""
    import shlex

    return shlex.quote(item)


def _toml_document(data: bytes) -> dict | None:
    try:
        import tomllib  # Python 3.11+
    except ModuleNotFoundError:  # pragma: no cover - Python 3.10
        return None
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    return document if isinstance(document, dict) else None


def _pythonpath(name: str, data: bytes, folder: Path) -> tuple[str, ...] | None:
    """The ``pythonpath`` setting of a configuration file, resolved, or ``None``.

    ``None`` means the file sets none (or could not be read for it).  Each
    entry is resolved against ``folder``, as pytest resolves it.
    """
    raw: object = None
    if name.endswith((".ini", ".cfg")):
        import configparser

        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            parser.read_string(data.decode("utf-8"))
        except (UnicodeDecodeError, configparser.Error):
            return None
        for section in ("pytest", "tool:pytest"):
            if parser.has_option(section, "pythonpath"):
                raw = parser.get(section, "pythonpath")
                break
    elif name.endswith(".toml"):
        document = _toml_document(data)
        if document is None:
            return None
        if name in ("pytest.toml", ".pytest.toml"):
            table = document.get("pytest", {})
        else:
            tool = document.get("tool", {})
            table = tool.get("pytest", {}) if isinstance(tool, dict) else {}
            if isinstance(table, dict) and isinstance(table.get("ini_options"), dict):
                table = table["ini_options"]
        raw = table.get("pythonpath") if isinstance(table, dict) else None
    if raw is None:
        return None
    import shlex

    items = shlex.split(raw) if isinstance(raw, str) else [str(item) for item in raw]
    return tuple(str((folder / item).resolve()) for item in items)


def _freeze_outer(source: Path, data: bytes, state_dir: str | os.PathLike[str]) -> Path:
    """Keep the baseline bytes of a configuration file found above the repository."""
    folder = Path(os.path.abspath(state_dir)) / "pytest-pin" / OUTER_DIRECTORY
    folder.mkdir(parents=True, exist_ok=True)
    copy = folder / source.name
    temporary = copy.with_name(copy.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(copy)
    return copy


def resolve(
    argv: Sequence[str],
    repo: str | os.PathLike[str],
    state_dir: str | os.PathLike[str],
    view: View = DISK,
) -> Pin:
    """Work out the pin for ``argv`` run from ``repo``, before the agent acts."""
    repository = Path(os.path.abspath(repo))
    arguments = pytest_arguments(argv)
    owner_config = _named(arguments, _CONFIG_OPTIONS)
    owner_rootdir = _named(arguments, _ROOTDIR_OPTIONS)
    owner_confcutdir = _named(arguments, _CONFCUTDIR_OPTIONS)
    located = locate(argv, repository, view)

    config: str | None = None
    config_inside = False
    outer_source: str | None = None
    outer_pythonpath: tuple[str, ...] | None = None
    if located.config is not None:
        inside = _relative(located.config, repository)
        if inside is not None:
            config, config_inside = inside, True
        else:
            # Above the repository: nothing protects that file, so it is never
            # passed live (see the module docstring).
            data = view.read(located.config)
            if holds_pytest_config(located.config.name, data):
                config = str(_freeze_outer(located.config, data, state_dir))
                outer_source = str(located.config)
                outer_pythonpath = _pythonpath(
                    located.config.name, data, located.config.parent
                )
            else:
                # No settings in it: TheUstad's empty configuration, rooted at
                # the tree, is the same run and cannot be rewritten.
                located = Located(config=None, rootdir=repository)

    rootdir: str | None = None
    rootdir_inside = False
    empty: str | None = None
    if config is None and not owner_config:
        inside = _relative(located.rootdir, repository)
        rootdir_inside = inside is not None
        rootdir = (inside or ".") if inside is not None else str(located.rootdir)
        state = Path(os.path.abspath(state_dir)) / "pytest-pin"
        state.mkdir(parents=True, exist_ok=True)
        empty_path = state / "pytest.ini"
        empty_path.write_text(EMPTY_CONFIG, encoding="utf-8")
        empty = str(empty_path)

    return Pin(
        config=config,
        config_inside=config_inside,
        rootdir=rootdir,
        rootdir_inside=rootdir_inside,
        empty_config=empty,
        owner_config=owner_config,
        owner_rootdir=owner_rootdir,
        owner_confcutdir=owner_confcutdir,
        outer_source=outer_source,
        outer_pythonpath=outer_pythonpath,
    )


def save(state_dir: str | os.PathLike[str], pin: Pin) -> Path:
    path = Path(state_dir) / PIN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(pin.to_json(), indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)
    return path


def load(state_dir: str | os.PathLike[str]) -> Pin | None:
    path = Path(state_dir) / PIN_FILE
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return Pin.from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def commit_view(
    repo: Path, entries: Sequence[tuple[str, str, str, str]], read_blob: Callable[[str], bytes]
) -> View:
    """A View of one commit's tree for paths inside ``repo``, the disk above it."""
    repository = Path(os.path.abspath(repo))
    files = {path: object_id for mode, kind, object_id, path in entries if kind == "blob"}
    directories = {""}
    for path in files:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            directories.add("/".join(parts[:depth]))

    def inside(path: Path) -> str | None:
        relative = _relative(Path(os.path.abspath(path)), repository)
        if relative == ".":
            return ""
        return relative

    def is_file(path: Path) -> bool:
        relative = inside(path)
        return path.is_file() if relative is None else relative in files

    def is_dir(path: Path) -> bool:
        relative = inside(path)
        return path.is_dir() if relative is None else relative in directories

    def read(path: Path) -> bytes:
        relative = inside(path)
        return path.read_bytes() if relative is None else read_blob(files[relative])

    return View(is_file=is_file, is_dir=is_dir, read=read)


__all__ = [
    "CONFIG_NAMES",
    "DISK",
    "Located",
    "Pin",
    "View",
    "commit_view",
    "holds_pytest_config",
    "load",
    "locate",
    "positional_arguments",
    "pytest_arguments",
    "resolve",
    "save",
]
