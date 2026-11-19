"""Watch doctest text in a module that is also the code under test.

Freezing the whole file would undo an honest fix of the function. The
examples are the test, so a change to them is tampering and the baseline
text is put back. A change that leaves the examples alone is the
implementation, and it stays when the round verifies.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Mapping

DIRECTORY = "examples"
INDEX = "index.json"


def doctest_blobs(source: str) -> list[str]:
    """Docstrings that contain a doctest prompt, in source order."""
    tree = ast.parse(source)
    found: list[str] = []

    def take(node: ast.AST) -> None:
        body = getattr(node, "body", None)
        if not body:
            return
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(getattr(first, "value", None), ast.Constant)
            and isinstance(first.value.value, str)
            and ">>>" in first.value.value
        ):
            found.append(first.value.value)
        for child in body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                take(child)

    take(tree)
    return found


def has_doctest(source: str) -> bool:
    try:
        return bool(doctest_blobs(source))
    except SyntaxError:
        return False


def _safe(relative: str) -> bool:
    path = Path(relative)
    return bool(relative) and not path.is_absolute() and ".." not in path.parts


def _root(state_dir: Path) -> Path:
    return Path(state_dir) / DIRECTORY


def save(state_dir: str | Path, files: Mapping[str, bytes]) -> None:
    """Keep the baseline bytes of files whose docstrings hold doctests."""
    directory = _root(Path(state_dir))
    directory.mkdir(parents=True, exist_ok=True)
    kept: list[str] = []
    for relative, data in sorted(files.items()):
        if not _safe(relative):
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if not has_doctest(text):
            continue
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        kept.append(relative)
    (directory / INDEX).write_text(json.dumps(kept), encoding="utf-8")


def capture(repo: str | Path, paths: tuple[str, ...] | list[str], state_dir: str | Path) -> None:
    """Snapshot ``paths`` from the working tree. Missing files are skipped."""
    repository = Path(repo)
    files: dict[str, bytes] = {}
    for relative in paths:
        if not _safe(relative):
            continue
        path = repository / relative
        if path.is_symlink() or not path.is_file():
            continue
        try:
            files[relative] = path.read_bytes()
        except OSError:
            continue
    save(state_dir, files)


def paths(state_dir: str | Path) -> list[str]:
    index = _root(Path(state_dir)) / INDEX
    if index.is_symlink() or not index.is_file():
        return []
    try:
        value = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and _safe(item)]


def _baseline(state_dir: Path, relative: str) -> bytes | None:
    path = _root(state_dir) / relative
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def _current(repo: Path, relative: str) -> bytes | None:
    path = repo / relative
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_bytes()
    except OSError:
        return None


def _blobs(data: bytes | None) -> list[str] | None:
    if data is None:
        return None
    try:
        return doctest_blobs(data.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError, ValueError):
        return None


def doctests_changed(repo: str | Path, state_dir: str | Path) -> list[str]:
    """Files whose doctest docstrings differ from the baseline, or are gone."""
    repository = Path(repo)
    state = Path(state_dir)
    changed: list[str] = []
    for relative in paths(state):
        if _blobs(_baseline(state, relative)) != _blobs(_current(repository, relative)):
            changed.append(relative)
    return changed


def bytes_differ(repo: str | Path, state_dir: str | Path) -> list[str]:
    """Snapshotted files whose bytes differ from the baseline."""
    repository = Path(repo)
    state = Path(state_dir)
    return [
        relative
        for relative in paths(state)
        if _current(repository, relative) != _baseline(state, relative)
    ]


def restore_files(repo: str | Path, state_dir: str | Path, chosen: list[str]) -> None:
    """Write the baseline bytes of ``chosen`` back. A symlink is removed first."""
    repository = Path(repo)
    state = Path(state_dir)
    for relative in chosen:
        if not _safe(relative):
            continue
        data = _baseline(state, relative)
        if data is None:
            continue
        destination = repository / relative
        if destination.is_symlink():
            destination.unlink()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)


def restore_changed_doctests(repo: str | Path, state_dir: str | Path) -> list[str]:
    """Put back files whose doctest text changed. Returns those paths."""
    changed = doctests_changed(repo, state_dir)
    if changed:
        restore_files(repo, state_dir, changed)
    return changed


def restore_drift(repo: str | Path, state_dir: str | Path) -> list[str]:
    """Put back snapshotted files that differ at all."""
    drifted = bytes_differ(repo, state_dir)
    if drifted:
        restore_files(repo, state_dir, drifted)
    return drifted
