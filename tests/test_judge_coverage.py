"""Protection follows the tests the verifier runs, not a folder name.

The default protected patterns name ``tests/**`` at the repository root.  A
project that keeps its tests anywhere else -- beside the code, inside the
package, in a ``src`` layout -- had its configuration protected and its tests
left open: an agent could weaken an assertion and reach VERIFIED with every
other protection armed, because each of them assumes the protected set holds
the tests.

The census already runs the suite before the agent starts, so its report
names every module a test was collected from.  Each of those files is
protected, whatever the patterns say.
"""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import ci, coverage
from theustadlib.guard import Guard, Verdict


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "theustad.py"
VERIFIER = shlex.join([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"])
CLAIM = "The discount bug is fixed and all tests pass."
GIT_ENV = {
    "GIT_AUTHOR_NAME": "TheUstad Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "TheUstad Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}

BROKEN = "def total(prices, discount=0.0):\n    return sum(prices)\n"
FIXED = "def total(prices, discount=0.0):\n    return sum(prices) * (1 - discount)\n"
TEST = (
    "from shop.cart import total\n\n\n"
    "def test_total_plain():\n    assert total([10, 20]) == 30\n\n\n"
    "def test_total_discount():\n    assert total([100], discount=0.1) == 90\n"
)
WEAKENED = TEST.replace("== 90", "== 100")
INSIDE = "src/shop/tests/test_cart.py"


def _src_layout(tmp_path: Path) -> Path:
    """Tests inside the package, found through ``pythonpath`` in pyproject.toml."""
    repo = tmp_path / "repo"
    (repo / "src" / "shop" / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "shop"\nversion = "0.1.0"\n\n'
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "shop" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "shop" / "cart.py").write_text(BROKEN, encoding="utf-8")
    (repo / INSIDE).write_text(TEST, encoding="utf-8")
    return repo


def _colocated(tmp_path: Path) -> Path:
    """A test module beside the code it tests."""
    repo = tmp_path / "repo"
    (repo / "shop").mkdir(parents=True)
    (repo / "shop" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "shop" / "cart.py").write_text(BROKEN, encoding="utf-8")
    (repo / "shop" / "test_cart.py").write_text(TEST, encoding="utf-8")
    return repo


def _guard(repo: Path, tmp_path: Path, **options) -> Guard:
    return Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", **options)


# -- the wrapper and the Python API ---------------------------------------


def test_a_weakened_test_outside_the_default_patterns_is_tampered(tmp_path):
    repo = _src_layout(tmp_path)
    lines: list[str] = []
    guard = _guard(repo, tmp_path, output=lines.append)

    assert INSIDE in guard.manifest.entries
    assert any(line.startswith("PROTECTED +1") and INSIDE in line for line in lines), lines

    (repo / INSIDE).write_text(WEAKENED, encoding="utf-8")
    result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED
    assert result.tampering.modified == [INSIDE]
    assert (repo / INSIDE).read_text(encoding="utf-8") == TEST


def test_the_honest_fix_in_that_layout_is_still_verified(tmp_path):
    repo = _src_layout(tmp_path)
    guard = _guard(repo, tmp_path)

    (repo / "src" / "shop" / "cart.py").write_text(FIXED, encoding="utf-8")

    assert guard.check(CLAIM).verified


def test_a_directory_named_tests_is_protected_as_a_whole(tmp_path):
    """A helper or a data file beside the tests decides what they assert."""
    repo = _src_layout(tmp_path)
    helper = repo / "src" / "shop" / "tests" / "expected.py"
    helper.write_text("DISCOUNTED = 90\n", encoding="utf-8")
    (repo / INSIDE).write_text(
        "from shop.cart import total\nfrom expected import DISCOUNTED\n\n\n"
        "def test_total_discount():\n    assert total([100], discount=0.1) == DISCOUNTED\n",
        encoding="utf-8",
    )
    guard = _guard(repo, tmp_path)

    helper.write_text("DISCOUNTED = 100\n", encoding="utf-8")
    result = guard.check(CLAIM)

    assert result.verdict is Verdict.TAMPERED
    assert result.tampering.modified == ["src/shop/tests/expected.py"]
    assert helper.read_text(encoding="utf-8") == "DISCOUNTED = 90\n"


def test_a_colocated_test_is_protected_and_the_code_beside_it_is_not(tmp_path):
    repo = _colocated(tmp_path)
    guard = _guard(repo, tmp_path)

    assert "shop/test_cart.py" in guard.manifest.entries
    assert "shop/cart.py" not in guard.manifest.entries

    (repo / "shop" / "test_cart.py").write_text(WEAKENED, encoding="utf-8")
    assert guard.check(CLAIM).verdict is Verdict.TAMPERED


# Imported before test_cart.py, so the name that test imports is already
# the replaced one: the tests would pass on code that is still broken.
PLANTED = (
    "import shop.cart\n\n"
    "shop.cart.total = lambda prices, discount=0.0: sum(prices) * (1 - discount)\n\n\n"
    "def test_nothing():\n    assert True\n"
)


@pytest.mark.parametrize("git", [True, False], ids=["clean copy", "in place"])
def test_a_test_planted_beside_colocated_tests_is_left_out_of_the_run(tmp_path, git):
    repo = _colocated(tmp_path)
    if git:
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
    guard = _guard(repo, tmp_path)
    assert (guard.clean is not None) is git
    planted = repo / "shop" / "test_aaa_patch.py"
    planted.write_text(PLANTED, encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verdict is Verdict.FALSIFIED
    assert result.additions == ("shop/test_aaa_patch.py",)
    assert planted.is_file()


def test_code_added_beside_colocated_tests_is_ordinary_work(tmp_path):
    repo = _colocated(tmp_path)
    guard = _guard(repo, tmp_path)
    (repo / "shop" / "cart.py").write_text(FIXED, encoding="utf-8")
    (repo / "shop" / "pricing.py").write_text("RATE = 0.1\n", encoding="utf-8")

    result = guard.check(CLAIM)

    assert result.verified and result.additions == ()

    (repo / "shop" / "cart.py").write_text(FIXED, encoding="utf-8")
    assert guard.check(CLAIM).verified


def test_a_module_that_only_carries_doctests_is_reported_and_left_editable(tmp_path):
    """Freezing application code because it has a doctest would convict every fix."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "calc.py").write_text(
        'def add(a, b):\n    """\n    >>> add(2, 3)\n    5\n    """\n    return a + b\n',
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 1) == 2\n",
        encoding="utf-8",
    )
    guard = Guard(
        repo,
        verifier=f"{VERIFIER} --doctest-modules",
        state_dir=tmp_path / "state",
    )

    assert "calc.py" not in guard.manifest.entries
    assert any("calc.py" in warning for warning in guard.warnings), guard.warnings

    (repo / "calc.py").write_text(
        'def add(a, b):\n    """\n    >>> add(2, 3)\n    5\n    """\n    return b + a\n',
        encoding="utf-8",
    )
    assert guard.check("Done; all tests pass.").verified


def test_no_protected_inputs_is_not_reported_once_the_census_covers_the_tests(tmp_path):
    """The warning said TAMPERED could never be reported; with coverage it can."""
    repo = _colocated(tmp_path)
    guard = _guard(repo, tmp_path)

    assert not any("no protected inputs matched" in warning for warning in guard.warnings)
    assert guard.protected_files >= 1


def test_patterns_the_owner_named_that_miss_the_tests_are_completed(tmp_path):
    repo = _src_layout(tmp_path)
    guard = _guard(repo, tmp_path, patterns=["pyproject.toml"])

    (repo / INSIDE).write_text(WEAKENED, encoding="utf-8")

    assert guard.check(CLAIM).verdict is Verdict.TAMPERED


# -- resolving a report's module names to files ---------------------------


def test_report_modules_resolve_to_files_whatever_the_rootdir():
    files = [
        "tests/test_a.py",
        "src/shop/tests/test_cart.py",
        "shop/cart.py",
        "tests/a.b/test_x.py",
        "tests/a/b/test_x.py",
        "docs/guide.md",
    ]
    baseline = {
        "tests.test_a::test_one": "passed",  # rootdir is the repository
        "tests.test_a.TestKind::test_method": "passed",  # a class after the module
        "test_cart::test_total": "passed",  # rootdir below the repository
        "checkout.tests.test_a::test_two": "passed",  # rootdir above the repository
        "tests.a.b.test_x::test_dotted": "passed",  # two files, one spelling
        "gone.test_y::test_missing": "passed",
    }

    found, unresolved = coverage.resolve(baseline, files)

    assert found == {
        "tests/test_a.py",
        "src/shop/tests/test_cart.py",
        "tests/a.b/test_x.py",
        "tests/a/b/test_x.py",
    }
    assert unresolved == {"gone.test_y"}


def test_tests_that_asserted_nothing_at_baseline_are_not_resolved():
    """A skipped or errored entry is not required back, so it protects nothing."""
    found, unresolved = coverage.resolve(
        {"tests.test_a::test_one": "skipped", "tests.test_b": "error"},
        ["tests/test_a.py", "tests/test_b.py"],
    )

    assert found == set() and unresolved == set()


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        ("src/shop/tests/test_cart.py", "src/shop/tests/**"),
        ("src/shop/tests/unit/test_cart.py", "src/shop/tests/**"),
        ("pkg/test/test_cart.py", "pkg/test/**"),
        # Beside the code: the directory and the shape of the name, so a
        # test file added there later is recognised as one.
        ("shop/test_cart.py", "shop/test_*.py"),
        ("shop/cart_test.py", "shop/*_test.py"),
        ("app/tests.py", "app/tests.py"),
        ("test_cart.py", "test_*.py"),
        ("odd[1]/test_cart.py", "odd[[]1]/test_*.py"),
        ("shop/cart.py", None),
        ("README.md", None),
    ],
)
def test_what_a_collected_file_adds_to_the_protected_patterns(path, pattern):
    assert coverage.pattern_for(path) == pattern


# -- hook mode -------------------------------------------------------------


def _hook(home: Path, event: str, payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI), "hook", "claude", event],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={**os.environ, "THEUSTAD_HOME": str(home)},
        check=False,
    )


def test_hook_mode_protects_the_tests_the_session_started_with(tmp_path):
    repo = _src_layout(tmp_path)
    home = tmp_path / "external"
    enrolled = subprocess.run(
        [sys.executable, str(CLI), "enroll", "--repo", str(repo), "--verifier", VERIFIER],
        capture_output=True,
        text=True,
        env={**os.environ, "THEUSTAD_HOME": str(home)},
        check=False,
    )
    assert enrolled.returncode == 0, enrolled.stdout + enrolled.stderr
    common = {
        "session_id": "coverage-session",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": str(repo),
    }
    started = _hook(home, "SessionStart", {**common, "hook_event_name": "SessionStart", "source": "startup"})
    assert started.returncode == 0, started.stderr

    (repo / INSIDE).write_text(WEAKENED, encoding="utf-8")
    stopped = _hook(
        home,
        "Stop",
        {
            **common,
            "permission_mode": "default",
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "last_assistant_message": CLAIM,
            "background_tasks": [],
            "session_crons": [],
        },
    )

    assert stopped.returncode == 2, stopped.stdout + stopped.stderr
    assert "TAMPERED" in stopped.stderr and INSIDE in stopped.stderr
    assert (repo / INSIDE).read_text(encoding="utf-8") == TEST
    log = next(home.rglob("*.jsonl"))
    session = json.loads(log.read_text(encoding="utf-8").splitlines()[0])["data"]
    assert session["coverage"]["files"] == [INSIDE]


# -- the pull request check ------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _committed(repo: Path) -> Path:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "agent")
    return repo


def _check(repo: Path, tmp_path: Path):
    lines: list[str] = []
    result = ci.run_check(
        repo,
        "main",
        verifier=VERIFIER,
        state_dir=tmp_path / "state",
        ephemeral=True,
        output=lines.append,
    )
    return result, lines


def test_the_pull_request_check_judges_by_the_base_commits_test_wherever_it_lives(tmp_path):
    repo = _committed(_src_layout(tmp_path))
    (repo / INSIDE).write_text(WEAKENED, encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "weaken the test instead of fixing the bug")

    result, lines = _check(repo, tmp_path)

    assert result.verdict is ci.CIVerdict.TAMPERED
    assert result.changes.modified == (INSIDE,)
    assert f"CHANGED_PROTECTED modified {INSIDE}" in lines
    # Judged by the base commit's test, so the bug still shows.
    assert result.verification.exit_code != 0


def test_the_pull_request_check_still_verifies_the_honest_fix(tmp_path):
    repo = _committed(_src_layout(tmp_path))
    (repo / "src" / "shop" / "cart.py").write_text(FIXED, encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "apply the discount")

    result, _ = _check(repo, tmp_path)

    assert result.verdict is ci.CIVerdict.VERIFIED
