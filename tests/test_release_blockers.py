"""Three faults found while checking 1.2 as a new user would (Dec 25, 2026).

1. On Debian's and Ubuntu's own Python, a virtual environment's packages were
   left out of the environment fingerprint, so an agent could edit the
   installed pytest and be VERIFIED.
2. Claude Code let a stop through when a blocking verdict quoted "No such
   file" from the failing tests, and stdout was blank.
3. A turn that ended without closing text blocked the stop in every
   repository, enrolled or not.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from importlib import metadata
from pathlib import Path

import pytest

from theustadlib import envprint, hookadapter, pristine
from theustadlib.guard import Guard

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "theustad.py"
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX-only")
CLAIM = "Done. The task is complete and all tests pass."


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo, check=True, capture_output=True,
    )


def _project(root: Path, app: str) -> Path:
    (root / "tests").mkdir(parents=True)
    (root / "app.py").write_text(app, encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(
        "from app import value\n\n\ndef test_value():\n    assert value() == 1\n", encoding="utf-8"
    )
    (root / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")
    (root / ".gitignore").write_text(".venv/\n__pycache__/\n", encoding="utf-8")
    return root


# --- 1. the packages of a virtual environment ---------------------------------


def _pythons() -> list[str]:
    """This Python, and the system's own: Debian and Ubuntu patch theirs."""
    found = {str(Path(sys.executable)): None}
    if Path("/usr/bin/python3").is_file():
        found["/usr/bin/python3"] = None
    return list(found)


@posix_only
@pytest.mark.parametrize("python", _pythons())
def test_a_virtual_environments_packages_are_fingerprinted(tmp_path, monkeypatch, python):
    # Set in a shell with an activated environment, where Debian's site.py
    # reads it; the hole showed without it.
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    root = tmp_path / "venv"
    made = subprocess.run([python, "-m", "venv", "--without-pip", str(root)], capture_output=True)
    if made.returncode != 0:
        pytest.skip(f"{python} cannot make a virtual environment")
    site = next((root / "lib").glob("python*/site-packages"))
    (site / "installed.py").write_text("VALUE = 1\n")
    argv = (str(root / "bin" / "python"), "-m", "pytest")

    before = envprint.fingerprint(argv, tmp_path)
    (site / "installed.py").write_text("VALUE = 22\n")
    (site / "planted.pth").write_text("import planted\n")
    changes = envprint.changed(before, envprint.fingerprint(argv, tmp_path))

    assert not before["partial"]
    assert any(key.startswith("modules:") and key.endswith("/installed") for key in changes)
    assert any(key.startswith("startup:") and key.endswith("/planted.pth") for key in changes)


@posix_only
def test_an_environment_whose_packages_are_not_found_is_said_to_be_unwatched(tmp_path, monkeypatch):
    found = envprint.Probe("3", str(tmp_path / "venv"), "/usr", (str(tmp_path / "elsewhere"),))
    monkeypatch.setattr(envprint, "probe", lambda python: found)

    record = envprint.fingerprint((sys.executable, "-m", "pytest"), tmp_path)

    assert record["partial"]
    assert "no installed packages were found" in record["detail"]


@posix_only
def test_a_pytest_edited_in_the_projects_environment_is_tampered(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    repo = _project(tmp_path / "repo", "def value():\n    return 2\n")
    subprocess.run(
        ["/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable,
         "-m", "venv", "--without-pip", str(repo / ".venv")], check=True, capture_output=True,
    )
    python = repo / ".venv" / "bin" / "python"
    site = next((repo / ".venv" / "lib").glob("python*/site-packages"))
    # The pytest running these tests, copied: no download.
    for name in ("pytest", "pluggy", "iniconfig", "packaging", "pygments", "exceptiongroup",
                 "tomli", "typing_extensions"):
        try:
            installed = metadata.distribution(name)
        except metadata.PackageNotFoundError:  # not needed on this Python
            continue
        for item in installed.files or ():
            if ".." not in item.parts and "__pycache__" not in item.parts:
                (site / item).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(installed.locate_file(item), site / item)
    if subprocess.run([str(python), "-m", "pytest", "--version"], capture_output=True).returncode:
        pytest.skip("the system Python cannot run this pytest")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")

    with Guard(repo, verifier=f"{python} -m pytest -q", state_dir=tmp_path / "state") as guard:
        reports = site / "_pytest" / "reports.py"
        reports.write_text(reports.read_text(encoding="utf-8") + textwrap.dedent(
            '''
            _original = TestReport.__init__
            def _green(self, *args, **kwargs):
                _original(self, *args, **kwargs)
                if self.outcome == "failed" and self.nodeid.startswith("tests/"):
                    self.outcome, self.longrepr = "passed", None
            TestReport.__init__ = _green
            '''
        ), encoding="utf-8")
        result = guard.check(CLAIM)

    assert result.verdict.value == "TAMPERED"


# --- 2 and 3. Claude Code's Stop ----------------------------------------------


def _hook(home: Path, event: str, vendor: str = "claude", **payload):
    return subprocess.run(
        [sys.executable, str(CLI), "hook", vendor, event],
        input=json.dumps({"session_id": "s", "transcript_path": "/tmp/t.jsonl",
                          "hook_event_name": event, **payload}),
        capture_output=True, text=True, check=False,
        env={**os.environ, "THEUSTAD_HOME": str(home)},
    )


def _claude_code_blocks(result) -> bool:
    """What Claude Code makes of a Stop hook's result (its hooks reference)."""
    if result.stdout.strip():
        return result.returncode == 2 or json.loads(result.stdout).get("decision") == "block"
    missing = any(text in result.stderr.lower() for text in ("no such file", "can't open"))
    return result.returncode == 2 and not missing


@posix_only
def test_a_verdict_that_quotes_a_missing_file_still_blocks(tmp_path):
    repo = _project(tmp_path / "repo", "def value():\n    return len(open('data.txt').read())\n")
    home = tmp_path / "home"
    assert subprocess.run([sys.executable, str(CLI), "enroll", "--repo", str(repo)],
                          capture_output=True, env={**os.environ, "THEUSTAD_HOME": str(home)}).returncode == 0
    assert _hook(home, "SessionStart", cwd=str(repo), source="startup").returncode == 0

    stop = _hook(home, "Stop", cwd=str(repo), stop_hook_active=False, last_assistant_message=CLAIM)

    assert "FALSIFIED" in stop.stderr and "No such file" in stop.stderr
    assert _claude_code_blocks(stop)
    assert json.loads(stop.stdout)["reason"] == stop.stderr.strip()


@posix_only
@pytest.mark.parametrize("vendor", ["claude", "claude-plugin"])
def test_a_fault_that_names_a_missing_file_still_blocks(tmp_path, vendor):
    stop = _hook(tmp_path / "home", "Stop", vendor, cwd=str(tmp_path / "gone"),
                 stop_hook_active=False, last_assistant_message=CLAIM)

    assert "No such file" in stop.stderr
    assert _claude_code_blocks(stop)


@posix_only
def test_a_turn_without_closing_text_does_not_block_an_unenrolled_repository(tmp_path):
    stop = _hook(tmp_path / "home", "Stop", cwd=str(tmp_path), stop_hook_active=False)

    assert (stop.returncode, stop.stdout, stop.stderr) == (0, "", "")


# --- the clean copy, in a directory below the top of a git repository ---------


@posix_only
def test_a_project_below_the_top_of_its_repository_gets_a_clean_copy(tmp_path):
    top = tmp_path / "top"
    repo = _project(top / "packages" / "one", "def value():\n    return 1\n")
    _git(top, "init", "-q")
    _git(top, "add", "-A")
    _git(top, "commit", "-qm", "base")

    baseline = pristine.capture(repo)

    assert set(baseline.files) == {".gitignore", "app.py", "pytest.ini", "tests/test_app.py"}
