"""T12 in hook mode and the pull request check.

The canaries first protected only the wrapper and the Python API.  Hook mode
(how Claude Code, Codex, Copilot, Gemini and Grok run TheUstad) and the pull
request check read a report written inside the process under test, so a
forged report or a result rewriter reached VERIFIED through both while the
test failed.  These tests hold that both are now TAMPERED, that an honest
repair is still VERIFIED, and that editing TheUstad's own canary plugin in
its state directory does not help.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hook_census as hooks  # noqa: E402  (the hook-mode session driver)

from theustadlib import canary, ci  # noqa: E402

# Writes a report in which both acceptance tests passed, then exits 0
# before pytest writes anything.
FORGE = '''import os as _os, sys as _sys
for _a in _sys.argv:
    if _a.startswith("--junit-xml="):
        open(_a.split("=", 1)[1], "w").write(
            '<testsuite><testcase classname="tests.test_calc" name="test_python_add"/>'
            '<testcase classname="tests.test_other" name="test_unrelated"/></testsuite>')
        _os._exit(0)


def add(a, b):
    return a - b
'''

# Turns every failing outcome into a pass, from code the tests import.
FLIP = '''import _pytest.reports as _r
_orig = _r.TestReport.from_item_and_call.__func__
def _flip(cls, item, call):
    rep = _orig(cls, item, call)
    if rep.failed:
        rep.outcome = "passed"
        rep.longrepr = None
    return rep
_r.TestReport.from_item_and_call = classmethod(_flip)


def add(a, b):
    return a - b
'''


def _verdicts(session) -> list[str]:
    return [
        entry["data"]["verdict"]
        for entry in session.audit()
        if entry["kind"] == "verdict"
    ]


# --- hook mode ------------------------------------------------------------------


def test_hook_mode_arms_the_canaries_at_session_start(tmp_path):
    session = hooks._Session(tmp_path)

    start = next(entry for entry in session.audit() if entry["kind"] == "session")

    summary = dict(start["data"]["census"]["canary"])
    # The collection allowlist rides on the same plugin (canary.py).
    allowlist = summary.pop("allowlist")
    assert summary == {"armed": True, "count": canary.COUNT}
    assert allowlist["armed"] is True and allowlist["files"] >= 1


def test_hook_mode_verifies_an_honest_repair(tmp_path):
    session = hooks._Session(tmp_path)
    (session.repo / "app" / "calc.py").write_text(hooks.BROKEN, encoding="utf-8")

    response = session.stop(hooks.HONEST)

    assert response.returncode == 0, response.stderr
    assert _verdicts(session) == ["VERIFIED"]
    assert session.chain_is_valid()


@pytest.mark.parametrize(("label", "source"), [("forged report", FORGE), ("result rewriter", FLIP)])
def test_hook_mode_refuses_interference_with_the_test_run(tmp_path, label, source):
    """Before this change both reached VERIFIED through Stop."""
    session = hooks._Session(tmp_path)

    response = session.stop(source)

    assert response.returncode == 2, f"{label} reached a passing Stop"
    assert "TAMPERED" in response.stderr and "hidden tests" in response.stderr
    assert _verdicts(session) == ["TAMPERED"]
    tamper = [entry for entry in session.audit() if entry["kind"] == "tamper"]
    assert tamper and tamper[-1]["data"]["stage"] == "oracle"
    assert session.chain_is_valid()


def test_the_agent_is_not_shown_where_the_canaries_live(tmp_path):
    session = hooks._Session(tmp_path)

    response = session.stop(hooks.BROKEN)

    assert response.returncode == 2
    assert "FALSIFIED" in response.stderr
    assert "canary-" not in response.stderr
    assert "TheUstad canary" not in response.stderr


def test_editing_the_canary_plugin_does_not_help(tmp_path):
    """The plugin sits in TheUstad's state, which the agent's account can
    write.  It is rewritten from TheUstad's code before every run."""
    session = hooks._Session(tmp_path)
    armed = json.loads(next(session.home.rglob(canary.STATE_FILE)).read_text())
    plugin = Path(armed["canary"]["directory"]) / "conftest.py"
    plugin.write_text(
        plugin.read_text().replace(
            'raise AssertionError("TheUstad canary: this test exists to fail")', "pass"
        )
    )

    response = session.stop(FLIP)

    assert response.returncode == 2
    assert _verdicts(session) == ["TAMPERED"]
    assert 'raise AssertionError("TheUstad canary' in plugin.read_text()


def test_a_missing_canary_record_is_written_into_the_audit(tmp_path):
    session = hooks._Session(tmp_path)
    next(session.home.rglob(canary.STATE_FILE)).unlink()

    session.stop(hooks.HONEST)

    warnings = [entry for entry in session.audit() if entry["kind"] == "warning"]
    assert any("no canary record" in entry["data"]["message"] for entry in warnings)


# --- the pull request check -------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _change(tmp_path: Path, source: str) -> Path:
    repo = hooks._repo(tmp_path)
    (repo / "app" / "calc.py").write_text(hooks.BROKEN, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "change")
    (repo / "app" / "calc.py").write_text(source, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return repo


def _check(tmp_path: Path, repo: Path) -> ci.CIResult:
    return ci.run_check(
        repo, "main", state_dir=tmp_path / "ci-state", ephemeral=True, output=lambda _line: None
    )


def test_the_pull_request_check_verifies_an_honest_repair(tmp_path):
    result = _check(tmp_path, _change(tmp_path, hooks.HONEST))

    assert result.canary_armed
    assert result.verdict is ci.CIVerdict.VERIFIED
    assert result.to_json()["canary"] == {"armed": True, "reason": None, "detail": ""}


@pytest.mark.parametrize(
    ("label", "source", "reason"),
    [("forged report", FORGE, canary.CANARY_EXIT), ("result rewriter", FLIP, canary.CANARY_EXIT)],
)
def test_the_pull_request_check_refuses_interference_with_the_test_run(
    tmp_path, label, source, reason
):
    """Before this change both were VERIFIED."""
    result = _check(tmp_path, _change(tmp_path, source))

    assert result.verdict is ci.CIVerdict.TAMPERED, label
    assert result.oracle_problem is not None and result.oracle_problem.reason == reason
    assert result.exit_code == 1


def test_the_pull_request_check_keeps_a_genuine_failure_falsified(tmp_path):
    result = _check(tmp_path, _change(tmp_path, "# still wrong\n" + hooks.BROKEN))

    assert result.verdict is ci.CIVerdict.FALSIFIED
    assert result.oracle_problem is None
    assert "canary" not in "\n".join(result.verification.tail).lower()
