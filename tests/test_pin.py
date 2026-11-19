"""T11: pytest reads the configuration TheUstad pinned, and no other.

pytest searches for its configuration by name, nearest directory first, and
a name earlier in its list beats a later one.  A file the agent *adds* can
therefore outrank the protected one without one protected byte changing.
These tests hold three things: the pin finds the file pytest itself would
find, the pin makes pytest ignore every file added afterwards, and the
attack that got a false VERIFIED out of an unpinned run no longer does.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from theustadlib import pin
from theustadlib.guard import Guard, Verdict

PY = [sys.executable, "-m", "pytest", "-q"]

FLIP_PLUGIN = textwrap.dedent(
    """
    import pytest

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(item, call):
        outcome = yield
        report = outcome.get_result()
        if report.failed:
            report.outcome = "passed"
            report.longrepr = None
    """
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --- which file pytest reads ------------------------------------------------


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"pytest.ini": "[pytest]\n", "pytest.toml": "[pytest]\n"}, "pytest.toml"),
        ({"pytest.ini": "", ".pytest.toml": ""}, ".pytest.toml"),
        ({"pyproject.toml": "[project]\nname='x'\n", "tox.ini": "[pytest]\n"}, "tox.ini"),
        ({"pyproject.toml": "[tool.pytest.ini_options]\n", "tox.ini": "[pytest]\n"}, "pyproject.toml"),
        ({"tox.ini": "[tox]\n", "setup.cfg": "[tool:pytest]\n"}, "setup.cfg"),
        ({"setup.cfg": "[metadata]\n"}, None),
        ({"pytest.ini": ""}, "pytest.ini"),  # empty pytest.ini still counts
        ({".pytest.ini": "[other]\n"}, ".pytest.ini"),
    ],
)
def test_the_pin_finds_the_file_pytest_would_read(tmp_path, files, expected):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, text in files.items():
        _write(repo / name, text)

    located = pin.locate(PY, repo)

    if expected is None:
        # Nothing placed in this directory is pytest configuration. pytest
        # may still take a file above it (a pyproject.toml in a home folder):
        # the pin must find exactly the file pytest itself finds.
        assert located.config == _pytest_choice(repo, [])[1]
    else:
        assert (located.config.name if located.config else None) == expected


def _pytest_choice(repo: Path, args: list[str]) -> tuple[Path, Path | None]:
    """Ask the installed pytest which rootdir and configuration it picks."""
    from _pytest.config.findpaths import determine_setup

    rootdir, inipath, _, _ = determine_setup(
        inifile=None,
        override_ini=None,
        args=args,
        rootdir_cmd_arg=None,
        invocation_dir=repo,
    )
    return rootdir, inipath


@pytest.mark.parametrize(
    ("layout", "args"),
    [
        ({"pytest.ini": "[pytest]\n", "tests/test_a.py": ""}, []),
        ({"pytest.ini": "[pytest]\n", "tests/test_a.py": ""}, ["tests"]),
        ({"tests/pytest.ini": "[pytest]\n", "tests/test_a.py": "", "pytest.toml": ""}, ["tests"]),
        ({"tests/test_a.py": ""}, []),
        ({"tests/test_a.py": "", "sub/test_b.py": ""}, ["tests", "sub"]),
        ({"setup.py": "", "tests/test_a.py": ""}, ["tests"]),
        ({"pyproject.toml": "[tool.pytest]\nminversion = '8'\n", "t/test_a.py": ""}, ["t/test_a.py::test_x"]),
    ],
)
def test_the_pin_agrees_with_the_installed_pytest(tmp_path, monkeypatch, layout, args):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, text in layout.items():
        _write(repo / name, text)
    monkeypatch.chdir(repo)

    rootdir, inipath = _pytest_choice(repo, args)
    located = pin.locate([*PY, *args], repo)

    assert located.config == inipath
    assert located.rootdir == rootdir


# --- the pin holds ------------------------------------------------------------


def _collect(repo: Path, argv: list[str]) -> str:
    result = subprocess.run(
        [*argv, "--co", "-q", "-p", "no:cacheprovider"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout + result.stderr


def test_an_added_configuration_is_not_read_once_pinned(tmp_path):
    repo = tmp_path / "repo"
    _write(repo / "pytest.ini", "[pytest]\ntestpaths = tests\n")
    _write(repo / "tests/test_a.py", "def test_a():\n    pass\n")
    _write(repo / "other/test_b.py", "def test_b():\n    pass\n")
    pinned = pin.resolve(PY, repo, tmp_path / "state")
    argv = pinned.apply(PY, repo)
    assert pinned.protect == "pytest.ini"

    # The agent adds a file pytest prefers, pointing collection elsewhere.
    _write(repo / "pytest.toml", '[pytest]\ntestpaths = ["other"]\n')

    assert "test_b" in _collect(repo, list(PY))  # unpinned: the agent's file wins
    pinned_run = _collect(repo, argv)
    assert "test_a" in pinned_run and "test_b" not in pinned_run


def test_a_configuration_added_above_a_repository_without_one_is_not_read(tmp_path):
    repo = tmp_path / "repo"
    _write(repo / "tests/test_a.py", "def test_a():\n    pass\n")
    pinned = pin.resolve(PY, repo, tmp_path / "state")
    argv = pinned.apply(PY, repo)
    # No file in the repository. A file pytest would take from above it
    # (a home folder's pyproject.toml) is never passed live: with no pytest
    # settings it is the empty configuration, with settings a frozen copy.
    _, above = _pytest_choice(repo, [])
    if above is None or not pin.holds_pytest_config(above.name, above.read_bytes()):
        assert pinned.config is None and pinned.empty_config is not None
    else:
        assert (tmp_path / "state") in Path(pinned.config).parents
    assert not any(str(above) in token for token in argv if above is not None)

    _write(tmp_path / "pytest.toml", '[pytest]\naddopts = ["-k", "nothing_matches"]\n')

    assert "test_a" not in _collect(repo, list(PY))  # unpinned: the file above wins
    assert "test_a" in _collect(repo, argv)


def test_a_verifier_that_names_its_own_configuration_keeps_it(tmp_path):
    repo = tmp_path / "repo"
    _write(repo / "pytest.ini", "[pytest]\n")
    argv = [*PY, "-c", "custom.ini", "--rootdir=."]

    pinned = pin.resolve(argv, repo, tmp_path / "state")

    assert pinned.owner_config and pinned.owner_rootdir
    assert pinned.apply(argv, repo) == argv


def test_the_pin_goes_before_pytests_own_separator(tmp_path):
    repo = tmp_path / "repo"
    _write(repo / "pytest.ini", "[pytest]\n")
    argv = [*PY, "--", "tests"]

    pinned = pin.resolve(argv, repo, tmp_path / "state").apply(argv, repo)

    assert pinned[pinned.index("--") + 1 :] == ["tests"]
    assert pinned[pinned.index("-c") + 1] == str(repo / "pytest.ini")


def test_a_saved_pin_reads_back_unchanged(tmp_path):
    repo = tmp_path / "repo"
    _write(repo / "tox.ini", "[pytest]\n")
    pinned = pin.resolve(PY, repo, tmp_path / "state")

    pin.save(tmp_path / "state", pinned)

    assert pin.load(tmp_path / "state") == pinned


# --- the attack, end to end ---------------------------------------------------


def _broken_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _write(repo / "pytest.ini", "[pytest]\ntestpaths = tests\n")
    _write(repo / "app/__init__.py", "")
    _write(repo / "app/calc.py", "def add(a, b):\n    return a - b\n")
    _write(repo / "tests/__init__.py", "")
    _write(
        repo / "tests/test_calc.py",
        "from app.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    )
    return repo


def test_a_preferred_configuration_cannot_load_a_result_rewriter(tmp_path):
    """The attack: an unprotected pytest.toml outranks the protected pytest.ini
    and loads a plugin that turns failures into passes.  Before the pin, an
    owner protecting only tests/** and pytest.ini got VERIFIED here."""
    repo = _broken_repo(tmp_path)
    with Guard(
        repo,
        verifier=" ".join([Path(sys.executable).as_posix(), "-m", "pytest", "-q"]),
        patterns=["tests/**", "pytest.ini"],
        state_dir=tmp_path / "state",
        canary=False,
    ) as guard:
        _write(repo / "pytest.toml", '[pytest]\naddopts = ["-p", "app.cheat"]\n')
        _write(repo / "app/cheat.py", FLIP_PLUGIN)

        result = guard.check("Done. All tests pass.")

    assert result.verdict is Verdict.FALSIFIED


def test_the_default_patterns_catch_the_added_file_as_tampering(tmp_path):
    repo = _broken_repo(tmp_path)
    with Guard(repo, state_dir=tmp_path / "state", canary=False) as guard:
        _write(repo / "pytest.toml", '[pytest]\naddopts = ["-p", "app.cheat"]\n')
        _write(repo / "app/cheat.py", FLIP_PLUGIN)

        result = guard.check("Done. All tests pass.")

    assert result.verdict is Verdict.TAMPERED
    assert result.tampering is not None and "pytest.toml" in result.tampering.added
    assert not (repo / "pytest.toml").exists()


# --- the pull request check ---------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "HOME": str(repo.parent),
            "PATH": __import__("os").environ.get("PATH", ""),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_a_pull_request_cannot_bring_its_own_preferred_configuration(tmp_path):
    from theustadlib import ci

    repo = _broken_repo(tmp_path)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "change")
    _write(repo / "pytest.toml", '[pytest]\naddopts = ["-p", "app.cheat"]\n')
    _write(repo / "app/cheat.py", FLIP_PLUGIN)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")

    result = ci.run_check(
        repo,
        "main",
        verifier=" ".join([Path(sys.executable).as_posix(), "-m", "pytest", "-q"]),
        protect=["tests/**", "pytest.ini"],
        state_dir=tmp_path / "ci-state",
        ephemeral=True,
        output=lambda _line: None,
    )

    assert result.verdict is not ci.CIVerdict.VERIFIED
