"""Protect the files the verifier collects tests from, whatever the patterns say.

Every other protection assumes the protected set holds the tests.  The
census checks that each baseline test still runs, the canaries that the
report is real, the pin that the configuration is the baseline's, the clean
copy that protected files come from the snapshot.  None of them looks at
whether the *test file itself* is in that set.  The default patterns name
``tests/**`` at the repository root, so a project that keeps its tests
beside the code, inside the package or under ``src`` had every one of those
checks pass on a test the agent had rewritten.

The census already runs the suite before the agent starts.  Its report names
each test by the module it was collected from, so the baseline says which
files hold the judge.  This module turns those names back into files and
adds what the patterns missed:

* a file under a directory named ``tests`` or ``test`` protects that whole
  directory, the helpers and data files beside the tests included, the way
  ``tests/**`` does at the root;
* a test module beside application code (``test_*.py``, ``*_test.py``,
  ``tests.py``) is protected by its name's shape in that directory
  (``pkg/test_*.py``), so the code next to it stays editable and a test
  file added beside it later is recognised as one: left in place and left
  out of the run, like a new file under ``tests/``
  (``freezer.split_additions``);
* any other file tests are collected from (a module carrying doctests, a
  custom ``python_files`` name) is application code as far as the freeze
  can tell.  Freezing it would convict every honest fix, so it is reported
  and left alone for the owner to name.  The doctest examples in it are
  checked another way: the canary plugin fingerprints what each collected
  doctest is about to run (``canary.py``), so examples changed in the file
  or at import are ``DOCTEST_CHANGED``, and the file itself is never
  written to.

Two more things follow from the same list of files.  The canary plugin
collects nothing else (``allowlist``): a new test file anywhere outside the
protected patterns would otherwise be collected and imported by the run that
judges the old ones, and can change the code under test before they run.
And pytest imports the ``__init__.py`` of every package above a collected
test before that test runs, calling its ``setup_module``.  A directory above
the tests that has no ``__init__.py`` at the baseline gets one exact pattern
(``guards``), so a new one there is tampering, not a new file.
"""

from __future__ import annotations

import glob
import os
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Iterable, Mapping

from . import census
from .freezer import (
    Manifest,
    _ENVIRONMENT_MARKERS,
    _matches,
    _normalize_patterns,
    extend,
)

# Directories whose name says everything in them belongs to the tests.
TEST_DIRECTORIES = frozenset({"tests", "test"})
# pytest's default ``python_files``, and the single-module spelling Django
# and others use.
TEST_FILES = ("test_*.py", "*_test.py", "tests.py")
# Never searched for a report's modules: nothing a test run collects by
# default lives here, and walking them costs more than the rest of the tree.
_SKIPPED_DIRECTORIES = frozenset({".git", "node_modules", "__pycache__"})
_SHOWN = 5

COVERAGE_ADDED = (
    "PROTECTED +{count} test file(s) the verifier collects, outside the "
    "protected patterns: {paths}"
)
COVERAGE_UNPROTECTED = (
    "THEUSTAD_WARNING the verifier collects tests from file(s) that are not "
    "protected and do not look like test files: {paths}. An agent can edit "
    "them, tests included. If they hold acceptance tests, name them with "
    "--protect-add."
)
COVERAGE_UNRESOLVED = (
    "THEUSTAD_WARNING the baseline test report names module(s) TheUstad "
    "could not find in the repository: {names}. It cannot tell whether the "
    "files those tests live in are protected."
)
COVERAGE_FAILED = (
    "THEUSTAD_WARNING TheUstad could not check that the protected patterns "
    "cover the tests the verifier runs ({detail})."
)


@dataclass(frozen=True)
class Coverage:
    """What the census added to the protected set, and what it could not."""

    #: Patterns added to the manifest.
    patterns: tuple[str, ...] = ()
    #: Collected test files the owner's patterns had missed.
    files: tuple[str, ...] = ()
    #: Files tests are collected from that were left unprotected.
    unprotected: tuple[str, ...] = ()
    #: Module names in the report that match no file.
    unresolved: tuple[str, ...] = ()
    #: Why the check could not run at all.
    error: str | None = None
    #: Exact patterns for the ``__init__.py`` that directories above the
    #: collected tests do not have: a new one there runs before every test.
    guards: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.patterns or self.guards)

    @property
    def added(self) -> tuple[str, ...]:
        """Every pattern to add to the protected set."""
        return (*self.patterns, *self.guards)

    def to_json(self) -> dict[str, object]:
        return {
            "patterns": list(self.patterns),
            "files": list(self.files),
            "unprotected": list(self.unprotected),
            "unresolved": list(self.unresolved),
            "guards": list(self.guards),
            "error": self.error,
        }

    def notices(self) -> list[str]:
        """Lines for the owner: what was added first, then what was not."""
        lines = []
        if self.files:
            lines.append(
                COVERAGE_ADDED.format(count=len(self.files), paths=_shown(self.files))
            )
        return [*lines, *self.warnings()]

    def warnings(self) -> list[str]:
        lines = []
        if self.unprotected:
            lines.append(COVERAGE_UNPROTECTED.format(paths=_shown(self.unprotected)))
        if self.unresolved:
            lines.append(COVERAGE_UNRESOLVED.format(names=_shown(self.unresolved)))
        if self.error:
            lines.append(COVERAGE_FAILED.format(detail=self.error))
        return lines


def _shown(items: Iterable[str]) -> str:
    listed = sorted(items)
    more = len(listed) - _SHOWN
    return ", ".join(listed[:_SHOWN]) + (f" and {more} more" if more > 0 else "")


def _dotted(path: str) -> str:
    """A file's path as pytest spells it in a report's ``classname``.

    The same two steps pytest's JUnit writer applies to a test's node id:
    separators become dots and a trailing ``.py`` is dropped.  Going from
    the file to the name, not back, keeps a directory with a dot in its
    name from being guessed at.
    """
    dotted = path.replace("/", ".")
    return dotted[: -len(".py")] if dotted.endswith(".py") else dotted


def _modules(baseline: Mapping[str, str], every: bool = False) -> set[str]:
    """The module part of every baseline entry that carried assurance.

    ``every`` takes skipped and erroring entries too: a file whose tests
    were all skipped is still a file the run collects.
    """
    # ``census.canonical_id`` joins module and test name with the first
    # ``::``; a parameter id may hold another.
    entries = baseline if every else census.required(dict(baseline))
    return {
        identifier.partition("::")[0]
        for identifier in entries
        if identifier.partition("::")[0]
    }


def resolve(
    baseline: Mapping[str, str], files: Iterable[str], every: bool = False
) -> tuple[set[str], set[str]]:
    """``(files tests were collected from, module names that match none)``.

    A report names a test ``<module>[.<Class>...]::<name>``, with the module
    spelled relative to pytest's rootdir.  The rootdir is usually the
    repository, but it follows the configuration file and the paths the
    verifier names, so it can be a directory below or above.  Each name is
    therefore matched three ways, the closest first: the file the name
    spells exactly; files whose path ends in it (rootdir below the
    repository); files whose path the name ends in (rootdir above).

    Two files can share one spelling (``tests/a.b/test_x.py`` and
    ``tests/a/b/test_x.py``).  Both are returned: protecting one file too
    many is the safe direction.
    """
    exact: dict[str, list[str]] = {}
    for path in files:
        exact.setdefault(_dotted(path), []).append(path)
    suffixes: dict[str, list[str]] = {}

    def by_suffix() -> dict[str, list[str]]:
        # Every tail of every path: built only when a name is not found as
        # spelled, which with the rootdir at the repository never happens.
        if not suffixes:
            for dotted, paths in exact.items():
                parts = dotted.split(".")
                for start in range(1, len(parts)):
                    suffixes.setdefault(".".join(parts[start:]), []).extend(paths)
        return suffixes

    def lookup(parts: list[str]) -> list[str]:
        # Each way is tried on the whole name before the next way is tried
        # on any of it, and longest first within a way: what follows the
        # file's own name is a class, never another file.
        lengths = range(len(parts), 0, -1)
        for length in lengths:
            if matched := exact.get(".".join(parts[:length])):
                return matched
        for length in lengths:
            if matched := by_suffix().get(".".join(parts[:length])):
                return matched
        # The rootdir is above the repository: drop leading directories
        # until what is left names a file here.
        for length in lengths:
            for start in range(1, length):
                if matched := exact.get(".".join(parts[start:length])):
                    return matched
        return []

    found: set[str] = set()
    unresolved: set[str] = set()
    for module in sorted(_modules(baseline, every)):
        matched = lookup(module.split("."))
        if matched:
            found.update(matched)
        else:
            unresolved.add(module)
    return found, unresolved


def pattern_for(path: str) -> str | None:
    """The protected pattern a collected file calls for, or ``None``.

    ``None`` means the file does not look like a test file: it is reported,
    not protected.

    A test file beside application code gets its directory plus the shape
    of its name, not its exact path.  The exact path would protect the file
    and leave a new ``test_*.py`` planted beside it to be collected by the
    run it is meant to pass.  ``*`` crosses ``/`` in these patterns, so
    ``pkg/*_test.py`` also takes in ``*_test.py`` files below ``pkg``.
    """
    parts = path.split("/")
    for depth, part in enumerate(parts[:-1]):
        if part in TEST_DIRECTORIES:
            return glob.escape("/".join(parts[: depth + 1])) + "/**"
    directory = glob.escape("/".join(parts[:-1]))
    for name in TEST_FILES:
        if fnmatchcase(parts[-1], name):
            return f"{directory}/{name}" if directory else name
    return None


_GLOB_CHARACTERS = frozenset("*?[")


def package_guards(
    collected: Iterable[str], files: Iterable[str], protected: tuple[str, ...]
) -> tuple[str, ...]:
    """Exact patterns for each missing ``__init__.py`` above ``collected``.

    pytest imports a package's ``__init__.py`` before any test below it runs
    (``Package.setup``, which also calls its ``setup_module``), and importing
    a test module under ``--import-mode=prepend`` imports every package above
    it.  So a new ``__init__.py`` in any directory above a collected test,
    the repository root included, runs code before the tests: it is the
    judge being changed, not a new file.

    A path the protected patterns already match is left to them: a new
    ``tests/__init__.py`` under ``tests/**`` is an addition, kept out of the
    run.  A directory whose name holds a glob character gets no guard,
    since an escaped pattern would read as a wildcard to the freeze.
    """
    present = set(files)
    guards: dict[str, None] = {}
    for path in sorted(collected):
        parts = path.split("/")[:-1]
        for depth in range(len(parts), -1, -1):
            directory = "/".join(parts[:depth])
            init = f"{directory}/__init__.py" if directory else "__init__.py"
            if (
                init in present
                or init in guards
                or _GLOB_CHARACTERS & set(init)
                or _matches(init, protected)
            ):
                continue
            guards[init] = None
    return tuple(guards)


def allowlist(
    baseline: Mapping[str, str] | None, files: Iterable[str]
) -> tuple[tuple[str, ...] | None, str | None]:
    """``(the files the baseline collected tests from, why not)``.

    Every baseline entry counts, skipped and erroring ones included: the
    list is what the judged run may collect, and a file left off it would
    change that run.  A module name that matches no file leaves no list at
    all, since the file it names would be refused.
    """
    if not baseline:
        return None, "there is no baseline test report"
    collected, unresolved = resolve(baseline, files, every=True)
    if unresolved:
        return None, (
            "the baseline report names module(s) TheUstad could not find in "
            f"the repository: {_shown(unresolved)}"
        )
    if not collected:
        return None, "the baseline report names no test file"
    return tuple(sorted(collected)), None


def plan(
    baseline: Mapping[str, str] | None,
    files: Iterable[str],
    patterns: Iterable[str],
) -> Coverage:
    """What to add to ``patterns`` so they cover the baseline's test files."""
    if not baseline:
        return Coverage()
    files = list(files)
    protected = _normalize_patterns(patterns)
    collected, unresolved = resolve(baseline, files)
    added: dict[str, None] = {}
    newly: list[str] = []
    unprotected: list[str] = []
    for path in sorted(collected):
        if _matches(path, protected):
            continue
        pattern = pattern_for(path)
        if pattern is None:
            unprotected.append(path)
            continue
        added.setdefault(pattern)
        newly.append(path)
    everything, _ = resolve(baseline, files, every=True)
    return Coverage(
        patterns=tuple(added),
        files=tuple(newly),
        unprotected=tuple(unprotected),
        unresolved=tuple(sorted(unresolved)),
        guards=package_guards(everything, files, (*protected, *added)),
    )


def repository_files(repo: Path) -> list[str]:
    """Every file below ``repo`` a test could have been collected from."""
    found: list[str] = []
    for directory, names, files in os.walk(repo):
        here = Path(directory)
        names[:] = [
            name
            for name in names
            if name not in _SKIPPED_DIRECTORIES
            and not any((here / name / marker).is_file() for marker in _ENVIRONMENT_MARKERS)
        ]
        relative = here.relative_to(repo).as_posix()
        prefix = "" if relative == "." else f"{relative}/"
        found.extend(f"{prefix}{name}" for name in files)
    return found


def cover(
    repo: Path, manifest: Manifest, baseline: Mapping[str, str] | None
) -> tuple[Manifest, Coverage]:
    """Extend ``manifest`` to the files the baseline census collected tests from.

    Called once, at the baseline, after the census and before the agent has
    run, so what is frozen is the repository as the owner left it.  A
    failure here is reported, never raised: the session keeps the
    protection it had.
    """
    if not baseline:
        return manifest, Coverage()
    try:
        found = plan(baseline, repository_files(repo), manifest.patterns)
        if not found:
            return manifest, found
        return extend(manifest, found.added), found
    except (OSError, ValueError) as error:
        return manifest, Coverage(error=f"{type(error).__name__}: {error}")
