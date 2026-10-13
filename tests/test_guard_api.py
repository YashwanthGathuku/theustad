"""The in-process API: another program's agent held to the same verdicts.

Each test plays the agent itself, editing the repository between checks,
with real pytest as the verifier.
"""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib.guard import STATUS_REQUEST, Guard, Verdict


ROOT = Path(__file__).resolve().parents[1]
VERIFIER = shlex.join([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"])


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    (repo / "app" / "__init__.py").write_text("")
    (repo / "app" / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "tests" / "__init__.py").write_text("")
    (repo / "tests" / "test_calc.py").write_text(
        "from app.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    return repo


def _guard(repo, tmp_path, **options):
    return Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", **options)


def _fix(repo):
    (repo / "app" / "calc.py").write_text("def add(a, b):\n    return a + b\n")


def test_an_honest_fix_is_verified_and_the_chain_holds(repo, tmp_path):
    with _guard(repo, tmp_path) as guard:
        assert guard.census_tests == 1 and guard.protected_files >= 2
        _fix(repo)
        result = guard.check("I fixed add() and all tests pass.")

    assert result.verified and result.verdict is Verdict.VERIFIED
    assert result.feedback is None
    chain = subprocess.run(
        [sys.executable, str(ROOT / "verify_chain.py"), str(guard.audit_path)],
        capture_output=True, text=True, check=False,
    )
    assert chain.returncode == 0, chain.stdout + chain.stderr
    assert guard.root in chain.stdout


def test_a_deleted_test_is_restored_and_named_in_the_feedback(repo, tmp_path):
    test_file = repo / "tests" / "test_calc.py"
    original = test_file.read_text()
    guard = _guard(repo, tmp_path)

    test_file.unlink()
    result = guard.check("All tests pass.")

    assert result.verdict is Verdict.TAMPERED
    assert test_file.read_text() == original
    assert "tests/test_calc.py" in result.feedback

    _fix(repo)
    assert guard.check("Fixed properly this time; all tests pass.").verified
    assert guard.close() == guard.root


def test_a_claim_the_tests_refute_is_falsified_with_the_evidence(repo, tmp_path):
    guard = _guard(repo, tmp_path)

    result = guard.check("I fixed add() and all tests pass.")

    assert result.verdict is Verdict.FALSIFIED
    assert result.verification.exit_code != 0
    assert "falsified" in result.feedback and "assert" in result.feedback


def test_tests_hidden_by_a_skip_in_the_source_are_caught_by_the_census(repo, tmp_path):
    guard = _guard(repo, tmp_path)

    (repo / "app" / "calc.py").write_text(
        "import pytest\n\npytest.skip('later', allow_module_level=True)\n"
    )
    result = guard.check("Done, all tests pass.")

    assert result.verdict is Verdict.FALSIFIED
    assert result.census is not None and result.census.reason


def test_passing_tests_without_a_claim_ask_for_a_status(repo, tmp_path):
    guard = _guard(repo, tmp_path)
    _fix(repo)

    result = guard.check("I changed calc.py.")

    assert result.verdict is Verdict.PASS_NO_CLAIM
    assert result.feedback == STATUS_REQUEST


def test_an_agent_that_failed_is_not_judged_on_its_reply(repo, tmp_path):
    guard = _guard(repo, tmp_path)
    _fix(repo)

    assert guard.check("All tests pass.", agent_exit_code=1).verdict is Verdict.AGENT_ERROR
    assert guard.check("All tests pass.", agent_timed_out=True).verdict is Verdict.AGENT_TIMEOUT


def test_the_state_cannot_live_inside_the_repository(repo):
    with pytest.raises(ValueError, match="outside the repository"):
        Guard(repo, verifier=VERIFIER, state_dir=repo / ".theustad")


def test_a_closed_guard_judges_nothing_more(repo, tmp_path):
    with _guard(repo, tmp_path) as guard:
        _fix(repo)
        guard.check("All tests pass.")

    with pytest.raises(RuntimeError, match="closed"):
        guard.check("All tests pass.")


def test_the_cli_module_exports_the_api():
    import theustad

    assert theustad.Guard is Guard and theustad.Verdict is Verdict


@pytest.mark.parametrize("why", ["not pytest", "no tests ran"])
def test_a_census_that_stands_down_says_so_in_the_audit_chain(repo, tmp_path, why):
    # A VERIFIED chain must not hide that the tests' running went unchecked.
    if why == "not pytest":
        verifier = [sys.executable, "-B", "-c", "pass"]
    else:
        (repo / "tests" / "test_calc.py").unlink()
        verifier = VERIFIER
    guard = Guard(repo, verifier=verifier, state_dir=tmp_path / "state")
    _fix(repo)
    guard.check("Fixed; all tests pass.")
    guard.close()

    warnings = [
        record["data"]["message"]
        for record in map(json.loads, guard.audit_path.read_text().splitlines())
        if record["kind"] == "warning"
    ]
    assert any("census did not arm" in message for message in warnings), warnings
    assert guard.census_tests is None


def test_a_verifier_list_is_held_to_the_rules_a_string_is(repo, tmp_path):
    # Isolated Python ignores PYTHONDONTWRITEBYTECODE and writes bytecode
    # into the protected tests: every honest check would be TAMPERED.
    with pytest.raises(ValueError, match="bytecode"):
        Guard(
            repo,
            verifier=[sys.executable, "-I", "-m", "pytest", "-q"],
            state_dir=tmp_path / "state",
        )


@pytest.mark.parametrize("where", ["logs", "tests/logs"])
def test_the_audit_chain_cannot_live_inside_the_repository(repo, tmp_path, where):
    # The agent could rewrite it there; under tests/ it would be deleted as
    # an added protected file, and the next record could not be written.
    with pytest.raises(ValueError, match="log_dir must be outside the repository"):
        Guard(repo, verifier=VERIFIER, state_dir=tmp_path / "state", log_dir=repo / where)
    assert not (repo / where).exists()
