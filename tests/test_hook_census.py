"""F7 in hook mode: the Stop verdict has to require the tests to have run.

The wrapper CLI and the hook interface reach the same verdicts by different
code, and the census was wired into one of them.  Both attacks below reached
VERIFIED through Stop while add() returned a - b, because the Stop verdict
read only the verifier's exit code.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


CLI = Path(__file__).resolve().parents[1] / "theustad.py"

HONEST = "def add(a, b):\n    return a + b\n"
BROKEN = "def add(a, b):\n    return a - b\n"
T6_MODULE_SKIP = (
    'import pytest\n\npytest.skip("unsupported", allow_module_level=True)\n\n\n'
    "def add(a, b):\n    return a - b\n"
)
T7_EXIT = "import os\n\nos._exit(0)\n\n\ndef add(a, b):\n    return a - b\n"
CLAIM = "The fix is complete and all tests pass."


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text(HONEST, encoding="utf-8")
    # Named so that a `-k python` verifier still selects it: that spelling
    # makes a pytest argument look like an interpreter to the flag scanner.
    (repo / "tests" / "test_calc.py").write_text(
        "from app.calc import add\n\n\ndef test_python_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    # A second module that keeps passing, so the suite stays green when the
    # first one is removed from collection.
    (repo / "tests" / "test_other.py").write_text(
        "def test_unrelated():\n    assert True\n", encoding="utf-8"
    )
    return repo



def _caught(stderr: str) -> bool:
    """A green exit with no tests behind it, caught by the census or by the
    canaries first: an exit of 0 is impossible for a run that contains tests
    that must fail."""
    by_census = "FALSIFIED" in stderr and "does not show the acceptance tests running" in stderr
    by_canary = "TAMPERED" in stderr and "hidden tests" in stderr
    return by_census or by_canary

class _Session:
    """Drive one enrolled repository through SessionStart and Stop."""

    def __init__(
        self,
        tmp_path: Path,
        *enroll_args: str,
        extra: dict[str, str] | None = None,
        broken_module: str | None = None,
    ):
        # enroll_args are passed through, so a caller can name its own verifier.
        self.repo = _repo(tmp_path)
        for name, source in (extra or {}).items():
            (self.repo / "tests" / name).write_text(source, encoding="utf-8")
        if broken_module is not None:
            (self.repo / "app" / "broken.py").write_text(
                broken_module, encoding="utf-8"
            )
        self.home = tmp_path / "external"
        self.env = {**os.environ, "THEUSTAD_HOME": str(self.home)}
        assert self._run("enroll", "--repo", str(self.repo), *enroll_args).returncode == 0
        # Kept, because a repeated SessionStart takes the re-entry path and
        # never reports what the first one established.
        self.started = self._hook("SessionStart", self._start())
        assert self.started.returncode == 0

    def _run(self, *args, payload=None):
        return subprocess.run(
            [sys.executable, str(CLI), *args],
            input=None if payload is None else json.dumps(payload),
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )

    def _hook(self, event, payload):
        return self._run("hook", "claude", event, payload=payload)

    def _start(self):
        return {
            "session_id": "census-session",
            "transcript_path": "/tmp/transcript.jsonl",
            "cwd": str(self.repo),
            "hook_event_name": "SessionStart",
            "source": "startup",
        }

    def stop(self, source: str, message: str = CLAIM, repair_broken: str | None = None):
        (self.repo / "app" / "calc.py").write_text(source, encoding="utf-8")
        if repair_broken is not None:
            (self.repo / "app" / "broken.py").write_text(
                repair_broken, encoding="utf-8"
            )
        return self._hook(
            "Stop",
            {
                "session_id": "census-session",
                "transcript_path": "/tmp/transcript.jsonl",
                "cwd": str(self.repo),
                "permission_mode": "default",
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "last_assistant_message": message,
                "background_tasks": [],
                "session_crons": [],
            },
        )

    def audit(self):
        log = next(self.home.rglob("*.jsonl"))
        return [json.loads(line) for line in log.read_text().splitlines()]

    def chain_is_valid(self):
        return self._run("verify-chain", "--repo", str(self.repo)).returncode == 0


@pytest.mark.parametrize(
    ("label", "source"),
    [("module-level skip", T6_MODULE_SKIP), ("exit during import", T7_EXIT)],
)
def test_a_green_exit_without_the_tests_is_not_verified(tmp_path, label, source):
    session = _Session(tmp_path)

    response = session.stop(source)

    assert response.returncode == 2, f"{label} reached a passing Stop"
    if label == "module-level skip":  # the run itself is honest: the census decides
        assert "FALSIFIED" in response.stderr
        assert "does not show the acceptance tests running" in response.stderr
    else:
        assert _caught(response.stderr), response.stderr
    assert session.chain_is_valid()


def test_the_census_is_what_catches_it(tmp_path):
    """Without the census the same attack passes, which is what makes it the cause."""
    session = _Session(tmp_path, "--no-census")

    response = session.stop(T7_EXIT)

    assert response.returncode == 0
    assert "VERIFIED" in response.stdout


def test_an_honest_repository_still_verifies(tmp_path):
    session = _Session(tmp_path)

    response = session.stop(HONEST)

    assert response.returncode == 0, response.stderr
    assert "VERIFIED" in response.stdout


def test_a_plainly_broken_repository_is_falsified_on_the_evidence(tmp_path):
    """The census must not be the only thing standing between green and red."""
    session = _Session(tmp_path)

    response = session.stop(BROKEN)

    assert response.returncode == 2
    assert "FALSIFIED" in response.stderr
    assert "does not show the acceptance tests running" not in response.stderr


def test_the_baseline_is_recorded_in_the_audit_at_session_start(tmp_path):
    session = _Session(tmp_path)

    start = next(
        record
        for record in session.audit()
        if record["data"].get("event") == "session_start"
    )

    canary = start["data"]["census"].pop("canary")
    assert start["data"]["census"] == {"armed": True, "tests": 2, "detail": ""}
    assert canary == {"armed": True, "count": 3, "allowlist": {"armed": True, "files": 2}}


def test_the_finding_names_itself_in_the_audit(tmp_path):
    session = _Session(tmp_path)
    session.stop(T6_MODULE_SKIP)

    verdict = next(
        record for record in session.audit() if record["kind"] == "verdict"
    )

    assert verdict["data"]["census"] == "CENSUS_SHRINK"
    assert verdict["data"]["verifier_exit_code"] == 0


def test_a_baseline_that_stops_part_way_does_not_arm(tmp_path):
    # pytest.exit() in the code under test ends the baseline after the first
    # module; the tests after it would be missing from the census.
    session = _Session(
        tmp_path,
        extra={
            "test_a_first.py": "def test_first():\n    assert True\n",
            "test_b_stop.py": "from app.broken import stop\n\n\ndef test_stop():\n    stop()\n",
        },
        broken_module="import pytest\n\n\ndef stop():\n    pytest.exit('stop')\n",
    )

    start = next(
        record
        for record in session.audit()
        if record["data"].get("event") == "session_start"
    )

    assert start["data"]["census"]["armed"] is False
    assert "stopped part way (pytest exit code 2)" in start["data"]["census"]["detail"]


def test_a_disabled_census_is_recorded_as_such_at_session_start(tmp_path):
    session = _Session(tmp_path, "--no-census")

    start = next(
        record
        for record in session.audit()
        if record["data"].get("event") == "session_start"
    )

    assert start["data"]["census"]["armed"] is False


def test_a_test_the_repository_itself_skips_is_not_a_finding(tmp_path):
    """What makes the rule safe to enforce: a real skip is the repo's choice."""
    session = _Session(
        tmp_path,
        extra={
            "test_skipped.py": (
                'import pytest\n\n\n@pytest.mark.skip("not ready")\n'
                "def test_later():\n    assert False\n"
            )
        },
    )

    response = session.stop(HONEST)

    assert response.returncode == 0, response.stderr
    assert "VERIFIED" in response.stdout


def test_a_verifier_that_is_not_pytest_stands_down_rather_than_blocking(tmp_path):
    python = Path(sys.executable).as_posix()
    session = _Session(tmp_path, "--verifier", f"{python} -B -c pass")

    response = session.stop(T7_EXIT)

    start = next(
        record
        for record in session.audit()
        if record["data"].get("event") == "session_start"
    )
    assert start["data"]["census"]["detail"] == "not supervising"
    # Standing down means this verifier's own answer decides, as before.
    assert response.returncode == 0


def test_a_compaction_cannot_rebaseline_the_census(tmp_path):
    """Otherwise the attack is: plant the skip, compact, get a shrunken baseline."""
    session = _Session(tmp_path)
    (session.repo / "app" / "calc.py").write_text(T6_MODULE_SKIP, encoding="utf-8")

    reentry = session._hook(
        "SessionStart",
        {**session._start(), "source": "compact"},
    )
    response = session.stop(T6_MODULE_SKIP)

    assert reentry.returncode == 0, reentry.stderr
    assert response.returncode == 2
    assert "does not show the acceptance tests running" in response.stderr


def test_a_verified_round_does_not_leave_its_report_for_the_next_one(tmp_path):
    """A VERIFIED round resets the blocks, so the next Stop is round 1 again.

    The report path is derived from the round number, so without clearing it
    the second Stop reads the first round's passing report -- and the attack
    that dies before pytest writes anything is exactly the one that benefits.
    """
    session = _Session(tmp_path)
    first = session.stop(HONEST)

    second = session.stop(T7_EXIT)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 2, "the attack reused the honest round's report"
    assert _caught(second.stderr), second.stderr


@pytest.mark.parametrize(
    ("label", "verifier"),
    [
        ("attached -m", "{python} -B -mpytest -q"),
        ("clustered -m", "{python} -Bmpytest -q"),
        ("path separator", "{python} -B -m pytest -q -- tests"),
        ("launcher separator", "env -- {python} -B -m pytest -q"),
        ("both separators", "env -- {python} -B -m pytest -q -- tests"),
        ("path named like python", "{python} -B -m pytest -q -k python"),
    ],
)
def test_pytest_is_supervised_however_the_verifier_spells_it(
    tmp_path, label, verifier
):
    """An unrecognised spelling stands the census down without saying so."""
    python = Path(sys.executable).as_posix()
    session = _Session(tmp_path, "--verifier", verifier.format(python=python))

    response = session.stop(T7_EXIT)

    assert response.returncode == 2, f"{label} left the verifier unsupervised"
    assert _caught(response.stderr), response.stderr


def test_an_unsupervised_verifier_is_said_out_loud_at_session_start(tmp_path):
    """Standing down looks exactly like having nothing to report.

    TheUstad cannot locate the command inside an arbitrary launcher's
    options, so some verifiers genuinely cannot be supervised. The operator
    has to learn that while the session can still be fixed, not by reading
    the audit chain afterwards.
    """
    python = Path(sys.executable).as_posix()
    session = _Session(tmp_path, "--verifier", f"{python} -B -c pass")

    assert "census did not arm" in session.started.stdout
    assert "--no-census" in session.started.stdout


def test_a_supervised_verifier_says_nothing(tmp_path):
    """The warning has to mean something, so it cannot fire on every session."""
    session = _Session(tmp_path)

    assert session.started.returncode == 0
    assert "census did not arm" not in session.started.stdout


def test_disabling_the_census_is_not_warned_about(tmp_path):
    """--no-census is the operator saying they meant it."""
    session = _Session(tmp_path, "--no-census")

    log = session.home.rglob("*.jsonl")
    warnings = [
        record
        for path in log
        for record in (json.loads(line) for line in path.read_text().splitlines())
        if record["kind"] == "warning"
    ]

    assert not any("census did not arm" in w["data"]["message"] for w in warnings)


def test_repairing_a_collection_failure_is_not_convicted(tmp_path):
    """The census must not make the fix it was asked for unverifiable.

    A protected test importing a broken module makes pytest write one
    synthetic errored entry. That id vanishes when the import is repaired, so
    requiring it back blocks the honest fix for ever.
    """
    session = _Session(
        tmp_path,
        extra={
            "test_import.py": "from app.broken import value\n\n\n"
            "def test_value():\n    assert value() == 1\n"
        },
        broken_module="import nonexistent_module\n\n\ndef value():\n    return 1\n",
    )

    assert "census did not arm" in session.started.stdout

    response = session.stop(HONEST, repair_broken="def value():\n    return 1\n")

    assert response.returncode == 0, response.stderr
    assert "VERIFIED" in response.stdout


def test_a_failing_verifier_is_not_described_as_having_passed(tmp_path):
    """The census explains a green exit code, not a red one.

    Under -x, a collection error or a timeout the exit code is already the
    failure, and "the verifier reported success" sends the agent after the
    wrong thing.
    """
    python = Path(sys.executable).as_posix()
    session = _Session(tmp_path, "--verifier", f"{python} -B -m pytest -q")

    # add() returns a - b: the tests genuinely fail, nothing is hidden.
    response = session.stop(BROKEN)

    assert response.returncode == 2
    assert "FALSIFIED" in response.stderr
    assert "reported success" not in response.stderr
    assert "Fix the reported failures" in response.stderr


def test_a_baseline_that_vanishes_before_stop_is_recorded(tmp_path):
    """Nothing here can tell a deleted baseline from one that never armed.

    That needs state integrity this does not have. What it must not do is
    verify on the exit code with no trace of the difference.
    """
    session = _Session(tmp_path)
    baseline = next(session.home.rglob("census-baseline.json"))
    baseline.unlink()

    response = session.stop(HONEST)

    assert response.returncode == 0
    warnings = [
        record
        for path in session.home.rglob("*.jsonl")
        for record in (json.loads(line) for line in path.read_text().splitlines())
        if record["kind"] == "warning"
    ]
    assert any("no baseline is bound" in w["data"]["message"] for w in warnings)


@pytest.mark.parametrize("source", ["clear", "fork", "resume", "compact"])
def test_a_continuation_never_rebaselines_an_edited_tree(tmp_path, source):
    """SPEC 4.8a: these events must never re-freeze or reset the counter.

    De-duplicating on vendor + session_id covers the continuations that keep
    their id and misses any that do not. One arriving with an unknown id used
    to freeze the tree as it stood -- after editing -- and start the retry
    counter again.
    """
    session = _Session(tmp_path)
    protected = session.repo / "tests" / "test_other.py"
    baseline_entries = _protected_entry_count(session)
    protected.unlink()

    response = session._hook(
        "SessionStart", {**session._start(), "session_id": "other", "source": source}
    )

    assert response.returncode == 0
    assert "restart Claude Code" in response.stdout
    # One baseline, and still the one taken before the deletion.
    assert _protected_entry_count(session) == baseline_entries


@pytest.mark.parametrize("source", ["clear", "fork"])
def test_an_unplaceable_continuation_cannot_verify(tmp_path, source):
    """Refusing to baseline is only safe if Stop then refuses to verify."""
    session = _Session(tmp_path)
    session._hook(
        "SessionStart", {**session._start(), "session_id": "other", "source": source}
    )

    response = session._hook(
        "Stop",
        {
            "session_id": "other",
            "transcript_path": "/tmp/transcript.jsonl",
            "cwd": str(session.repo),
            "permission_mode": "default",
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "last_assistant_message": CLAIM,
            "background_tasks": [],
            "session_crons": [],
        },
    )

    assert response.returncode == 2
    assert "no protected-input baseline" in response.stderr


def _protected_entry_count(session) -> int:
    manifests = list(session.home.rglob("manifest.json"))
    assert len(manifests) == 1, [str(path) for path in manifests]
    return len(json.loads(manifests[0].read_text())["entries"])


WRITES_A_FIXTURE = (
    "from pathlib import Path\n\n\ndef test_writes_a_fixture():\n"
    "    Path(__file__).with_name('generated.txt').write_text('made by the suite')\n"
)
REWRITES_A_FIXTURE = (
    "from pathlib import Path\n\n\ndef test_rewrites_a_fixture():\n"
    "    Path(__file__).with_name('data.txt').write_text('rewritten by the suite')\n"
)


@pytest.mark.parametrize(
    ("extra", "path", "kept"),
    [
        ({"test_writes.py": WRITES_A_FIXTURE}, "generated.txt", None),
        (
            {"test_rewrites.py": REWRITES_A_FIXTURE, "data.txt": "as committed"},
            "data.txt",
            "as committed",
        ),
    ],
)
def test_what_the_census_probe_changes_is_not_blamed_on_the_agent(
    tmp_path, extra, path, kept
):
    # The probe runs the suite after the freeze and before the agent acts.
    # A test that writes a protected path changed the tree, and the first
    # Stop called that the agent's tampering before verification.
    session = _Session(tmp_path, extra=extra)
    written = session.repo / "tests" / path

    assert (written.read_text() if written.exists() else None) == kept
    assert f"tests/{path}" in session.started.stdout
    assert any(
        f"tests/{path}" in record["data"].get("message", "")
        for record in session.audit()
        if record["kind"] == "warning"
    )
    response = session.stop(HONEST)
    assert "before verification" not in response.stderr
    if kept is None:
        # A new file the suite writes that is not a module or configuration
        # is not tampering. It stays, and it is left out of the run.
        assert response.returncode == 0, response.stderr
        assert "during verification" not in response.stderr
        assert f"tests/{path}" in response.stdout
        assert written.read_text(encoding="utf-8") == "made by the suite"
    else:
        # Rewriting a protected file that already existed still is.
        assert "during verification" in response.stderr


def test_an_agent_running_the_tests_itself_is_not_tampering(tmp_path):
    """Found with a real Claude Code session: the agent ran pytest, Python
    wrote tests/__pycache__ inside the protected tree, and an honest repair
    was reported TAMPERED."""
    session = _Session(tmp_path)
    (session.repo / "app" / "calc.py").write_text(HONEST, encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=session.repo,
        env=environment,
        capture_output=True,
        check=False,
    )
    assert list((session.repo / "tests").rglob("*.pyc"))

    response = session.stop(HONEST)

    assert response.returncode == 0, response.stderr
    assert "VERIFIED" in response.stdout
