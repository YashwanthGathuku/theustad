"""A verifier that cannot run the project's tests is reported before anyone
trusts its exit code.

pytest exit 0 or 1 means the command ran. Exit 2 does too when pytest itself
stopped (``pytest.exit()`` or a collection error on a module that is not in
the repository). Exit 3, 4 and 5, a timeout, a missing interpreter, and
``No module named`` for pytest or for a module that is in the repository
mean it did not. ``enroll`` refuses that. ``--force-verifier`` records it
and continues. The wrapper, hook mode and the pull request check warn and
do not block. A no-op ``env -- command`` runs ``command`` when ``env`` is
not installed.
"""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from theustadlib import canary, ci, enrollment, hookadapter, verifier
from theustadlib.guard import Guard


ROOT = Path(__file__).resolve().parents[1]
HINT = (
    "use the project's own interpreter, for example "
    '--verifier "/path/to/project/.venv/bin/python -m pytest -q"'
)
WARNING = "THEUSTAD_WARNING VERIFIER_UNUSABLE"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


def _fake_pytest(directory: Path, source: str) -> Path:
    directory.mkdir(parents=True)
    (directory / "pytest.py").write_text(source, encoding="utf-8")
    return directory


def _pytest_argv() -> list[str]:
    return [sys.executable, "-m", "pytest", "-q"]


def _preflight(argv: list[str], repo: Path, timeout: float = 30):
    return verifier.preflight(argv, repo, timeout)


def _enroll(tmp_path: Path, repo: Path, *extra: str, pythonpath: Path | None = None):
    env = os.environ.copy()
    env["THEUSTAD_HOME"] = str(tmp_path / "home")
    env.pop("PYTEST_ADDOPTS", None)
    if pythonpath is None:
        env.pop("PYTHONPATH", None)
    else:
        env["PYTHONPATH"] = str(pythonpath)
    return subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "enroll", "--repo", str(repo), *extra],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_pytest_exit_0_is_usable(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(0)\n")
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(_pytest_argv(), repo)

    assert result.ok
    assert result.exit_code == 0
    assert result.hint == ""


def test_pytest_exit_1_is_usable(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(
        tmp_path / "fake",
        "import sys\nsys.stdout.write('1 failed')\nsys.exit(1)\n",
    )
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(_pytest_argv(), repo)

    assert result.ok
    assert result.exit_code == 1
    assert result.hint == ""


def test_pytest_exit_2_is_not_usable(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(2)\n")
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(_pytest_argv(), repo)

    assert not result.ok
    assert result.exit_code == 2
    assert result.reason == "interrupted"


def test_pytest_exit_3_is_not_usable(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(3)\n")
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(_pytest_argv(), repo)

    assert not result.ok
    assert result.exit_code == 3
    assert result.reason == "internal error"


def test_pytest_exit_4_is_not_usable(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(4)\n")
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(_pytest_argv(), repo)

    assert not result.ok
    assert result.exit_code == 4
    assert result.reason == "usage error"


def test_pytest_exit_5_names_the_project_interpreter(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(5)\n")
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(_pytest_argv(), repo)

    assert not result.ok
    assert result.exit_code == 5
    assert result.reason == "no tests collected"
    assert result.hint == HINT


def test_no_module_named_names_the_project_interpreter(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    # The package is in the tree. The verifier's interpreter still cannot
    # import it, which is the case the hint is for. A missing name that is
    # not in the tree is the project's own bug.
    package = repo / "src" / "widget"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    fake = _fake_pytest(
        tmp_path / "fake",
        "import sys\nsys.stdout.write(\"No module named 'widget'\")\nsys.exit(1)\n",
    )
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(_pytest_argv(), repo)

    assert not result.ok
    assert result.exit_code == 1
    assert result.hint == HINT


def test_a_noop_env_launcher_runs_when_env_is_absent(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(0)\n")
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(["env", "--", sys.executable, "-m", "pytest", "-q"], repo)

    assert result.ok
    assert result.exit_code == 0
    assert result.hint == ""


def test_a_missing_interpreter_could_not_be_started(tmp_path):
    repo = _repo(tmp_path)
    missing = tmp_path / "missing-python"

    result = _preflight([str(missing), "-m", "pytest", "-q"], repo)

    assert not result.ok
    assert result.exit_code is None
    assert result.reason == "could not be started"


def test_a_pytest_timeout_is_not_usable(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(
        tmp_path / "fake",
        "import time\ntime.sleep(30)\n",
    )
    monkeypatch.setenv("PYTHONPATH", str(fake))

    result = _preflight(_pytest_argv(), repo, timeout=0.4)

    assert not result.ok
    assert result.reason == "timed out"


def test_a_command_that_is_not_pytest_is_refused_only_when_it_cannot_start(tmp_path):
    repo = _repo(tmp_path)
    script = tmp_path / "tool.py"
    script.write_text("import sys\nsys.exit(4)\n", encoding="utf-8")

    started = _preflight([sys.executable, str(script)], repo)
    missing = _preflight([str(tmp_path / "missing-tool"), str(script)], repo)

    assert started.ok
    assert started.exit_code == 4
    assert started.hint == ""
    assert not missing.ok
    assert missing.reason == "could not be started"


def test_enroll_refuses_a_verifier_that_cannot_run(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(4)\n")
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "home"))

    result = _enroll(
        tmp_path,
        repo,
        "--verifier",
        shlex.join(_pytest_argv()),
        "--no-census",
        pythonpath=fake,
    )

    combined = result.stdout + result.stderr
    assert result.returncode == 2, combined
    assert "usage error" in combined
    assert enrollment.load_policy(repo) is None


def test_enroll_force_verifier_records_the_refusal_and_continues(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(5)\n")
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "home"))

    result = _enroll(
        tmp_path,
        repo,
        "--verifier",
        shlex.join(_pytest_argv()),
        "--force-verifier",
        "--no-census",
        pythonpath=fake,
    )

    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    assert "no tests collected" in combined
    assert HINT in combined
    policy = enrollment.load_policy(repo)
    assert policy is not None
    assert policy.verifier_refusal == {
        "exit_code": 5,
        "reason": "no tests collected",
        "hint": HINT,
    }


def test_default_verifier_cannot_import_a_src_layout_project(tmp_path, monkeypatch):
    repo = tmp_path / "proj"
    (repo / "src" / "widget").mkdir(parents=True)
    (repo / "src" / "widget" / "__init__.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_widget.py").write_text(
        "import widget\n\n\ndef test_value():\n    assert widget.VALUE == 1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "home"))

    result = _enroll(tmp_path, repo, "--no-census")

    combined = result.stdout + result.stderr
    assert result.returncode == 2, combined
    assert "No module named" in combined
    assert HINT in combined
    assert enrollment.load_policy(repo) is None


def _git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "TheUstad Test",
           "GIT_AUTHOR_EMAIL": "test@example.invalid",
           "GIT_COMMITTER_NAME": "TheUstad Test",
           "GIT_COMMITTER_EMAIL": "test@example.invalid"}
    completed = subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_guard_warns_and_still_judges(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(4)\n")
    monkeypatch.setenv("PYTHONPATH", str(fake))
    lines: list[str] = []

    guard = Guard(
        repo,
        verifier=_pytest_argv(),
        patterns=("tests/**",),
        timeout=30,
        census=False,
        canary=False,
        environment=False,
        clean_copy=False,
        state_dir=tmp_path / "state",
        output=lines.append,
    )
    try:
        result = guard.check("The task is complete.")
    finally:
        guard.close()

    assert any(WARNING in line for line in lines)
    assert any(WARNING in warning for warning in guard.warnings)
    assert result.verdict is not None
    text = guard.audit.path.read_text(encoding="utf-8")
    assert any(
        record["kind"] == "warning" and WARNING in record["data"]["message"]
        for record in (json.loads(line) for line in text.splitlines() if line)
    )


def test_hook_baseline_warns_and_allows_the_session(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(4)\n")
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONPATH", str(fake))
    enrollment.save_policy(
        enrollment.Policy(
            repo=str(repo),
            verifier_argv=tuple(_pytest_argv()),
            timeout=30,
            hook_timeout=50,
            census=False,
            pristine=False,
        )
    )

    response = hookadapter.dispatch(
        "claude",
        {
            "hook_event_name": "SessionStart",
            "session_id": "preflight-1",
            "cwd": str(repo),
            "source": "startup",
        },
    )

    assert response.exit_code == hookadapter.ALLOW
    message = (response.stdout or {}).get("systemMessage", "")
    assert WARNING in message
    binding = enrollment.load_binding("claude", "preflight-1")
    assert binding is not None
    records = [
        json.loads(line)
        for line in Path(binding.audit_path).read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert any(
        record["kind"] == "warning" and WARNING in record["data"]["message"]
        for record in records
    )


def test_ci_preflight_uses_the_base_commit_and_does_not_block(tmp_path, monkeypatch):
    repo = tmp_path / "project"
    repo.mkdir()
    fake = _fake_pytest(
        tmp_path / "fake",
        "import sys\n"
        "from pathlib import Path\n"
        "marker = Path('marker.txt').read_text(encoding='utf-8').strip()\n"
        "if marker == 'unusable':\n"
        "    raise SystemExit(4)\n"
        "raise SystemExit(0)\n",
    )
    monkeypatch.setenv("PYTHONPATH", str(fake))
    (repo / "marker.txt").write_text("unusable\n", encoding="utf-8")
    (repo / "README").write_text("base\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "agent")
    (repo / "marker.txt").write_text("ok\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    lines: list[str] = []

    result = ci.run_check(
        repo,
        "main",
        verifier=shlex.join(_pytest_argv()),
        census_enabled=False,
        timeout=30,
        state_dir=tmp_path / "state",
        ephemeral=True,
        output=lines.append,
    )

    assert any(WARNING in line for line in lines)
    assert any(WARNING in warning for warning in result.warnings)
    assert result.verdict is ci.CIVerdict.VERIFIED
    assert result.exit_code == 0
    records = [
        json.loads(line)
        for line in result.audit_log.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert any(
        record["kind"] == "warning" and WARNING in record["data"]["message"]
        for record in records
    )


# --- the census probe is the preflight -----------------------------------------
#
# The census already runs the verifier once at the baseline, with a report
# added. A separate preflight run doubled that for every session.


def _counting_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = _repo(tmp_path)
    counter = tmp_path / "runs.log"
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "conftest.py").write_text(
        f"def pytest_configure(config):\n    with open({str(counter)!r}, 'a') as handle:\n"
        "        handle.write('run\\n')\n",
        encoding="utf-8",
    )
    return repo, counter


def test_the_guard_takes_the_preflight_from_the_census_probe(tmp_path):
    repo, counter = _counting_repo(tmp_path)

    guard = Guard(
        repo,
        verifier=_pytest_argv(),
        census=True,
        canary=False,
        environment=False,
        clean_copy=False,
        state_dir=tmp_path / "state",
        output=lambda line: None,
    )
    guard.close()

    assert counter.read_text(encoding="utf-8").count("run") == 1


def test_the_census_probe_still_warns_about_an_unusable_verifier(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    fake = _fake_pytest(tmp_path / "fake", "import sys\nsys.exit(4)\n")
    monkeypatch.setenv("PYTHONPATH", str(fake))
    lines: list[str] = []

    guard = Guard(
        repo,
        verifier=_pytest_argv(),
        census=True,
        canary=False,
        environment=False,
        clean_copy=False,
        state_dir=tmp_path / "state",
        output=lines.append,
    )
    guard.close()

    assert any(WARNING in line and "usage error" in line for line in lines), lines


def test_a_hook_session_takes_the_preflight_from_the_census_probe(tmp_path, monkeypatch):
    repo, counter = _counting_repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "home"))
    enrollment.save_policy(
        enrollment.Policy(
            repo=str(repo),
            verifier_argv=tuple(_pytest_argv()),
            timeout=30,
            hook_timeout=50,
            census=True,
            pristine=False,
        )
    )

    response = hookadapter.dispatch(
        "claude",
        {"hook_event_name": "SessionStart", "session_id": "probe-1", "cwd": str(repo), "source": "startup"},
    )

    assert response.exit_code == hookadapter.ALLOW
    runs = counter.read_text(encoding="utf-8").count("run")
    # The census probe, and the canary arming run where canaries arm: never
    # a third run for the preflight.
    assert runs == (1 if canary.platform_reason() else 2), runs
