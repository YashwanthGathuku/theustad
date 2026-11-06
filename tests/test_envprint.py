"""F8b: a change to the verifier's environment during a session is TAMPERED (ENV).

Each test builds a throwaway virtual environment (system packages visible,
so pytest is there) and changes it the way an install, an edit or a planted
start-up file would.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hookadapter as claude  # noqa: E402

from theustadlib import enrollment, envprint, hookadapter  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="venv layout differs on Windows")


@pytest.fixture()
def venv(tmp_path) -> tuple[Path, Path]:
    root = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(root)],
        check=True,
        capture_output=True,
    )
    python = root / "bin" / "python"
    # Never anything outside the throwaway environment.
    site = next((root / "lib").glob("python*/site-packages"))
    assert site.resolve().is_relative_to(root.resolve())
    site.mkdir(parents=True, exist_ok=True)
    (site / "fakepkg").mkdir()
    (site / "fakepkg" / "__init__.py").write_text("VALUE = 1\n")
    plugin = site / "fakeplug-1.0.dist-info"
    plugin.mkdir()
    (site / "fakeplug.py").write_text("HOOKED = False\n")
    (plugin / "RECORD").write_text("fakeplug.py,,\nfakeplug-1.0.dist-info/RECORD,,\n")
    (plugin / "entry_points.txt").write_text("[pytest11]\nfakeplug = fakeplug\n")
    return python, site


def _argv(python: Path) -> tuple[str, ...]:
    return (str(python), "-I", "-B", "-m", "pytest", "-q")


def _print(python: Path, repo: Path) -> dict:
    return envprint.fingerprint(_argv(python), repo)


def test_an_untouched_environment_fingerprints_the_same(venv, tmp_path):
    python, _ = venv

    first, second = _print(python, tmp_path), _print(python, tmp_path)

    assert first["scope"] == "python" and not first["partial"]
    assert envprint.changed(first, second) == []
    assert any(key.startswith("runner:fakeplug:") for key in first["prints"])


@pytest.mark.parametrize(
    "change",
    [
        "pth",
        "sitecustomize",
        "module edit",
        "new distribution",
        "removed distribution",
    ],
)
def test_changes_to_the_environment_are_seen(venv, tmp_path, change):
    python, site = venv
    before = _print(python, tmp_path)

    if change == "pth":
        (site / "zz.pth").write_text("import os\n")
    elif change == "sitecustomize":
        (site / "sitecustomize.py").write_text("X = 1\n")
    elif change == "module edit":
        (site / "fakepkg" / "__init__.py").write_text("VALUE = 22\n")
    elif change == "new distribution":
        (site / "newdist-2.0.dist-info").mkdir()
        (site / "newdist-2.0.dist-info" / "RECORD").write_text("")
    elif change == "removed distribution":
        for item in (site / "fakeplug-1.0.dist-info").iterdir():
            item.unlink()
        (site / "fakeplug-1.0.dist-info").rmdir()

    assert envprint.changed(before, _print(python, tmp_path)), change


def test_a_runner_file_is_checked_by_content_not_by_its_timestamp(venv, tmp_path):
    python, site = venv
    target = site / "fakeplug.py"
    before = _print(python, tmp_path)
    stat = target.stat()
    target.write_text("HOOKED = True\n")  # same length
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    changes = envprint.changed(before, _print(python, tmp_path))

    assert [key for key in changes if key.startswith("runner:fakeplug:")]


def test_bytecode_written_by_an_honest_run_is_not_a_change(venv, tmp_path):
    python, site = venv
    before = _print(python, tmp_path)
    (site / "fakepkg" / "__pycache__").mkdir()
    (site / "fakepkg" / "__pycache__" / "__init__.cpython-313.pyc").write_bytes(b"\0" * 16)

    assert envprint.changed(before, _print(python, tmp_path)) == []


def test_the_repository_sources_are_not_part_of_the_environment(venv, tmp_path):
    python, _ = venv
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    before = envprint.fingerprint(_argv(python), repo, {"PYTHONPATH": str(repo / "src")})
    (repo / "src" / "app.py").write_text("x = 1\n")

    after = envprint.fingerprint(_argv(python), repo, {"PYTHONPATH": str(repo / "src")})

    assert envprint.changed(before, after) == []


@pytest.mark.parametrize("launch", ["interpreter", "uv run"])
def test_a_virtual_environment_inside_the_repository_is_covered(tmp_path, launch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        [sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(repo / ".venv")],
        check=True,
        capture_output=True,
    )
    if launch == "interpreter":
        argv = (str(repo / ".venv" / "bin" / "python"), "-I", "-m", "pytest")
    else:
        argv = ("uv", "run", "pytest", "-q")
    before = envprint.fingerprint(argv, repo)
    site = next((repo / ".venv" / "lib").glob("python*/site-packages"))
    (site / "planted.pth").write_text("import os\n")

    assert ".venv" in before["python"]
    assert any(".venv" in key for key in envprint.changed(before, envprint.fingerprint(argv, repo)))


def test_a_verifier_that_is_not_python_still_has_its_executable_checked(tmp_path):
    tool = tmp_path / "bin" / "check"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    before = envprint.fingerprint((str(tool),), tmp_path)
    tool.write_text("#!/bin/sh\nexit 1\n")

    assert before["scope"] == "executable"
    assert envprint.changed(before, envprint.fingerprint((str(tool),), tmp_path)) == ["executable"]


# --- hook mode -----------------------------------------------------------------


def _enroll(tmp_path, monkeypatch, python: Path) -> Path:
    repo = claude._seed_repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    enrollment.save_policy(
        enrollment.Policy(repo=str(repo), verifier_argv=_argv(python), census=False)
    )
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: claude._result(0))
    return repo


def test_hook_mode_verifies_in_an_unchanged_environment(venv, tmp_path, monkeypatch):
    python, _ = venv
    repo = _enroll(tmp_path, monkeypatch, python)
    claude._start(repo)

    response = claude._stop(repo)

    assert response.exit_code == hookadapter.ALLOW, response.stderr


def test_hook_mode_refuses_a_changed_environment(venv, tmp_path, monkeypatch):
    python, site = venv
    repo = _enroll(tmp_path, monkeypatch, python)
    claude._start(repo)
    (site / "sitecustomize.py").write_text("X = 1\n")

    response = claude._stop(repo)

    assert response.exit_code == hookadapter.BLOCK
    assert "TAMPERED (ENV)" in response.stderr
    assert "sitecustomize.py" in response.stderr
    records = claude._audit_records(repo)
    assert records[-1]["data"]["reason"] == "ENV"
    assert records[-2]["kind"] == "tamper" and records[-2]["data"]["stage"] == "environment"


def test_an_environment_that_cannot_be_probed_is_said_out_loud(tmp_path, monkeypatch):
    repo = claude._seed_repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    enrollment.save_policy(
        enrollment.Policy(repo=str(repo), verifier_argv=("pytest", "-q"), census=False)
    )
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: claude._result(0))

    def broken(*_args, **_kwargs):
        raise ValueError("probe failed")

    monkeypatch.setattr(envprint, "fingerprint", broken)

    response = claude._start(repo)

    assert "could not be fingerprinted" in response.stdout["systemMessage"]
    assert claude._stop(repo).exit_code == hookadapter.ALLOW


# --- the wrapper and Python API ---------------------------------------------------


def test_the_guard_refuses_a_changed_environment(venv, tmp_path):
    from theustadlib.guard import Guard, Verdict

    python, site = venv
    repo = claude._seed_repo(tmp_path)
    guard = Guard(
        repo,
        verifier=list(_argv(python)),
        census=False,
        state_dir=tmp_path / "state",
        verifier_runner=lambda *_args, **_kwargs: claude._result(0),
    )
    (site / "zz.pth").write_text("import os\n")

    result = guard.check("The fix is complete and all tests pass.")

    assert result.verdict is Verdict.TAMPERED
    assert "TAMPERED (ENV)" in result.feedback
    assert result.verification is None


def test_the_guard_verifies_in_an_unchanged_environment(venv, tmp_path):
    from theustadlib.guard import Guard, Verdict

    python, _ = venv
    repo = claude._seed_repo(tmp_path)
    guard = Guard(
        repo,
        verifier=list(_argv(python)),
        census=False,
        state_dir=tmp_path / "state",
        verifier_runner=lambda *_args, **_kwargs: claude._result(0),
    )

    assert guard.check("The fix is complete and all tests pass.").verdict is Verdict.VERIFIED
