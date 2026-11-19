"""A new test is not an edited judge, and nothing the agent wrote is destroyed.

"Write a test for this" is an everyday request.  The wrapper and hook mode
used to treat every new file under a protected path as tampering: the file
was deleted, the round was TAMPERED and the agent was told to fix
application code, which it could not do because it had been asked for a
test.  The pull request check never worked that way: it leaves new protected
files out of the acceptance run and judges by the tests the change started
from.  The wrapper and hook mode now do the same.

What still counts as tampering is a change to how the *existing* tests run:
an edited or deleted protected file, or a new file that pytest or the agent
host reads as configuration (a ``conftest.py`` beside existing tests, a
module shadowing pytest, the repository's host settings).  Those are put
back as before -- but the agent's version is kept in TheUstad's state, so
the owner can look at it and accept it.
"""

import builtins
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hook_census as hooks  # noqa: E402

import theustad  # noqa: E402
from theustadlib import freezer, pristine
from theustadlib.freezer import Tampering
from theustadlib.guard import Guard, Verdict


VERIFIER = shlex.join([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"])
BROKEN = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
TEST = "from app.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
WEAKENED = "from app.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == -1\n"
NEW_TEST = "from app.calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
# Imported before test_calc.py, so the name the existing test imports is
# already the replaced one.
PATCHING_TEST = (
    "import app.calc\n\napp.calc.add = lambda a, b: a + b\n\n\n"
    "def test_nothing():\n    assert True\n"
)
PATCHING_CONFTEST = "import app.calc\n\napp.calc.add = lambda a, b: a + b\n"
CLAIM = "I fixed add() and all tests pass."
GIT_ENV = {
    "GIT_AUTHOR_NAME": "TheUstad Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "TheUstad Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def _repo(tmp_path: Path, *, git: bool) -> Path:
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text(BROKEN, encoding="utf-8")
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
    if git:
        for arguments in (
            ("init", "-q", "-b", "main"),
            ("config", "core.autocrlf", "false"),
            ("add", "-A"),
            ("commit", "-q", "-m", "base"),
        ):
            done = subprocess.run(
                ["git", *arguments],
                cwd=repo,
                capture_output=True,
                text=True,
                env={**os.environ, **GIT_ENV},
                check=False,
            )
            assert done.returncode == 0, done.stdout + done.stderr
    return repo


@pytest.fixture(params=["clean copy", "in place"])
def guarded(request, tmp_path):
    """One repository judged both ways the verifier can run."""
    git = request.param == "clean copy"
    repo = _repo(tmp_path, git=git)
    lines: list[str] = []
    guard = Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append)
    assert (guard.clean is not None) is git, lines
    return repo, guard, lines


# -- new files -------------------------------------------------------------


def test_a_new_test_file_is_left_in_place_and_reported(guarded):
    repo, guard, lines = guarded
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")

    result = guard.check("I added mul() with a test. All tests pass.")

    assert result.verified, lines
    assert result.tampering is None
    assert result.additions == ("tests/test_mul.py",)
    assert (repo / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST
    assert any(line.startswith("EXCLUDED") and "tests/test_mul.py" in line for line in lines)
    excluded = [
        entry
        for entry in map(json.loads, guard.audit_path.read_text(encoding="utf-8").splitlines())
        if entry["data"].get("reason") == "ADDED_EXCLUDED"
    ]
    assert excluded and excluded[0]["data"]["paths"] == ["tests/test_mul.py"]


def test_a_new_test_cannot_change_how_the_existing_ones_behave(guarded):
    """Left in the tree, it is still left out of the run that decides the verdict."""
    repo, guard, lines = guarded
    planted = repo / "tests" / "test_aaa_patch.py"
    planted.write_text(PATCHING_TEST, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verdict is Verdict.FALSIFIED, lines
    assert result.additions == ("tests/test_aaa_patch.py",)
    assert planted.read_text(encoding="utf-8") == PATCHING_TEST


def test_a_new_test_that_fails_does_not_decide_the_verdict(guarded):
    """The session is judged by the tests it started with."""
    repo, guard, _ = guarded
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")
    (repo / "tests" / "test_later.py").write_text(
        "def test_not_built_yet():\n    assert False\n", encoding="utf-8"
    )

    assert guard.check(CLAIM).verified


def test_a_new_directory_of_tests_may_bring_its_own_conftest(guarded):
    """Nothing the session started with lives under a directory that is new."""
    repo, guard, lines = guarded
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")
    suite = repo / "tests" / "integration"
    suite.mkdir()
    (suite / "conftest.py").write_text("import pytest\n", encoding="utf-8")
    (suite / "test_api.py").write_text(NEW_TEST, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verified, lines
    assert "tests/integration/conftest.py" in result.additions
    assert (suite / "conftest.py").is_file() and (suite / "test_api.py").is_file()


def test_new_files_are_judged_the_same_way_on_every_round(guarded):
    repo, guard, _ = guarded
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")

    assert guard.check(CLAIM).verdict is Verdict.FALSIFIED
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")
    second = guard.check(CLAIM)

    assert second.verified and second.additions == ("tests/test_mul.py",)
    assert (repo / "tests" / "test_mul.py").is_file()


# -- what is still tampering, and what happens to the agent's version -------


def test_an_edited_test_is_put_back_and_the_agents_version_is_kept(guarded):
    repo, guard, lines = guarded
    test_file = repo / "tests" / "test_calc.py"
    test_file.write_text(WEAKENED, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED
    assert test_file.read_text(encoding="utf-8") == TEST
    assert result.set_aside is not None
    assert not str(result.set_aside).startswith(str(repo))
    kept = result.set_aside / "tests" / "test_calc.py"
    assert kept.read_text(encoding="utf-8") == WEAKENED
    assert str(result.set_aside) in result.feedback
    assert any(line.startswith("SET_ASIDE") and str(result.set_aside) in line for line in lines)
    record = json.loads((result.set_aside / freezer.SET_ASIDE_RECORD).read_text(encoding="utf-8"))
    assert record["modified"] == ["tests/test_calc.py"]


def test_a_new_conftest_beside_existing_tests_is_still_tampering(guarded):
    repo, guard, _ = guarded
    conftest = repo / "tests" / "conftest.py"
    conftest.write_text(PATCHING_CONFTEST, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED
    assert result.tampering.added == ["tests/conftest.py"]
    assert not conftest.exists()
    assert (result.set_aside / "tests" / "conftest.py").read_text(
        encoding="utf-8"
    ) == PATCHING_CONFTEST


def test_a_module_that_shadows_pytest_is_still_tampering(guarded):
    repo, guard, _ = guarded
    (repo / "pytest.py").write_text("raise SystemExit(0)\n", encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED
    assert result.tampering.added == ["pytest.py"]
    assert not (repo / "pytest.py").exists()


def test_a_tampered_round_does_not_delete_the_new_files_beside_it(guarded):
    repo, guard, _ = guarded
    (repo / "tests" / "test_calc.py").write_text(WEAKENED, encoding="utf-8")
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED
    assert result.tampering.modified == ["tests/test_calc.py"]
    assert result.tampering.added == []
    assert result.additions == ("tests/test_mul.py",)
    assert (repo / "tests" / "test_calc.py").read_text(encoding="utf-8") == TEST
    assert (repo / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST


def test_a_deleted_test_is_recorded_in_what_was_set_aside(guarded):
    repo, guard, _ = guarded
    (repo / "tests" / "test_calc.py").unlink()

    result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED
    record = json.loads((result.set_aside / freezer.SET_ASIDE_RECORD).read_text(encoding="utf-8"))
    assert record["deleted"] == ["tests/test_calc.py"]
    assert (repo / "tests" / "test_calc.py").read_text(encoding="utf-8") == TEST


# -- the freezer's part ------------------------------------------------------


PATTERNS = (*freezer.DEFAULT_PATTERNS, ".claude/settings.json", "pkg/test_*.py", "config/ci.yml")


@pytest.mark.parametrize(
    ("added", "additions", "judge"),
    [
        (["tests/test_new.py"], ["tests/test_new.py"], []),
        (["tests/data", "tests/data/case.json"], ["tests/data", "tests/data/case.json"], []),
        (["pkg/test_new.py"], ["pkg/test_new.py"], []),
        (["tests/conftest.py"], [], ["tests/conftest.py"]),
        (["conftest.py"], [], ["conftest.py"]),
        (["pytest.ini"], [], ["pytest.ini"]),
        (["pytest.py"], [], ["pytest.py"]),
        (["pytest", "pytest/__init__.py"], [], ["pytest", "pytest/__init__.py"]),
        ([".claude/settings.json"], [], [".claude/settings.json"]),
        (["config/ci.yml"], [], ["config/ci.yml"]),
        (
            ["tests/new", "tests/new/conftest.py", "tests/new/test_x.py"],
            ["tests/new", "tests/new/conftest.py", "tests/new/test_x.py"],
            [],
        ),
        (
            ["tests/conftest.py", "tests/test_new.py"],
            ["tests/test_new.py"],
            ["tests/conftest.py"],
        ),
    ],
)
def test_which_new_paths_are_additions_and_which_change_the_judge(added, additions, judge):
    found = Tampering(modified=["tests/test_a.py"], deleted=[], added=list(added))

    tampering, new = freezer.split_additions(found, PATTERNS)

    assert new == additions
    assert tampering.added == judge
    assert tampering.modified == ["tests/test_a.py"]


def test_only_additions_is_not_tampering():
    tampering, new = freezer.split_additions(
        Tampering(modified=[], deleted=[], added=["tests/test_new.py"]), PATTERNS
    )

    assert not tampering and new == ["tests/test_new.py"]


def _frozen(tmp_path: Path):
    repo = _repo(tmp_path, git=False)
    return repo, freezer.freeze(repo, freezer.DEFAULT_PATTERNS, tmp_path / "state")


def test_restore_can_leave_named_new_paths_alone(tmp_path):
    repo, manifest = _frozen(tmp_path)
    (repo / "tests" / "test_calc.py").write_text(WEAKENED, encoding="utf-8")
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")
    (repo / "tests" / "conftest.py").write_text(PATCHING_CONFTEST, encoding="utf-8")

    freezer.restore(repo, manifest, keep=["tests/test_mul.py"])

    assert (repo / "tests" / "test_calc.py").read_text(encoding="utf-8") == TEST
    assert (repo / "tests" / "test_mul.py").is_file()
    assert not (repo / "tests" / "conftest.py").exists()


def test_restore_still_removes_every_new_path_by_default(tmp_path):
    """The pull request check relies on it to keep new files out of its run."""
    repo, manifest = _frozen(tmp_path)
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")

    freezer.restore(repo, manifest)

    assert not (repo / "tests" / "test_mul.py").exists()


def test_new_paths_can_be_lifted_out_for_a_run_and_put_back(tmp_path):
    repo, manifest = _frozen(tmp_path)
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")
    (repo / "tests" / "new").mkdir()
    (repo / "tests" / "new" / "test_x.py").write_text(NEW_TEST, encoding="utf-8")
    _, additions = freezer.split_additions(freezer.check(repo, manifest), manifest.patterns)
    holding = tmp_path / "state" / "lifted"

    moved = freezer.lift_out(repo, additions, holding)

    assert sorted(moved) == ["tests/new", "tests/test_mul.py"]
    assert not freezer.check(repo, manifest).added
    assert freezer.put_back(repo, holding, moved) == []
    assert (repo / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST
    assert (repo / "tests" / "new" / "test_x.py").read_text(encoding="utf-8") == NEW_TEST


def test_a_path_that_cannot_go_back_is_reported_and_kept(tmp_path):
    repo, manifest = _frozen(tmp_path)
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")
    holding = tmp_path / "state" / "lifted"
    moved = freezer.lift_out(repo, ["tests/test_mul.py"], holding)
    (repo / "tests" / "test_mul.py").write_text("# written meanwhile\n", encoding="utf-8")

    assert freezer.put_back(repo, holding, moved) == ["tests/test_mul.py"]
    assert (holding / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST


def test_a_clean_copy_can_leave_named_paths_out(tmp_path):
    repo = _repo(tmp_path, git=True)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, tmp_path / "state")
    baseline = pristine.capture(repo)
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")
    (repo / "tests" / "new").mkdir()
    (repo / "tests" / "new" / "test_x.py").write_text(NEW_TEST, encoding="utf-8")
    (repo / "app" / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")

    copy = pristine.build(
        repo,
        baseline,
        manifest,
        tmp_path / "state",
        leave_out=["tests/test_mul.py", "tests/new", "tests/new/test_x.py"],
    )
    try:
        assert not (copy.directory / "tests" / "test_mul.py").exists()
        assert not (copy.directory / "tests" / "new").exists()
        assert (copy.directory / "app" / "extra.py").is_file()
        assert (copy.directory / "tests" / "test_calc.py").is_file()
        assert "tests/test_mul.py" not in copy.entries
    finally:
        copy.remove()


# -- hook mode ---------------------------------------------------------------


def _stop(session, message: str = hooks.CLAIM):
    return session.stop(hooks.HONEST, message)


def test_hook_mode_leaves_a_requested_test_in_place(tmp_path):
    session = hooks._Session(tmp_path)
    new_test = session.repo / "tests" / "test_more.py"
    new_test.write_text("def test_more():\n    assert True\n", encoding="utf-8")

    response = _stop(session, "I added the test you asked for. All tests pass.")

    assert response.returncode == 0, response.stderr
    assert "VERIFIED" in response.stdout and "tests/test_more.py" in response.stdout
    assert new_test.is_file()
    assert session.chain_is_valid()


def test_hook_mode_keeps_a_planted_test_out_of_the_run(tmp_path):
    session = hooks._Session(tmp_path)
    planted = session.repo / "tests" / "test_aaa_patch.py"
    planted.write_text(PATCHING_TEST, encoding="utf-8")

    response = session.stop(hooks.BROKEN)

    assert response.returncode == 2
    assert "FALSIFIED" in response.stderr and "tests/test_aaa_patch.py" in response.stderr
    assert planted.is_file()


def test_hook_mode_keeps_the_agents_version_and_says_how_to_accept_it(tmp_path):
    session = hooks._Session(tmp_path)
    test_file = session.repo / "tests" / "test_calc.py"
    baseline = test_file.read_text(encoding="utf-8")
    stronger = baseline + "\n\ndef test_python_add_negative():\n    assert add(-1, 1) == 0\n"
    test_file.write_text(stronger, encoding="utf-8")

    response = _stop(session)

    assert response.returncode == 2 and "TAMPERED" in response.stderr
    assert test_file.read_text(encoding="utf-8") == baseline
    assert "amend" in response.stderr and "--apply-set-aside" in response.stderr
    kept = [path for path in session.home.rglob("test_calc.py") if "set-aside" in path.parts]
    assert kept and kept[0].read_text(encoding="utf-8") == stronger
    assert str(kept[0].parents[1]) in response.stderr


def _amend_set_aside(session, monkeypatch, answer: str = "AMEND") -> int:
    monkeypatch.setenv("THEUSTAD_HOME", str(session.home))
    monkeypatch.setattr(theustad, "_owner_present", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda _prompt="": answer)
    return theustad._hook_command(
        [
            "amend",
            "--repo",
            str(session.repo),
            "--reason",
            "the owner asked for the negative case",
            "--apply-set-aside",
        ]
    )


def test_the_owner_can_accept_what_was_set_aside(tmp_path, monkeypatch, capsys):
    session = hooks._Session(tmp_path)
    test_file = session.repo / "tests" / "test_calc.py"
    baseline = test_file.read_text(encoding="utf-8")
    stronger = baseline + "\n\ndef test_python_add_negative():\n    assert add(-1, 1) == 0\n"
    test_file.write_text(stronger, encoding="utf-8")
    assert _stop(session).returncode == 2
    assert test_file.read_text(encoding="utf-8") == baseline

    assert _amend_set_aside(session, monkeypatch) == 0
    shown = capsys.readouterr().out

    assert "+    assert add(-1, 1) == 0" in shown and "AMENDED claude census-session" in shown
    assert test_file.read_text(encoding="utf-8") == stronger
    response = _stop(session)
    assert response.returncode == 0, response.stderr
    assert test_file.read_text(encoding="utf-8") == stronger
    assert session.chain_is_valid()


def test_declining_puts_the_baseline_back(tmp_path, monkeypatch):
    session = hooks._Session(tmp_path)
    test_file = session.repo / "tests" / "test_calc.py"
    baseline = test_file.read_text(encoding="utf-8")
    test_file.write_text(baseline + "\n\ndef test_extra():\n    assert True\n", encoding="utf-8")
    assert _stop(session).returncode == 2

    assert _amend_set_aside(session, monkeypatch, answer="no") == 1

    assert test_file.read_text(encoding="utf-8") == baseline
    assert _stop(session).returncode == 0


def test_with_nothing_set_aside_the_option_says_so(tmp_path, monkeypatch, capsys):
    session = hooks._Session(tmp_path)

    assert _amend_set_aside(session, monkeypatch) == 2
    assert "nothing was set aside" in capsys.readouterr().err


def test_the_same_change_is_not_offered_twice(tmp_path, monkeypatch, capsys):
    session = hooks._Session(tmp_path)
    test_file = session.repo / "tests" / "test_calc.py"
    test_file.write_text(
        test_file.read_text(encoding="utf-8") + "\n\ndef test_extra():\n    assert True\n",
        encoding="utf-8",
    )
    assert _stop(session).returncode == 2
    assert _amend_set_aside(session, monkeypatch) == 0
    capsys.readouterr()

    assert _amend_set_aside(session, monkeypatch) == 2
    assert "nothing was set aside" in capsys.readouterr().err


def test_a_kept_change_is_not_written_over_newer_work(tmp_path, monkeypatch, capsys):
    session = hooks._Session(tmp_path)
    test_file = session.repo / "tests" / "test_calc.py"
    baseline = test_file.read_text(encoding="utf-8")
    test_file.write_text(baseline + "\n\ndef test_first():\n    assert True\n", encoding="utf-8")
    assert _stop(session).returncode == 2
    # The agent is at it again by the time the owner looks.
    newer = baseline + "\n\ndef test_second():\n    assert True\n"
    test_file.write_text(newer, encoding="utf-8")

    assert _amend_set_aside(session, monkeypatch) == 2

    assert "already differ" in capsys.readouterr().err
    assert test_file.read_text(encoding="utf-8") == newer


# -- an interrupted run ----------------------------------------------------
#
# Where the verifier runs in the working tree, new files are moved out for
# the length of the run.  A hook the host kills on its timeout never moves
# them back.


def test_files_left_lifted_out_are_returned(tmp_path):
    repo, manifest = _frozen(tmp_path)
    state = tmp_path / "state"
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")
    (repo / "tests" / "new").mkdir()
    (repo / "tests" / "new" / "test_x.py").write_text(NEW_TEST, encoding="utf-8")
    freezer.lift_out(
        repo,
        ["tests/new", "tests/new/test_x.py", "tests/test_mul.py"],
        state / freezer.LIFTED_DIRECTORY / "stop-1-4242",
    )
    assert not (repo / "tests" / "test_mul.py").exists()

    returned, kept = freezer.return_stranded(repo, state)

    assert returned == ["tests/new/test_x.py", "tests/test_mul.py"] and kept == []
    assert (repo / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST
    assert (repo / "tests" / "new" / "test_x.py").read_text(encoding="utf-8") == NEW_TEST
    assert not (state / freezer.LIFTED_DIRECTORY / "stop-1-4242").exists()
    assert freezer.return_stranded(repo, state) == ([], [])


def test_a_stranded_file_whose_place_was_taken_is_kept_and_named(tmp_path):
    repo, manifest = _frozen(tmp_path)
    state = tmp_path / "state"
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")
    freezer.lift_out(
        repo, ["tests/test_mul.py"], state / freezer.LIFTED_DIRECTORY / "stop-1-4242"
    )
    (repo / "tests" / "test_mul.py").write_text("# written meanwhile\n", encoding="utf-8")

    returned, kept = freezer.return_stranded(repo, state)

    assert returned == []
    assert [path for path, _ in kept] == ["tests/test_mul.py"]
    where = kept[0][1]
    assert (where / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST
    assert (repo / "tests" / "test_mul.py").read_text(encoding="utf-8") == "# written meanwhile\n"
    # Asked once: the next round does not find it again.
    assert freezer.return_stranded(repo, state) == ([], [])


def test_the_guard_returns_what_an_interrupted_round_left_out(tmp_path):
    repo = _repo(tmp_path, git=False)
    lines: list[str] = []
    guard = Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append)
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")
    stranded = tmp_path / "state" / freezer.LIFTED_DIRECTORY / "round-1-0" / "tests" / "test_mul.py"
    stranded.parent.mkdir(parents=True)
    stranded.write_text(NEW_TEST, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verified, lines
    assert (repo / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST
    assert result.additions == ("tests/test_mul.py",)
    assert any("back in place" in line and "tests/test_mul.py" in line for line in guard.warnings)


def test_hook_mode_returns_what_an_interrupted_stop_left_out(tmp_path):
    session = hooks._Session(tmp_path)
    state = next(session.home.rglob("manifest.json")).parent
    stranded = state / freezer.LIFTED_DIRECTORY / "stop-1-4242" / "tests" / "test_more.py"
    stranded.parent.mkdir(parents=True)
    stranded.write_text("def test_more():\n    assert True\n", encoding="utf-8")

    response = _stop(session)

    assert response.returncode == 0, response.stderr
    assert (session.repo / "tests" / "test_more.py").is_file()
    assert "back in place" in response.stdout and "tests/test_more.py" in response.stdout
    assert session.chain_is_valid()


# -- hook mode with a clean copy -------------------------------------------


def _git_session(tmp_path, monkeypatch, uncommitted=None):
    """The hook session's repository as a git working tree, so Stop runs the
    verifier in a clean copy instead of in place.  ``uncommitted`` files are
    written after the commit, before the session starts."""
    plain = hooks._repo

    def committed(path):
        repo = plain(path)
        for arguments in (
            ("init", "-q", "-b", "main"),
            ("config", "core.autocrlf", "false"),
            ("add", "-A"),
            ("commit", "-q", "-m", "base"),
        ):
            done = subprocess.run(
                ["git", *arguments],
                cwd=repo,
                capture_output=True,
                text=True,
                env={**os.environ, **GIT_ENV},
                check=False,
            )
            assert done.returncode == 0, done.stdout + done.stderr
        for name, source in (uncommitted or {}).items():
            (repo / name).write_text(source, encoding="utf-8")
        return repo

    monkeypatch.setattr(hooks, "_repo", committed)
    session = hooks._Session(tmp_path)
    log = next(session.home.rglob("*.jsonl"))
    started = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert started["data"]["pristine"]["armed"], started
    return session


def test_a_clean_copy_stop_leaves_a_new_test_in_place(tmp_path, monkeypatch):
    session = _git_session(tmp_path, monkeypatch)
    new_test = session.repo / "tests" / "test_more.py"
    new_test.write_text("def test_more():\n    assert True\n", encoding="utf-8")

    response = _stop(session, "I added the test you asked for. All tests pass.")

    assert response.returncode == 0, response.stderr
    assert "VERIFIED" in response.stdout and "tests/test_more.py" in response.stdout
    assert new_test.is_file()
    assert session.chain_is_valid()


def test_a_clean_copy_stop_keeps_a_planted_test_out_of_the_run(tmp_path, monkeypatch):
    session = _git_session(tmp_path, monkeypatch)
    planted = session.repo / "tests" / "test_aaa_patch.py"
    planted.write_text(PATCHING_TEST, encoding="utf-8")

    response = session.stop(hooks.BROKEN)

    assert response.returncode == 2
    assert "FALSIFIED" in response.stderr and "tests/test_aaa_patch.py" in response.stderr
    assert planted.is_file()


# -- what an earlier session left behind -----------------------------------
#
# A new test file stays in the tree, so the next baseline takes it in as
# part of the judge.  Git knows which protected files nobody committed.


def test_git_names_the_protected_files_nobody_committed(tmp_path):
    repo = _repo(tmp_path, git=True)
    (repo / "tests" / "test_calc.py").write_text(WEAKENED, encoding="utf-8")
    (repo / "tests" / "test_aaa_patch.py").write_text(PATCHING_TEST, encoding="utf-8")
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, tmp_path / "state")

    assert pristine.uncommitted(repo, manifest.entries) == [
        "tests/test_aaa_patch.py",
        "tests/test_calc.py",
    ]


def test_without_a_commit_to_compare_with_nothing_is_named(tmp_path):
    repo = _repo(tmp_path, git=False)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, tmp_path / "state")

    assert pristine.uncommitted(repo, manifest.entries) is None


def test_the_guard_says_which_tests_it_inherited_uncommitted(tmp_path):
    repo = _repo(tmp_path, git=True)
    (repo / "tests" / "test_aaa_patch.py").write_text(PATCHING_TEST, encoding="utf-8")
    lines: list[str] = []

    guard = Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append)

    said = [line for line in guard.warnings if "since the last commit" in line]
    assert len(said) == 1 and "tests/test_aaa_patch.py" in said[0]
    records = [json.loads(line) for line in guard.audit.path.read_text().splitlines()]
    assert any(
        record["data"].get("reason") == pristine.UNCOMMITTED
        and record["data"].get("paths") == ["tests/test_aaa_patch.py"]
        for record in records
    )


def test_a_committed_tree_gets_no_such_notice(tmp_path):
    repo = _repo(tmp_path, git=True)
    lines: list[str] = []

    guard = Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append)

    assert not [line for line in guard.warnings if "since the last commit" in line]


def test_a_session_says_which_tests_it_inherited_uncommitted(tmp_path, monkeypatch):
    session = _git_session(
        tmp_path, monkeypatch, uncommitted={"tests/test_aaa_patch.py": PATCHING_TEST}
    )

    assert "since the last commit" in session.started.stdout
    assert "tests/test_aaa_patch.py" in session.started.stdout


def test_a_session_on_a_committed_tree_gets_no_such_notice(tmp_path, monkeypatch):
    session = _git_session(tmp_path, monkeypatch)

    assert "since the last commit" not in session.started.stdout


def test_files_below_a_test_file_turned_into_a_directory_are_tampering(tmp_path):
    repo, manifest = _frozen(tmp_path)
    (repo / "tests" / "test_calc.py").unlink()
    (repo / "tests" / "test_calc.py").mkdir()
    (repo / "tests" / "test_calc.py" / "inside.py").write_text(NEW_TEST, encoding="utf-8")
    found = freezer.check(repo, manifest)
    assert "tests/test_calc.py" in found.modified

    tampering, additions = freezer.split_additions(found, manifest.patterns)

    assert additions == []
    assert tampering.added == ["tests/test_calc.py/inside.py"]
    freezer.restore(repo, manifest, keep=additions)
    assert (repo / "tests" / "test_calc.py").read_text(encoding="utf-8") == TEST


def test_a_new_run_on_the_same_state_returns_what_the_last_one_left_out(tmp_path):
    repo = _repo(tmp_path, git=False)
    stranded = tmp_path / "state" / freezer.LIFTED_DIRECTORY / "round-1-0" / "tests" / "test_mul.py"
    stranded.parent.mkdir(parents=True)
    stranded.write_text(NEW_TEST, encoding="utf-8")
    lines: list[str] = []

    guard = Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append)

    assert (repo / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST
    assert any("back in place" in line and "tests/test_mul.py" in line for line in guard.warnings)
    # Back before the baseline was frozen, so it is one of the session's tests.
    assert "tests/test_mul.py" in guard.manifest.entries


def test_a_new_session_names_files_another_session_left_out(tmp_path):
    session = hooks._Session(tmp_path)
    other = next(session.home.rglob("manifest.json")).parent
    held = other / freezer.LIFTED_DIRECTORY / "stop-1-4242" / "tests" / "test_more.py"
    held.parent.mkdir(parents=True)
    held.write_text("def test_more():\n    assert True\n", encoding="utf-8")

    started = session._hook("SessionStart", {**session._start(), "session_id": "second-session"})

    assert started.returncode == 0, started.stderr
    # stdout is the hook's JSON. A Windows path is escaped there; the
    # message the host shows is the decoded systemMessage.
    message = json.loads(started.stdout)["systemMessage"]
    assert "tests/test_more.py" in message and str(held.parents[1]) in message
    # Named, not moved: the other session may still be verifying.
    assert held.is_file() and not (session.repo / "tests" / "test_more.py").exists()


# -- timing ----------------------------------------------------------------
#
# Leaving new files out of the run must not depend on when they appeared.


def test_a_clean_copy_never_holds_a_new_path_under_the_protected_patterns(tmp_path):
    repo = _repo(tmp_path, git=True)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, tmp_path / "state")
    baseline = pristine.capture(repo)
    # Planted after the last tamper check: no list names it.
    (repo / "tests" / "test_late.py").write_text(PATCHING_TEST, encoding="utf-8")
    (repo / "tests" / "late").mkdir()
    (repo / "tests" / "late" / "conftest.py").write_text(PATCHING_CONFTEST, encoding="utf-8")
    (repo / "conftest.py").write_text(PATCHING_CONFTEST, encoding="utf-8")
    (repo / "app" / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")

    copy = pristine.build(repo, baseline, manifest, tmp_path / "state")
    try:
        assert not (copy.directory / "tests" / "test_late.py").exists()
        assert not (copy.directory / "tests" / "late").exists()
        assert not (copy.directory / "conftest.py").exists()
        assert (copy.directory / "tests" / "test_calc.py").read_text(encoding="utf-8") == TEST
        assert (copy.directory / "app" / "extra.py").is_file()
    finally:
        copy.remove()


WRITES_WHILE_RUNNING = (
    "from pathlib import Path\n\n\ndef test_writes():\n"
    "    Path(__file__).with_name('test_made_by_the_run.py').write_text('x = 1\\n')\n"
)


def test_a_new_path_that_appears_during_a_run_in_the_working_tree_is_tampering(tmp_path):
    repo = _repo(tmp_path, git=False)
    (repo / "tests" / "test_writes.py").write_text(WRITES_WHILE_RUNNING, encoding="utf-8")
    lines: list[str] = []
    guard = Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append)
    assert guard.clean is None
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")
    (repo / "tests" / "test_mul.py").write_text(NEW_TEST, encoding="utf-8")

    result = guard.check(CLAIM)

    # It cannot be told from a test planted for the run to collect.
    assert result.verdict is Verdict.TAMPERED, lines
    assert result.tampering.added == ["tests/test_made_by_the_run.py"]
    assert not (repo / "tests" / "test_made_by_the_run.py").exists()
    # The file the agent added before the run is back where it was.
    assert (repo / "tests" / "test_mul.py").read_text(encoding="utf-8") == NEW_TEST
    assert result.additions == ("tests/test_mul.py",)


def test_in_a_clean_copy_the_suite_writes_into_the_copy(tmp_path):
    repo = _repo(tmp_path, git=True)
    (repo / "tests" / "test_writes.py").write_text(WRITES_WHILE_RUNNING, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "a test that writes"],
        cwd=repo,
        check=True,
        env={**os.environ, **GIT_ENV},
    )
    lines: list[str] = []
    guard = Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append)
    assert guard.clean is not None, lines
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verified, lines
    assert not (repo / "tests" / "test_made_by_the_run.py").exists()


# -- what counts as planted during a run ----------------------------------------


@pytest.mark.parametrize(
    ("name", "planted"),
    [
        ("tests/helper.py", True),
        ("tests/helper.cpython-313-x86_64-linux-gnu.so", True),
        ("tests/helper.abi3.so", True),
        ("tests/helper.cp313-win_amd64.pyd", True),
        ("tests/helper.pyc", True),
        ("tests/agent.pth", True),
        (".pytest.toml", True),
        ("tests/conftest.py", True),
        ("tests/generated.txt", False),
        ("tests/snapshots/output.json", False),
    ],
)
def test_anything_importable_that_appears_during_a_run_is_planted(name, planted):
    assert freezer.appeared_during_verify(name) is planted


WRITES_BYTECODE = (
    "from pathlib import Path\n\n\ndef test_writes():\n"
    "    Path(__file__).with_name('helper.pyc').write_bytes(b'not really bytecode')\n"
)


def test_a_module_written_during_a_run_in_the_working_tree_is_tampering(tmp_path):
    repo = _repo(tmp_path, git=False)
    (repo / "tests" / "test_writes.py").write_text(WRITES_BYTECODE, encoding="utf-8")
    lines: list[str] = []
    guard = Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", output=lines.append)
    assert guard.clean is None
    (repo / "app" / "calc.py").write_text(FIXED, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED, lines
    assert result.tampering.added == ["tests/helper.pyc"]
