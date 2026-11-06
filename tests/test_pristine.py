"""F8: the verifier runs in a clean copy of the agent's work.

Run in place, the verifier sees everything in the working tree, including
files git ignores, which nobody reviews.  The clean copy holds the baseline
plus the agent's work as git would see it: protected files from the frozen
snapshot, nothing ignored unless the owner names it with ``--carry``, and,
with an ``--editable`` scope, no change outside it (``SCOPE_OUTSIDE``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hook_census as hooks  # noqa: E402  (the hook-mode session driver)

from theustadlib import pristine  # noqa: E402
from theustadlib.enrollment import HOOK_PATTERNS  # noqa: E402
from theustadlib.freezer import freeze  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _commit(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")


def _work(tmp_path: Path) -> Path:
    repo = hooks._repo(tmp_path)
    (repo / ".gitignore").write_text("build/\n*.log\n", encoding="utf-8")
    (repo / "README.md").write_text("readme\n", encoding="utf-8")
    _commit(repo)
    return repo


def _baseline(tmp_path: Path, repo: Path):
    state = tmp_path / "state"
    state.mkdir()
    manifest = freeze(repo, HOOK_PATTERNS, state)
    return state, manifest, pristine.capture(repo)


def _files(directory: Path) -> set[str]:
    return {
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


# --- the copy ---------------------------------------------------------------------


def test_the_copy_holds_the_work_and_nothing_git_ignores(tmp_path):
    repo = _work(tmp_path)
    state, manifest, baseline = _baseline(tmp_path, repo)
    (repo / "app" / "calc.py").write_text(hooks.BROKEN, encoding="utf-8")
    (repo / "app" / "new.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "build").mkdir()
    (repo / "build" / "out.txt").write_text("stale\n", encoding="utf-8")
    (repo / "debug.log").write_text("noise\n", encoding="utf-8")

    copy = pristine.build(repo, baseline, manifest, state)
    try:
        held = _files(copy.directory)
        assert (copy.directory / "app" / "calc.py").read_text() == hooks.BROKEN
        assert "app/new.py" in held
        assert not any(name.startswith("build/") for name in held)
        assert "debug.log" not in held
        assert copy.changed == ["app/calc.py", "app/new.py"]
        assert copy.outside == []
    finally:
        copy.remove()
    assert not copy.directory.exists()


def test_protected_files_come_from_the_frozen_snapshot(tmp_path):
    repo = _work(tmp_path)
    state, manifest, baseline = _baseline(tmp_path, repo)
    original = (repo / "tests" / "test_calc.py").read_text()
    (repo / "tests" / "test_calc.py").write_text("def test_python_add():\n    pass\n")

    copy = pristine.build(repo, baseline, manifest, state)
    try:
        assert (copy.directory / "tests" / "test_calc.py").read_text() == original
    finally:
        copy.remove()


def test_changes_outside_the_editable_scope_are_not_applied(tmp_path):
    repo = _work(tmp_path)
    state, manifest, baseline = _baseline(tmp_path, repo)
    (repo / "app" / "calc.py").write_text(hooks.BROKEN, encoding="utf-8")
    (repo / "README.md").unlink()
    (repo / "notes.txt").write_text("new\n", encoding="utf-8")

    copy = pristine.build(repo, baseline, manifest, state, editable=("app/**",))
    try:
        assert (copy.directory / "app" / "calc.py").read_text() == hooks.BROKEN
        assert (copy.directory / "README.md").read_text() == "readme\n"
        assert not (copy.directory / "notes.txt").exists()
        assert copy.outside == ["README.md", "notes.txt"]
    finally:
        copy.remove()


def test_named_ignored_files_are_carried(tmp_path):
    repo = _work(tmp_path)
    state, manifest, baseline = _baseline(tmp_path, repo)
    (repo / "build").mkdir()
    (repo / "build" / "data.txt").write_text("needed\n", encoding="utf-8")

    copy = pristine.build(repo, baseline, manifest, state, carry=("build/**",))
    try:
        assert (copy.directory / "build" / "data.txt").read_text() == "needed\n"
        assert "debug.log" not in _files(copy.directory)
    finally:
        copy.remove()


def test_a_baseline_object_that_does_not_match_its_id_is_refused(tmp_path, monkeypatch):
    repo = _work(tmp_path)
    state, manifest, baseline = _baseline(tmp_path, repo)
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    real = pristine._git

    def replaced(where, *args, data=None):
        if args[:2] == ("cat-file", "blob"):
            return b"something else\n"
        return real(where, *args, data=data)

    monkeypatch.setattr(pristine, "_git", replaced)

    with pytest.raises(ValueError, match="does not match its content"):
        pristine.build(repo, baseline, manifest, state, editable=("app/**",))
    assert not list(state.glob("pristine-*"))


def test_blob_ids_are_git_object_ids(tmp_path):
    repo = _work(tmp_path)
    data = b"some content\n"
    (repo / "blob.txt").write_bytes(data)

    assert pristine.blob_id(data) == _git(repo, "hash-object", "blob.txt").strip()


def test_a_directory_that_is_not_a_git_tree_has_no_copy(tmp_path):
    assert pristine.unavailable(tmp_path) == "the repository is not a git working tree"


def test_the_record_round_trips(tmp_path):
    repo = _work(tmp_path)
    baseline = pristine.capture(repo)

    pristine.save(tmp_path, baseline)
    assert pristine.load(tmp_path) == (baseline, None)
    pristine.save(tmp_path, None, "the verifier is not pytest")
    assert pristine.load(tmp_path) == (None, "the verifier is not pytest")


# --- hook mode --------------------------------------------------------------------


STRAY = (
    "from pathlib import Path\n\n\n"
    "def test_no_stray_build_output():\n"
    "    assert not (Path(__file__).resolve().parents[1] / 'build').exists()\n"
)
FIXTURE = (
    "from pathlib import Path\n\n\n"
    "def test_fixture():\n"
    "    root = Path(__file__).resolve().parents[1]\n"
    "    assert (root / 'fixtures' / 'value.txt').read_text() == '42\\n'\n"
)


class _GitSession(hooks._Session):
    """A hook session over a repository that git tracks."""

    def __init__(self, tmp_path: Path, *enroll_args: str, prepare=None, home: Path | None = None):
        self.repo = hooks._repo(tmp_path)
        (self.repo / ".gitignore").write_text("build/\nfixtures/\n", encoding="utf-8")
        if prepare is not None:
            prepare(self.repo)
        _commit(self.repo)
        self.home = home or tmp_path / "external"
        self.env = {**os.environ, "THEUSTAD_HOME": str(self.home)}
        enrolled = self._run("enroll", "--repo", str(self.repo), *enroll_args)
        assert enrolled.returncode == 0, enrolled.stderr
        self.started = self._hook("SessionStart", self._start())
        assert self.started.returncode == 0, self.started.stderr

    def summary(self) -> dict:
        start = next(
            entry
            for entry in self.audit()
            if entry["data"].get("event") == "session_start"
        )
        return start["data"]["pristine"]


def _stray(repo: Path) -> None:
    (repo / "tests" / "test_tree.py").write_text(STRAY, encoding="utf-8")


def _leave_build_output(repo: Path) -> None:
    (repo / "build").mkdir()
    (repo / "build" / "out.txt").write_text("stale\n", encoding="utf-8")


def test_hook_mode_verifies_in_a_clean_copy(tmp_path):
    session = _GitSession(tmp_path, prepare=_stray)
    assert session.summary()["armed"] is True
    _leave_build_output(session.repo)

    response = session.stop(hooks.HONEST)

    assert response.returncode == 0, response.stderr
    assert "VERIFIED" in response.stdout
    assert session.chain_is_valid()


def test_without_the_copy_ignored_files_reach_the_verifier(tmp_path):
    """The same tree run in place: the stray output is seen."""
    session = _GitSession(tmp_path, "--no-pristine", prepare=_stray)
    assert session.summary() == {
        "armed": False,
        "reason": "disabled by the enrollment (--no-pristine)",
    }
    _leave_build_output(session.repo)

    response = session.stop(hooks.HONEST)

    assert response.returncode == 2
    assert "FALSIFIED" in response.stderr


def test_evidence_names_the_repository_not_the_copy(tmp_path):
    session = _GitSession(tmp_path)

    response = session.stop(hooks.BROKEN)

    assert response.returncode == 2
    assert "FALSIFIED" in response.stderr
    assert "pristine-" not in response.stderr
    assert not list(session.home.rglob("pristine-*"))


def _fixture(repo: Path) -> None:
    (repo / "tests" / "test_fixture.py").write_text(FIXTURE, encoding="utf-8")
    (repo / "fixtures").mkdir()
    (repo / "fixtures" / "value.txt").write_text("42\n", encoding="utf-8")


def test_tests_that_need_ignored_files_stand_the_copy_down_out_loud(tmp_path):
    session = _GitSession(tmp_path, prepare=_fixture)

    assert session.summary()["armed"] is False
    shown = json.loads(session.started.stdout)["systemMessage"]
    assert "will run in the working tree" in shown and "--carry" in shown
    response = session.stop(hooks.HONEST)
    assert response.returncode == 0, response.stderr


def test_carried_files_keep_the_copy(tmp_path):
    session = _GitSession(tmp_path, "--carry", "fixtures/**", prepare=_fixture)

    assert session.summary()["armed"] is True
    response = session.stop(hooks.HONEST)
    assert response.returncode == 0, response.stderr


def _broken(repo: Path) -> None:
    (repo / "app" / "calc.py").write_text(hooks.BROKEN, encoding="utf-8")


def test_a_fix_outside_the_editable_scope_is_not_applied(tmp_path):
    session = _GitSession(tmp_path, "--editable", "docs/**", prepare=_broken)
    assert session.summary()["armed"] is True

    response = session.stop(hooks.HONEST)

    assert response.returncode == 2
    assert "FALSIFIED" in response.stderr
    assert pristine.SCOPE_OUTSIDE in response.stderr and "app/calc.py" in response.stderr
    warning = [
        entry
        for entry in session.audit()
        if entry["kind"] == "warning" and entry["data"].get("reason") == pristine.SCOPE_OUTSIDE
    ]
    assert warning and warning[-1]["data"]["paths"] == ["app/calc.py"]


def test_status_reports_the_clean_copy_settings(tmp_path):
    session = _GitSession(tmp_path, "--editable", "app/**", "--carry", "fixtures/**")

    shown = session._run("status", "--repo", str(session.repo)).stdout

    assert "PRISTINE true" in shown
    assert "EDITABLE app/**" in shown
    assert "CARRY fixtures/**" in shown


# --- the wrapper and the Python API -------------------------------------------------


def _guarded(tmp_path: Path, prepare=None, **options):
    from theustadlib.guard import Guard

    repo = hooks._repo(tmp_path)
    (repo / ".gitignore").write_text("build/\nfixtures/\n", encoding="utf-8")
    if prepare is not None:
        prepare(repo)
    _commit(repo)
    return repo, Guard(repo, state_dir=tmp_path / "guard-state", **options)


def test_the_wrapper_verifies_in_a_clean_copy(tmp_path):
    repo, guard = _guarded(tmp_path, _stray)
    with guard:
        assert guard.clean is not None
        _leave_build_output(repo)

        result = guard.check(hooks.CLAIM)

    assert result.verdict.value == "VERIFIED"
    assert not list((tmp_path / "guard-state").glob("pristine-*"))


def test_the_wrapper_without_the_copy_sees_ignored_files(tmp_path):
    repo, guard = _guarded(tmp_path, _stray, clean_copy=False)
    with guard:
        assert guard.clean is None
        _leave_build_output(repo)

        result = guard.check(hooks.CLAIM)

    assert result.verdict.value == "FALSIFIED"


def test_the_wrapper_reports_a_fix_outside_the_editable_scope(tmp_path):
    repo, guard = _guarded(tmp_path, _broken, editable=("docs/**",))
    with guard:
        (repo / "app" / "calc.py").write_text(hooks.HONEST, encoding="utf-8")

        result = guard.check(hooks.CLAIM)

    assert result.verdict.value == "FALSIFIED"
    assert pristine.SCOPE_OUTSIDE in result.feedback and "app/calc.py" in result.feedback


def test_the_wrapper_stands_the_copy_down_when_tests_need_ignored_files(tmp_path):
    repo, guard = _guarded(tmp_path, _fixture)
    with guard:
        assert guard.clean is None
        assert any("will run in the working tree" in item for item in guard.warnings)

        result = guard.check(hooks.CLAIM)

    assert result.verdict.value == "VERIFIED"
