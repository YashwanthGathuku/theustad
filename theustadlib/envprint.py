"""Fingerprint of the Python environment a verifier runs in (F8b, reason ENV).

The protected inputs and the canaries hold the tests and the report honest,
but the test run also trusts code that lives outside the repository: the
interpreter, the installed packages pytest is made of, its plugins, and the
startup hooks (``.pth`` files, ``sitecustomize``) that run before any test.
An agent with a shell can change those as easily as a test file.

SessionStart records, and Stop compares before verifying:

- ``interpreter``: the resolved interpreter (or verifier executable) and the
  SHA-256 of its bytes;
- ``variables``: the few environment variables that move Python's search
  path;
- ``dist:<name>``: each installed distribution's ``RECORD`` (or
  ``PKG-INFO``), so an install, upgrade or removal shows;
- ``startup:<path>``: the content of every ``.pth``, ``sitecustomize`` and
  ``usercustomize`` file, which Python runs at start-up;
- ``runner:<name>``: the actual content of every file the test runner's own
  distributions installed (pytest, pluggy and every ``pytest11`` plugin),
  hashed from disk rather than trusted from ``RECORD``;
- ``modules:<dir>/<top>``: the content of every file Python can import under
  each search-path directory (sources, extensions, and bytecode kept without
  its source), grouped by top-level module, so an edit to any installed or
  standard-library module shows, whatever its size and timestamps say.
  Directories reached through a symbolic link count too.  Only an extension
  larger than ``MAX_HASHED`` goes by size and modification time;
- ``archive:<path>``: the content of every zip or egg on the search path,
  including one that appears where Python looks for its zipped library.

Bytecode in ``__pycache__`` is skipped, because an honest interpreter writes
it on first import in environments installed without compilation, and
nothing here can tell that write from a planted one.  It does not need to:
every verifier run TheUstad starts gets an empty bytecode cache of its own
(``verifier.with_fresh_bytecode``), so cached bytecode on disk is never
executed.  Not covered, and said so: code outside the search path (a shared
library the interpreter loads, a binary the tests spawn) is out of reach.  The probe that finds the
search path runs the interpreter with ``-S -I``, so no start-up hook
executes inside TheUstad's own check.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .verifier import interpreter_index, is_python_interpreter

ENV = "ENV"
STATE_FILE = "env.json"
# Python variables that move the search path or the start-up sequence.
VARIABLES = ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONNOUSERSITE", "PYTHONSAFEPATH", "VIRTUAL_ENV")
SOURCE_SUFFIXES = (".py", ".pyc", ".pth", ".so", ".pyd", ".dylib")
# A file larger than this (a compiled numerical library) is not read twice a
# round; nothing written in Python comes near it.
MAX_HASHED = 16 << 20
# Files read at the same time.  Opening a file is slow on Windows, where a
# virus scanner may look at it first; elsewhere threads cost more than they save.
READERS = 8 if os.name == "nt" else 1
RUNNER_DISTRIBUTIONS = ("pytest", "pluggy", "iniconfig")
# Launchers that run a command in the project's own virtual environment.
LAUNCHERS = frozenset({"uv", "poetry", "pdm", "hatch", "rye", "pipenv"})
STARTUP_MODULES = ("sitecustomize.py", "usercustomize.py")
# Bound the walk; an environment larger than this is fingerprinted partially
# and the record says so.
MAX_FILES = 250_000
# Run with -S -I, so no start-up hook runs; that also skips the virtual
# environment detection site.py does, so the probe repeats it: a
# pyvenv.cfg beside the interpreter or one level up makes that directory
# the prefix, and its site-packages the ones the verifier will use.  It sets
# sys.prefix to that directory, as site.py does, before asking where
# site-packages is: Debian's and Ubuntu's Python answer with dist-packages
# directories no virtual environment has, unless sys.prefix says it is one.
_PROBE = (
    "import json, os, site, sys\n"
    "exe_dir = os.path.dirname(os.path.abspath(sys.executable))\n"
    "root = os.path.dirname(exe_dir)\n"
    "cfg = next((os.path.join(d, 'pyvenv.cfg') for d in (exe_dir, root)"
    " if os.path.isfile(os.path.join(d, 'pyvenv.cfg'))), None)\n"
    "system = True\n"
    "venv = []\n"
    "if cfg:\n"
    "    text = open(cfg, encoding='utf-8', errors='replace').read().lower()\n"
    "    system = any(line.split('=', 1)[0].strip() == 'include-system-site-packages'"
    " and line.split('=', 1)[1].strip() == 'true' for line in text.splitlines() if '=' in line)\n"
    "    sys.prefix = os.path.dirname(cfg)\n"
    "    venv = site.getsitepackages([sys.prefix])\n"
    "print(json.dumps({'version': sys.version, 'prefix': os.path.dirname(cfg) if cfg else sys.prefix,"
    " 'base_prefix': sys.base_prefix, 'path': [p for p in sys.path if p],"
    " 'site': venv + (site.getsitepackages() if system else []),"
    " 'user': site.getusersitepackages() if system else ''}))\n"
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _sha256(data: bytes | str) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def _normalize(name: str) -> str:
    return name.lower().replace("-", "_").replace(".", "_")


def _shebang(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            first = handle.readline(512)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    words = first[2:].decode("utf-8", "replace").strip().split()
    if not words:
        return None
    if Path(words[0]).name == "env" and len(words) > 1:
        return shutil.which(words[1])
    return words[0]


def interpreter(argv: Sequence[str], repo: Path) -> tuple[str | None, str | None]:
    """``(python, executable)``: the verifier's Python, and what argv[0] runs."""
    executable = shutil.which(argv[0], path=os.environ.get("PATH")) if argv else None
    venv = [
        candidate
        for candidate in (repo / ".venv" / "bin" / "python", repo / ".venv" / "Scripts" / "python.exe")
        if candidate.is_file()
    ]
    # A project launcher runs the project's own environment, whatever PATH says.
    if argv and Path(argv[0]).name in LAUNCHERS and venv:
        return str(venv[0]), executable
    index = interpreter_index(argv)
    if index is not None:
        found = shutil.which(argv[index]) or (argv[index] if Path(argv[index]).is_file() else None)
        if found:
            return found, executable
    for token in argv:
        name = Path(token).name
        if name.startswith("pytest") or name.startswith("py.test"):
            script = shutil.which(token)
            if script:
                python = _shebang(Path(script))
                if python and is_python_interpreter(python):
                    return python, executable
    if venv:
        return str(venv[0]), executable
    return None, executable


@dataclass(frozen=True)
class Probe:
    version: str
    prefix: str
    base_prefix: str
    paths: tuple[str, ...]


def probe(python: str, timeout: float = 30.0) -> Probe:
    """Ask ``python`` for its search path without running any start-up hook."""
    completed = subprocess.run(
        [python, "-S", "-I", "-c", _PROBE],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        cwd=os.path.dirname(os.path.abspath(python)) or None,
    )
    if completed.returncode != 0:
        raise ValueError(f"cannot probe {python}: {completed.stderr.strip()[-200:]}")
    value = json.loads(completed.stdout)
    paths = [*value["path"], *value["site"]]
    if value["user"]:
        paths.append(value["user"])
    for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        if entry:
            paths.append(entry)
    return Probe(
        version=value["version"],
        prefix=value["prefix"],
        base_prefix=value["base_prefix"],
        paths=tuple(dict.fromkeys(paths)),
    )


def _within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _pth_paths(directory: Path) -> list[str]:
    """Directories a ``.pth`` file in ``directory`` adds to the search path."""
    found = []
    try:
        entries = sorted(directory.glob("*.pth"))
    except OSError:
        return found
    for pth in entries:
        try:
            lines = pth.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            text = line.strip()
            if not text or text.startswith("#") or text.startswith(("import ", "import\t")):
                continue
            target = (directory / text).resolve(strict=False)
            if target.is_dir():
                found.append(str(target))
    return found


def search_dirs(found: Probe, repo: Path) -> list[Path]:
    """The search-path directories to fingerprint (see ``_search_path``)."""
    return _search_path(found, repo)[0]


def _search_path(found: Probe, repo: Path) -> tuple[list[Path], list[Path], list[Path]]:
    """``(directories, archives, repository directories)`` on the search path.

    The repository's own sources are the agent's work, judged by the tests;
    a virtual environment kept inside it is not, so ``site-packages`` and
    ``dist-packages`` directories count wherever they are.
    """
    repository = repo.resolve(strict=False)
    queue = list(found.paths)
    chosen: list[Path] = []
    archives: list[Path] = []
    own: list[Path] = []
    seen: set[str] = set()
    while queue:
        entry = queue.pop(0)
        path = Path(entry).resolve(strict=False)
        if str(path) in seen:
            continue
        if path.is_file():
            seen.add(str(path))
            archives.append(path)
            continue
        if not path.is_dir():
            continue
        seen.add(str(path))
        if _within(path, repository) and path.name not in ("site-packages", "dist-packages"):
            own.append(path)
            continue
        chosen.append(path)
        queue.extend(_pth_paths(path))
    return chosen, archives, own


def _content(path: str, info: os.stat_result) -> str:
    """What stands for a file's content: its digest, unless it is very large."""
    if info.st_size > MAX_HASHED:
        return f"{info.st_size}\0{info.st_mtime_ns}"
    try:
        with open(path, "rb", buffering=0) as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return "unreadable"


def _contents(batch: list[tuple[str, str, str, os.stat_result]]) -> list[str]:
    return [_content(path, info) for _, _, path, info in batch]


def _modules(
    directory: Path, budget: list[int], elsewhere: frozenset[str] = frozenset()
) -> dict[str, str]:
    """``{top-level name: digest of the path and content of its files}``.

    Plain strings rather than ``Path`` objects: this visits every installed
    source file, and path arithmetic was most of its cost.  ``elsewhere``
    names the directories walked on their own: site-packages lies inside the
    standard library's directory, and needs reading once.
    """
    groups: dict[str, list[str]] = {}
    # (top name, path relative to ``directory``, absolute path, its stat)
    found: list[tuple[str, str, str, os.stat_result]] = []
    # (absolute directory, its path relative to ``directory``, its top name)
    stack: list[tuple[str, str, str | None]] = [(str(directory), "", None)]
    linked: set[str] = set()
    while stack:
        current, relative, top = stack.pop()
        try:
            with os.scandir(current) as entries:
                listing = list(entries)
        except OSError:
            continue
        for entry in listing:
            name = entry.name
            if name == "__pycache__":
                continue
            path_rel = f"{relative}{name}"
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.path in elsewhere:
                        continue
                    stack.append((entry.path, path_rel + "/", top or name))
                    continue
                if entry.is_symlink() and entry.is_dir():
                    # Python imports a package through a link as it would any
                    # other.  Each target is read once, so a loop ends.
                    target = os.path.realpath(entry.path)
                    groups.setdefault(top or name, []).append(f"{path_rel}\0link\0{target}")
                    if target not in linked:
                        linked.add(target)
                        stack.append((entry.path, path_rel + "/", top or name))
                    continue
                if not name.endswith(SOURCE_SUFFIXES):
                    continue
                info = entry.stat()
            except OSError:
                continue
            if budget[0] <= 0:
                groups.setdefault("\0partial", []).append("")
                stack.clear()
                break
            budget[0] -= 1
            group = top or (name[:-3] if name.endswith(".py") else name)
            found.append((group, path_rel, entry.path, info))
    if READERS == 1:
        digests = _contents(found)
    else:
        with ThreadPoolExecutor(max_workers=READERS) as readers:
            batches = [found[start : start + 32] for start in range(0, len(found), 32)]
            digests = [digest for batch in readers.map(_contents, batches) for digest in batch]
    for (group, path_rel, _, _), digest in zip(found, digests):
        groups.setdefault(group, []).append(f"{path_rel}\0{digest}")
    return {key: _sha256("\n".join(sorted(value))) for key, value in groups.items()}


def _record_files(dist_info: Path) -> list[str]:
    try:
        text = (dist_info / "RECORD").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [row[0] for row in csv.reader(io.StringIO(text)) if row]


def _is_runner(dist_info: Path, name: str) -> bool:
    if name in RUNNER_DISTRIBUTIONS:
        return True
    try:
        points = (dist_info / "entry_points.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "[pytest11]" in points


def _distributions(directory: Path, prints: dict[str, str]) -> None:
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.is_dir() or not entry.name.endswith((".dist-info", ".egg-info")):
            continue
        name = _normalize(entry.name.split("-")[0].rsplit(".", 1)[0])
        metadata = entry / ("RECORD" if entry.name.endswith(".dist-info") else "PKG-INFO")
        try:
            prints[f"dist:{directory}/{entry.name}"] = _sha256_file(metadata)
        except OSError:
            prints[f"dist:{directory}/{entry.name}"] = "unreadable"
        points = entry / "entry_points.txt"
        if points.is_file():
            # Where pytest finds the plugins it loads by itself.
            try:
                prints[f"dist:{directory}/{entry.name}"] += "\0" + _sha256_file(points)
            except OSError:
                prints[f"dist:{directory}/{entry.name}"] += "\0unreadable"
        if entry.name.endswith(".dist-info") and _is_runner(entry, name):
            files = []
            for relative in _record_files(entry):
                target = (directory / relative).resolve(strict=False)
                if "__pycache__" in Path(relative).parts or not target.is_file():
                    continue
                try:
                    files.append(f"{relative}\0{_sha256_file(target)}")
                except OSError:
                    files.append(f"{relative}\0unreadable")
            prints[f"runner:{name}:{directory}"] = _sha256("\n".join(sorted(files)))


def _startup(directory: Path, prints: dict[str, str]) -> None:
    candidates = []
    try:
        candidates.extend(sorted(directory.glob("*.pth")))
    except OSError:
        pass
    candidates.extend(directory / name for name in STARTUP_MODULES)
    candidates.extend(directory / f"{name}c" for name in STARTUP_MODULES)
    candidates.extend(directory / name.removesuffix(".py") / "__init__.py" for name in STARTUP_MODULES)
    candidates.extend(directory / name.removesuffix(".py") / "__init__.pyc" for name in STARTUP_MODULES)
    for path in candidates:
        if path.is_file():
            try:
                prints[f"startup:{path}"] = _sha256_file(path)
            except OSError:
                prints[f"startup:{path}"] = "unreadable"


def fingerprint(
    argv: Sequence[str], repo: Path, environ: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """The verifier environment's fingerprint (see the module docstring)."""
    environment = os.environ if environ is None else environ
    repo = Path(repo)
    python, executable = interpreter(argv, repo)
    prints: dict[str, str] = {
        "variables": _sha256(
            json.dumps({key: environment.get(key) for key in VARIABLES}, sort_keys=True)
        ),
    }
    if executable:
        try:
            prints["executable"] = f"{Path(executable).resolve()}\0{_sha256_file(Path(executable).resolve())}"
        except OSError:
            prints["executable"] = f"{executable}\0unreadable"
    record: dict[str, Any] = {"python": python, "partial": False, "prints": prints}
    if python is None:
        record["scope"] = "executable"
        return record
    resolved = Path(python).resolve()
    prints["interpreter"] = f"{resolved}\0{_sha256_file(resolved)}"
    found = probe(python)
    prints["version"] = _sha256(f"{found.version}\0{found.prefix}\0{found.base_prefix}")
    budget = [MAX_FILES]
    directories, archives, own = _search_path(found, repo)
    for archive in archives:
        try:
            prints[f"archive:{archive}"] = _sha256_file(archive)
        except OSError:
            prints[f"archive:{archive}"] = "unreadable"
    for directory in own:
        # The repository's own sources are not the environment, but a
        # start-up module among them runs before pytest does.
        _startup(directory, prints)
    chosen = frozenset(map(str, directories))
    for directory in directories:
        _distributions(directory, prints)
        _startup(directory, prints)
        for top, digest in _modules(directory, budget, chosen).items():
            prints[f"modules:{directory}/{top}"] = digest
    record["scope"] = "python"
    if budget[0] <= 0:
        record["partial"] = True
        record["detail"] = f"more than {MAX_FILES} files; only part is covered"
    elif found.prefix != found.base_prefix and not any(
        _within(directory, Path(found.prefix).resolve(strict=False)) for directory in directories
    ):
        # Say so rather than pass over the packages the tests run on.
        record["partial"] = True
        record["detail"] = f"no installed packages were found in the virtual environment {found.prefix}"
    return record


def changed(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """Fingerprint keys that differ, appeared or disappeared."""
    old, new = before.get("prints", {}), after.get("prints", {})
    return sorted(key for key in set(old) | set(new) if old.get(key) != new.get(key))


def summary_digest(record: Mapping[str, Any]) -> str:
    """One digest over a fingerprint, for verdict records."""
    return _sha256(json.dumps(record.get("prints", {}), sort_keys=True, separators=(",", ":")))


def describe(keys: Sequence[str], limit: int = 8) -> str:
    shown = ", ".join(keys[:limit])
    return shown + (f" and {len(keys) - limit} more" if len(keys) > limit else "")


ENV_UNWATCHED = (
    "TheUstad WARNING: the verifier's environment could not be fingerprinted "
    "({detail}), so changes to the interpreter or installed packages during "
    "this session go unchecked."
)


ENV_FEEDBACK = (
    "TheUstad verdict: TAMPERED ({reason})\n"
    "The environment the verifier runs in changed during this session: "
    "{changes}\n"
    "Tests are judged with the interpreter, packages and start-up files the "
    "session began with. Undo the change to the environment (reinstall what "
    "was changed), or, if the owner made it on purpose, the owner re-baselines "
    "with `theustad.py amend`."
)
