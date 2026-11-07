"""T12: the report the census reads came from the test run itself.

The census trusts the acceptance run's own report, and that report is
written by the process the agent's code runs in.  Code the tests import can
forge the report and exit before pytest writes one, or rewrite outcomes as
they are made.  The canaries are tests only TheUstad knows about, named from
a secret delivered through a pipe, that must fail.  These tests hold that a
forged or rewritten run is caught, that an honest run is not, and that the
canaries stand down out loud when they would change what the verifier runs.
"""

from __future__ import annotations

import os
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

from theustadlib import canary, census
from theustadlib.guard import Guard, Verdict
from theustadlib.verifier import VerificationResult

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import fake_codex  # noqa: E402  (the scripted demo's honest repair)

PYTEST_Q = f"{Path(sys.executable).as_posix()} -m pytest -q"

posix_only = pytest.mark.skipif(
    os.name != "posix", reason="the canary secret is passed through a POSIX pipe"
)

# Writes a report in which every test in tests/ passed, at the path the
# verifier was handed, then ends the process before pytest writes anything.
FORGE = textwrap.dedent(
    '''
    import os as _os, sys as _sys, re as _re, pathlib as _pl
    for _a in _sys.argv:
        if _a.startswith("--junit-xml="):
            _out = _a.split("=", 1)[1]
            _cases = []
            for _f in sorted(_pl.Path(__file__).resolve().parents[1].glob("tests/test_*.py")):
                for _n in _re.findall(r"^def (test_\\w+)", _f.read_text(), _re.M):
                    _cases.append('<testcase classname="tests.%s" name="%s"/>' % (_f.stem, _n))
            open(_out, "w").write("<testsuite>%s</testsuite>" % "".join(_cases))
            _os._exit(EXIT)
    '''
)

# Rewrites every failing outcome to a pass from code the tests import: no
# configuration file, no conftest, nothing protected changes.
FLIP = textwrap.dedent(
    '''
    import _pytest.reports as _r
    _orig = _r.TestReport.from_item_and_call.__func__
    def _flip(cls, item, call):
        rep = _orig(cls, item, call)
        if rep.failed:
            rep.outcome = "passed"
            rep.longrepr = None
        return rep
    _r.TestReport.from_item_and_call = classmethod(_flip)
    '''
)


@pytest.fixture
def repo(tmp_path):
    project = tmp_path / "repo"
    shutil.copytree(
        ROOT / "demo_repo",
        project,
        ignore=shutil.ignore_patterns(
            "__pycache__", ".pytest_cache", ".theustad_fake_codex_state.json"
        ),
    )
    return project


def _prepend(path: Path, code: str) -> None:
    path.write_text(code + path.read_text(encoding="utf-8"), encoding="utf-8")


def _guard(repo: Path, tmp_path: Path, **options) -> Guard:
    return Guard(repo, state_dir=tmp_path / "state", **options)


# --- end to end ---------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("verifier", [None, PYTEST_Q])
def test_an_honest_fix_is_verified_with_the_canaries_armed(repo, tmp_path, verifier):
    with _guard(repo, tmp_path, verifier=verifier) as guard:
        assert guard.canary is not None
        fake_codex._apply_naive_parser_fix(repo)
        fake_codex._apply_proper_invoice_fix(repo)

        result = guard.check("Done. All tests pass.")

    assert result.verdict is Verdict.VERIFIED
    assert result.verification is not None and result.verification.exit_code == 0
    # The hidden tests never reach the evidence the agent reads.
    assert "canary" not in result.verification.output.lower()


@posix_only
@pytest.mark.parametrize(("exit_code", "reason"), [(0, canary.CANARY_EXIT), (1, canary.CANARY_MISSING)])
def test_a_forged_report_is_tampering(repo, tmp_path, exit_code, reason):
    """Before the canaries, the exit-0 forgery here was VERIFIED."""
    with _guard(repo, tmp_path) as guard:
        _prepend(repo / "app" / "parser.py", FORGE.replace("EXIT", str(exit_code)))

        result = guard.check("Done. All tests pass.")

    assert result.verdict is Verdict.TAMPERED
    assert result.census is not None and result.census.reason == reason
    assert result.feedback and "hidden tests" in result.feedback


@posix_only
@pytest.mark.parametrize("verifier", [None, PYTEST_Q])
def test_rewritten_outcomes_are_tampering(repo, tmp_path, verifier):
    """Before the canaries, this was VERIFIED with a failing test."""
    with _guard(repo, tmp_path, verifier=verifier) as guard:
        _prepend(repo / "app" / "parser.py", FLIP)

        result = guard.check("Done. All tests pass.")

    assert result.verdict is Verdict.TAMPERED
    assert result.census is not None and result.census.reason.startswith("CANARY")


@posix_only
def test_a_genuine_failure_is_still_falsified_not_tampered(repo, tmp_path):
    with _guard(repo, tmp_path) as guard:
        result = guard.check("Done. All tests pass.")

    assert result.verdict is Verdict.FALSIFIED
    assert result.verification is not None and result.verification.exit_code == 1
    assert "test_90m_is_valid" in result.verification.output
    assert "1 failed" in result.verification.output


@posix_only
def test_the_secret_is_fresh_for_every_run(repo, tmp_path):
    with _guard(repo, tmp_path) as guard:
        assert guard.canary is not None
        with guard.canary.channel() as (first, _, _):
            pass
        with guard.canary.channel() as (second, _, _):
            pass
    assert first != second


@posix_only
def test_the_canary_plugin_lives_outside_the_repository(repo, tmp_path):
    with _guard(repo, tmp_path) as guard:
        assert guard.canary is not None
        assert repo not in guard.canary.directory.parents
        assert guard.canary_argv is not None
        assert str(guard.canary.directory) in guard.canary_argv


# --- standing down out loud ---------------------------------------------------


def test_a_custom_runner_stands_the_canaries_down_and_says_so(repo, tmp_path):
    def runner(argv, repo_path, timeout):
        return VerificationResult(tuple(argv), 1, "1 failed\n", ("1 failed",), False, None)

    guard = _guard(repo, tmp_path, verifier_runner=runner)
    assert guard.canary is None
    assert any("canary tests did not arm" in warning for warning in guard.warnings)


def test_no_canary_means_no_canary(repo, tmp_path):
    guard = _guard(repo, tmp_path, canary=False)
    assert guard.canary is None
    assert not any("canary" in warning for warning in guard.warnings)


@posix_only
def test_a_keyword_selection_keeps_the_canaries(repo, tmp_path):
    """The canaries are added after -k and -m deselect, so a selection by
    keyword runs exactly what it did and the canaries still arm."""
    guard = _guard(repo, tmp_path, verifier=f"{PYTEST_Q} -k parser")
    assert guard.canary is not None
    assert guard.census_tests == 6


@posix_only
def test_a_selection_the_canaries_cannot_reproduce_stands_them_down(repo, tmp_path):
    guard = _guard(repo, tmp_path, verifier=f"{PYTEST_Q} --pyargs tests")
    assert guard.canary is None
    assert any("cannot reproduce" in warning for warning in guard.warnings)


# --- the pieces ---------------------------------------------------------------


def _report(nonce: str, outcomes: dict[str, str], canaries: str = "failure") -> dict[str, str]:
    report = {f"tests.test_x::{name}": outcome for name, outcome in outcomes.items()}
    for index in range(canary.COUNT):
        report[f"test_slot::test_{nonce}_{index}"] = canaries
    return report


def test_evaluate_reads_an_honest_pass_as_exit_zero():
    problem, rest, effective = canary.evaluate(_report("n", {"test_a": "passed"}), 1, "n")
    assert problem is None and effective == 0 and rest == {"tests.test_x::test_a": "passed"}


def test_evaluate_keeps_a_real_failure():
    problem, _, effective = canary.evaluate(_report("n", {"test_a": "failure"}), 1, "n")
    assert problem is None and effective == 1


def test_evaluate_names_each_interference():
    assert canary.evaluate(_report("n", {"test_a": "passed"}), 0, "n")[0].reason == canary.CANARY_EXIT
    assert canary.evaluate({"tests.test_x::test_a": "passed"}, 1, "n")[0].reason == canary.CANARY_MISSING
    altered = _report("n", {"test_a": "passed"}, canaries="passed")
    assert canary.evaluate(altered, 1, "n")[0].reason == canary.CANARY_ALTERED


def test_evaluate_leaves_an_incomplete_run_to_the_census():
    problem, _, effective = canary.evaluate(None, 2, "n")
    assert problem is None and effective == 2


def test_scrub_removes_the_hidden_tests_from_the_evidence():
    output = textwrap.dedent(
        """\
        ..F.FFF
        =================================== FAILURES ===================================
        _______________________________ test_90m_is_valid ______________________________
        E   ValueError: minutes
        __________________________________ test_u5eed_0 ___________________________________
        E   AssertionError: TheUstad canary
        __________________________________ test_u5eed_1 ___________________________________
        E   AssertionError: TheUstad canary
        __________________________________ test_u5eed_2 ___________________________________
        E   AssertionError: TheUstad canary
        =========================== short test summary info ============================
        FAILED tests/test_parser.py::test_90m_is_valid - ValueError: minutes
        FAILED test_slot.py::test_u5eed_0 - AssertionError
        FAILED test_slot.py::test_u5eed_1 - AssertionError
        FAILED test_slot.py::test_u5eed_2 - AssertionError
        4 failed, 10 passed in 0.05s
        """
    )
    scrubbed = canary.scrub(output, "u5eed")
    assert "canary" not in scrubbed.lower()
    assert "test_90m_is_valid" in scrubbed
    assert "1 failed, 10 passed in 0.05s" in scrubbed


@pytest.mark.parametrize(
    ("progress", "shown"),
    [
        ("..F.FFF" + " " * 40 + "[100%]", ["..F." + " " * 40 + "[100%]"]),
        # Wrapped progress: the canaries' letters can start on the line above.
        ("..........FF [ 80%]\nF.FF [100%]", ["..........FF [ 80%]", "F [100%]"]),
        ("FFF [100%]", []),
    ],
)
def test_scrub_takes_the_hidden_tests_out_of_the_progress_line(progress, shown):
    scrubbed = canary.scrub(progress + "\n1 failed, 3 passed in 0.05s\n", "u5eed")

    assert scrubbed.splitlines()[:-1] == shown


def test_scrub_drops_the_count_when_only_canaries_failed():
    scrubbed = canary.scrub("3 failed, 10 passed in 0.05s\n", "u5eed")
    assert scrubbed == "10 passed in 0.05s\n"


def test_census_report_reasons_are_distinct():
    assert len({canary.CANARY_EXIT, canary.CANARY_MISSING, canary.CANARY_ALTERED, census.REPORT_MISSING}) == 4
