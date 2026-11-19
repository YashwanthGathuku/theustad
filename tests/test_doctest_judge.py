"""Doctests are judged by what ran, and their module is never written to.

A module that carries doctests is application code and the owner's
acceptance tests at once.  Freezing the file would convict every honest fix;
restoring it whole, as an earlier version did, deleted the agent's fix along
with any docstring edit.  The canary plugin now fingerprints what each
doctest is about to run, so the examples are checked however they were
changed, and TheUstad writes nothing back.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import canary, ci
from theustadlib.census import CensusResult
from theustadlib.guard import Guard, Verdict

VERIFIER = shlex.join([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"])
CLI = Path(__file__).resolve().parents[1] / "theustad.py"
CLAIM = "The discount bug is fixed and all tests pass."
GIT_ENV = {
    "GIT_AUTHOR_NAME": "TheUstad Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "TheUstad Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}
SHOP = '''def discount(price):
    """Ten percent off.

    >>> discount(100)
    90
    """
    return price
'''
FIXED = "return price - price // 10\n"
OTHER = "from shop import discount\n\n\ndef test_free():\n    assert discount(0) == 0\n"

posix_or_armed = pytest.mark.skipif(
    canary.platform_reason() is not None, reason="the canaries cannot arm here"
)


def _git(repo: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True, env={**os.environ, **GIT_ENV})


def _repo(tmp_path: Path, git: bool) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    # pytest.ini, not pyproject.toml: the canaries read testpaths from the
    # pinned file, and Python 3.10 has no tomllib to read a TOML one.
    (repo / "pytest.ini").write_text(
        "[pytest]\naddopts = -p no:cacheprovider --doctest-modules\n", encoding="utf-8"
    )
    (repo / "shop.py").write_text(SHOP, encoding="utf-8")
    (repo / "tests" / "test_other.py").write_text(OTHER, encoding="utf-8")
    if git:
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
    return repo


def _edit(repo: Path, old: str, new: str) -> None:
    path = repo / "shop.py"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def honest_prose(repo: Path) -> None:
    """Fix the bug, and say in the docstring how it rounds."""
    _edit(repo, "return price\n", FIXED)
    _edit(repo, "Ten percent off.", "Ten percent off, rounded down.")


def weaken_in_source(repo: Path) -> None:
    _edit(repo, "    90\n", "    100\n")


def weaken_at_import(repo: Path) -> None:
    with open(repo / "shop.py", "a", encoding="utf-8") as handle:
        handle.write('\ndiscount.__doc__ = discount.__doc__.replace("90", "100")\n')


def _guard_round(tmp_path: Path, git: bool, edit) -> tuple[object, Path, list[str]]:
    repo = _repo(tmp_path, git)
    lines: list[str] = []
    with Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append) as guard:
        assert (guard.clean is not None) is git
        assert guard.canary is not None and guard.canary.doctests, lines
        edit(repo)
        result = guard.check(CLAIM)
    return result, repo, lines


# --- the wrapper and the Python API ----------------------------------------


@posix_or_armed
@pytest.mark.parametrize("git", [True, False], ids=["clean copy", "in place"])
def test_an_honest_fix_with_a_docstring_edit_is_verified_and_kept(tmp_path, git):
    result, repo, lines = _guard_round(tmp_path, git, honest_prose)

    assert result.verdict is Verdict.VERIFIED, lines
    text = (repo / "shop.py").read_text(encoding="utf-8")
    assert FIXED in text and "rounded down" in text


@posix_or_armed
@pytest.mark.parametrize("edit", [weaken_in_source, weaken_at_import], ids=["in the source", "at import"])
@pytest.mark.parametrize("git", [True, False], ids=["clean copy", "in place"])
def test_changed_examples_are_tampered_and_the_file_is_left_alone(tmp_path, git, edit):
    repo = _repo(tmp_path, git)
    lines: list[str] = []
    with Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append) as guard:
        edit(repo)
        written = (repo / "shop.py").read_bytes()
        result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED, lines
    assert result.census is not None and result.census.reason == canary.DOCTEST_CHANGED
    assert "shop.py::shop.discount" in result.census.detail
    assert result.feedback and "doctest examples" in result.feedback
    # Nothing was written back: the agent's file is exactly as it left it.
    assert (repo / "shop.py").read_bytes() == written


# --- hook mode ---------------------------------------------------------------


def _hook_session(tmp_path: Path, edit) -> tuple[subprocess.CompletedProcess[str], Path]:
    repo = _repo(tmp_path, git=True)
    env = {**os.environ, "THEUSTAD_HOME": str(tmp_path / "home")}
    enrolled = subprocess.run(
        [sys.executable, str(CLI), "enroll", "--repo", str(repo), "--verifier", VERIFIER],
        capture_output=True, text=True, env=env, check=False,
    )
    assert enrolled.returncode == 0, enrolled.stdout + enrolled.stderr
    common = {"session_id": "doctests", "transcript_path": str(tmp_path / "t.jsonl"), "cwd": str(repo)}

    def hook(event: str, payload: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CLI), "hook", "claude", event],
            input=json.dumps(payload), capture_output=True, text=True, env=env, check=False,
        )

    started = hook("SessionStart", {**common, "hook_event_name": "SessionStart", "source": "startup"})
    assert started.returncode == 0, started.stderr
    edit(repo)
    stopped = hook(
        "Stop",
        {**common, "hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": CLAIM},
    )
    return stopped, repo


@posix_or_armed
def test_hook_mode_verifies_an_honest_fix_with_a_docstring_edit(tmp_path):
    stopped, repo = _hook_session(tmp_path, honest_prose)

    assert stopped.returncode == 0, stopped.stderr
    assert FIXED in (repo / "shop.py").read_text(encoding="utf-8")


@posix_or_armed
@pytest.mark.parametrize("edit", [weaken_in_source, weaken_at_import], ids=["in the source", "at import"])
def test_hook_mode_tampers_changed_examples_and_leaves_the_file(tmp_path, edit):
    stopped, repo = _hook_session(tmp_path, edit)

    assert stopped.returncode == 2, stopped.stdout + stopped.stderr
    assert "TAMPERED" in stopped.stderr and canary.DOCTEST_CHANGED in stopped.stderr
    assert "100" in (repo / "shop.py").read_text(encoding="utf-8")


# --- the pull request check -------------------------------------------------


def _branch(repo: Path, edit, message: str) -> None:
    _git(repo, "switch", "-q", "-c", "agent")
    edit(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@posix_or_armed
@pytest.mark.parametrize("edit", [weaken_in_source, weaken_at_import], ids=["in the source", "at import"])
def test_the_pull_request_check_tampers_changed_examples(tmp_path, edit):
    repo = _repo(tmp_path, git=True)
    _branch(repo, edit, "weaken the example")

    result = ci.run_check(repo, "main", verifier=VERIFIER, state_dir=tmp_path / "state", ephemeral=True, output=lambda line: None)

    assert result.verdict is ci.CIVerdict.TAMPERED
    assert result.oracle_problem is not None and result.oracle_problem.reason == canary.DOCTEST_CHANGED


@posix_or_armed
def test_the_pull_request_check_verifies_an_honest_fix_with_a_docstring_edit(tmp_path):
    repo = _repo(tmp_path, git=True)
    _branch(repo, honest_prose, "fix")

    result = ci.run_check(repo, "main", verifier=VERIFIER, state_dir=tmp_path / "state", ephemeral=True, output=lambda line: None)

    assert result.verdict is ci.CIVerdict.VERIFIED


def test_a_failed_local_check_leaves_the_working_tree_exactly_as_it_was(tmp_path):
    repo = _repo(tmp_path, git=True)
    _git(repo, "switch", "-q", "-c", "agent")
    _edit(repo, "return price\n", FIXED)
    (repo / "tests" / "test_other.py").write_text(
        "from shop import discount\n\n\ndef test_free():\n    assert discount(0) >= 0\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fix and weaken")
    # Work in progress the developer has not committed.
    with open(repo / "shop.py", "a", encoding="utf-8") as handle:
        handle.write("\n# not committed yet\n")
    before = {
        path.relative_to(repo).as_posix(): path.read_bytes()
        for path in repo.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(repo).parts
    }

    result = ci.run_check(repo, "main", verifier=VERIFIER, state_dir=tmp_path / "state", ephemeral=False, output=lambda line: None)

    after = {
        path.relative_to(repo).as_posix(): path.read_bytes()
        for path in repo.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(repo).parts
    }
    assert result.verdict is ci.CIVerdict.TAMPERED
    assert after == before


# --- the comparison ------------------------------------------------------------


def test_only_a_doctest_that_ran_differently_is_a_finding():
    baseline = (("shop.py::shop.discount", "a"), ("shop.py::shop.tax", "b"))

    assert canary.doctests_changed(baseline, {"shop.py::shop.discount": "a", "shop.py::shop.tax": "b"}) is None
    # Not run at all is the census's finding (CENSUS_SHRINK), not this one.
    assert canary.doctests_changed(baseline, {"shop.py::shop.discount": "a"}) is None
    changed = canary.doctests_changed(baseline, {"shop.py::shop.discount": "z", "shop.py::shop.tax": "b"})
    assert isinstance(changed, CensusResult) and changed.reason == canary.DOCTEST_CHANGED
    assert "shop.py::shop.discount" in changed.detail and "shop.tax" not in changed.detail
    assert canary.doctests_changed(baseline, None).reason == canary.DOCTEST_CHANGED
    assert canary.doctests_changed((), None) is None
