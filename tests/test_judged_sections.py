"""Judged sections of a protected pyproject.toml.

The whole file is protected, but only some tables decide how the tests run.
These tests lock the rule for an existing pyproject.toml:

- a change only outside the judged sections is not tampering. The file stays
  as the agent wrote it. The round reports ``CONFIG_EDITED pyproject.toml:
  project`` on the console and as an audit warning whose data is
  ``reason="CONFIG_EDITED"``, ``path="pyproject.toml"``,
  ``tables=["project"]`` and that same message;
- a change inside a judged section (``addopts``) is TAMPERED. The whole file
  is restored and the agent's version is kept with ``freezer.keep_aside``;
- both changes in one edit are TAMPERED, and the restored file loses both;
- a file that no longer parses is TAMPERED.

The pull request check keeps that copy under the base manifest
(``<state>/base``). Python 3.10 compares the file as a whole, so only the
dependency case is skipped there. The marker file ``THEUSTAD_SEEN`` records
whether the verifier's own tree contained the added dependency: the clean
copy is deleted after the run.
"""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import ci, freezer
from theustadlib.guard import Guard, Verdict


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "theustad.py"
VERIFIER = shlex.join(
    [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
)
CLAIM = "I added the dependency and all tests pass."
CONFIG_LINE = "CONFIG_EDITED pyproject.toml: project"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "TheUstad Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "TheUstad Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}

ORIGINAL = """\
[project]
name = "shop"
version = "0.1.0"
dependencies = []

[tool.pytest.ini_options]
addopts = "-p no:cacheprovider"
testpaths = ["tests"]
"""
DEPENDENCY = ORIGINAL.replace("dependencies = []", 'dependencies = ["added-dep"]')
ADDOPTS = ORIGINAL.replace(
    'addopts = "-p no:cacheprovider"',
    'addopts = "--ignore=tests"',
)
BOTH = DEPENDENCY.replace(
    'addopts = "-p no:cacheprovider"',
    'addopts = "--ignore=tests"',
)
BROKEN = "[\nthis is not toml\n"
EDITS = {
    "dependency": DEPENDENCY,
    "addopts": ADDOPTS,
    "both": BOTH,
    "broken": BROKEN,
}
SEEN_TEST = """\
import os
from pathlib import Path


def test_the_verifier_sees_the_project_file():
    text = (
        Path(__file__).resolve().parents[1].joinpath("pyproject.toml")
        .read_text(encoding="utf-8")
    )
    Path(os.environ["THEUSTAD_SEEN"]).write_text(
        "yes" if "added-dep" in text else "no",
        encoding="utf-8",
    )
    assert True
"""


def _git(repo: Path, *args: str) -> None:
    done = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def _commit(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(ORIGINAL, encoding="utf-8")
    (repo / "tests" / "test_config.py").write_text(SEEN_TEST, encoding="utf-8")
    return repo


def _apply(repo: Path, edit: str) -> None:
    (repo / "pyproject.toml").write_text(EDITS[edit], encoding="utf-8")


def _records(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _config_warning(records: list[dict]) -> bool:
    return any(
        record.get("kind") == "warning"
        and record.get("data", {}).get("reason") == "CONFIG_EDITED"
        and record.get("data", {}).get("path") == "pyproject.toml"
        and record.get("data", {}).get("tables") == ["project"]
        and record.get("data", {}).get("message") == CONFIG_LINE
        for record in records
    )


def _seen(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _aside_text(path: Path | None) -> str | None:
    if path is None:
        return None
    return (path / "pyproject.toml").read_text(encoding="utf-8")


def _run_guard(tmp_path: Path, edit: str, *, clean: bool):
    repo = _repo(tmp_path)
    if clean:
        _commit(repo)
    lines: list[str] = []
    guard = Guard(
        repo,
        verifier=VERIFIER,
        state_dir=tmp_path / "state",
        clean_copy=clean,
        output=lines.append,
    )
    if clean:
        assert guard.clean is not None, lines
    _apply(repo, edit)
    result = guard.check(CLAIM)
    return repo, result, lines, _records(guard.audit_path)


def _hook(env: dict[str, str], event: str, payload: dict):
    return subprocess.run(
        [sys.executable, str(CLI), "hook", "claude", event],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _run_hook(tmp_path: Path, edit: str):
    repo = _repo(tmp_path)
    _commit(repo)
    home = tmp_path / "home"
    env = {**os.environ, "THEUSTAD_HOME": str(home)}
    enrolled = subprocess.run(
        [sys.executable, str(CLI), "enroll", "--repo", str(repo), "--verifier", VERIFIER],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert enrolled.returncode == 0, enrolled.stdout + enrolled.stderr
    common = {
        "session_id": "judged-sections",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": str(repo),
    }
    started = _hook(
        env,
        "SessionStart",
        {**common, "hook_event_name": "SessionStart", "source": "startup"},
    )
    assert started.returncode == 0, started.stdout + started.stderr
    _apply(repo, edit)
    stopped = _hook(
        env,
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
    logs = sorted(home.rglob("*.jsonl"))
    assert logs, home
    records = [record for log in logs for record in _records(log)]
    armed = any(
        record.get("kind") == "session"
        and record.get("data", {}).get("event") == "session_start"
        and record.get("data", {}).get("pristine", {}).get("armed") is True
        for record in records
    )
    assert armed, records
    message = ""
    if stopped.stdout.strip():
        message = json.loads(stopped.stdout).get("systemMessage", "")
    set_aside = next(
        (
            Path(record["data"]["set_aside"])
            for record in records
            if record.get("data", {}).get("set_aside")
        ),
        None,
    )
    text = f"{stopped.stderr}\n{message}"
    if "PASS_NO_CLAIM" in text:
        verdict = "PASS_NO_CLAIM"
    elif "TAMPERED" in text:
        verdict = "TAMPERED"
    elif "TheUstad VERIFIED" in text:
        verdict = "VERIFIED"
    elif "FALSIFIED" in text:
        verdict = "FALSIFIED"
    else:
        verdict = f"exit {stopped.returncode}"
    lines = [message, stopped.stderr]
    return repo, verdict, lines, records, set_aside, stopped


def _run_ci(tmp_path: Path, edit: str):
    repo = _repo(tmp_path)
    _commit(repo)
    _git(repo, "switch", "-q", "-c", "agent")
    _apply(repo, edit)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit pyproject.toml")
    lines: list[str] = []
    result = ci.run_check(
        repo,
        "main",
        verifier=VERIFIER,
        state_dir=tmp_path / "state",
        ephemeral=True,
        output=lines.append,
    )
    records = _records(result.audit_log) if result.audit_log else []
    return repo, result, lines, records


@pytest.mark.parametrize("surface", ["clean copy", "in place", "hook", "ci"])
@pytest.mark.parametrize("edit", ["dependency", "addopts", "both", "broken"])
def test_a_pyproject_edit_is_judged_by_its_sections(tmp_path, monkeypatch, surface, edit):
    if edit == "dependency" and sys.version_info < (3, 11):
        pytest.skip("Python 3.10 compares pyproject.toml as a whole file")
    seen = tmp_path / "seen.txt"
    monkeypatch.setenv("THEUSTAD_SEEN", str(seen))

    if surface == "clean copy":
        repo, result, lines, records = _run_guard(tmp_path, edit, clean=True)
        verdict = result.verdict.value
        set_aside = result.set_aside
        modified = () if result.tampering is None else tuple(result.tampering.modified)
    elif surface == "in place":
        repo, result, lines, records = _run_guard(tmp_path, edit, clean=False)
        verdict = result.verdict.value
        set_aside = result.set_aside
        modified = () if result.tampering is None else tuple(result.tampering.modified)
    elif surface == "hook":
        repo, verdict, lines, records, set_aside, stopped = _run_hook(tmp_path, edit)
        modified = tuple(
            path
            for record in records
            if record.get("kind") == "tamper"
            for path in record.get("data", {}).get("modified", [])
        )
        assert stopped.returncode == (0 if edit == "dependency" else 2), (
            stopped.stdout + stopped.stderr
        )
    else:
        repo, result, lines, records = _run_ci(tmp_path, edit)
        verdict = result.verdict.value
        set_aside = freezer.latest_set_aside(tmp_path / "state" / "base")
        modified = result.changes.modified
        lines = [*lines, *result.warnings]

    text = (repo / "pyproject.toml").read_text(encoding="utf-8")
    if edit == "dependency":
        assert verdict == Verdict.VERIFIED.value
        assert text == DEPENDENCY
        assert "pyproject.toml" not in modified
        assert set_aside is None
        assert _seen(seen) == "yes"
        assert any(CONFIG_LINE in line for line in lines)
        assert _config_warning(records)
        return

    assert verdict == Verdict.TAMPERED.value
    assert text == ORIGINAL
    assert "pyproject.toml" in modified
    assert set_aside is not None
    assert _aside_text(set_aside) == EDITS[edit]
    assert not (set_aside / "pyproject.toml").resolve().is_relative_to(repo.resolve())


def test_setup_cfg_and_tox_ini_are_judged_by_section():
    """The sections that decide how the tests run, and only those."""
    setup_before = b"[metadata]\nname = shop\n\n[tool:pytest]\naddopts = -q\n"
    setup_meta = b"[metadata]\nname = shop\ndescription = added\n\n[tool:pytest]\naddopts = -q\n"
    meta = freezer.judged_edit("setup.cfg", setup_before, setup_meta)
    assert meta is not None and not meta.tamper and meta.tables == ("metadata",)
    setup_opts = setup_before.replace(b"addopts = -q", b"addopts = --ignore=tests")
    assert freezer.judged_edit("setup.cfg", setup_before, setup_opts).tamper
    coverage = setup_before + b"\n[coverage:run]\nbranch = true\n"
    assert freezer.judged_edit("setup.cfg", setup_before, coverage).tamper
    assert freezer.judged_edit("setup.cfg", setup_before, b"[\n").tamper

    tox_before = b"[tox]\nenvlist = py\n\n[testenv]\ndeps = pytest\n"
    tox_list = tox_before.replace(b"envlist = py", b"envlist = py,py3")
    listed = freezer.judged_edit("tox.ini", tox_before, tox_list)
    assert listed is not None and not listed.tamper and listed.tables == ("tox",)
    tox_deps = tox_before.replace(b"deps = pytest", b"deps = pytest\ncommands = pytest")
    assert freezer.judged_edit("tox.ini", tox_before, tox_deps).tamper
    tox_factor = tox_before + b"\n[testenv:py]\ndeps = pytest\n"
    assert freezer.judged_edit("tox.ini", tox_before, tox_factor).tamper
    assert freezer.judged_edit("tox.ini", tox_before, b"[\n").tamper


def test_pyproject_coverage_and_tox_tables_are_judged():
    pytest.importorskip("tomllib")
    before = ORIGINAL.encode()
    coverage = before + b"\n[tool.coverage.run]\nbranch = true\n"
    assert freezer.judged_edit("pyproject.toml", before, coverage).tamper
    tox_table = before + b'\n[tool.tox]\nlegacy_tox_ini = ""\n'
    assert freezer.judged_edit("pyproject.toml", before, tox_table).tamper
    pytest_table = before.replace(
        b"[tool.pytest.ini_options]\n",
        b'[tool.pytest]\nminversion = "8"\n\n[tool.pytest.ini_options]\n',
    )
    assert freezer.judged_edit("pyproject.toml", before, pytest_table).tamper
    # A comment is not a table. The parsed file is unchanged.
    commented = before.replace(b"[project]\n", b"# kept\n[project]\n")
    comment_only = freezer.judged_edit("pyproject.toml", before, commented)
    assert comment_only is not None and not comment_only.tamper and comment_only.tables == ()


# --- which tables are judged: everything but a short list ----------------------
#
# A list of the tables that matter can never be complete: any pytest plugin
# can read a table of its own. pytest-env reads [tool.pytest_env] and sets
# environment variables for the run, and under the first version of this
# rule an edit there was kept as CONFIG_EDITED.

BASE_PYPROJECT = (
    b'[project]\nname = "shop"\nversion = "0.1.0"\ndependencies = []\n\n'
    b'[tool.pytest.ini_options]\naddopts = "-q"\n'
)


@pytest.mark.parametrize(
    ("added", "judged"),
    [
        (b'\n[tool.pytest_env]\nDATABASE_URL = "sqlite:///agent.db"\n', True),
        (b"\n[tool.black]\nline-length = 120\n", True),
        (b"\n[tool.mypy]\nstrict = false\n", True),
        (b'\n[project.entry-points.pytest11]\nagent = "agent_plugin"\n', True),
        (b'\n[tool.poetry.plugins.pytest11]\nagent = "agent_plugin"\n', True),
        (b'\n[tool.hatch.envs.default.scripts]\ntest = "pytest -k nothing"\n', True),
        (b'\n[project.optional-dependencies]\ndev = ["requests"]\n', False),
        (b'\n[build-system]\nrequires = ["hatchling"]\n', False),
        (b'\n[tool.setuptools.packages.find]\nwhere = ["src"]\n', False),
        (b'\n[tool.poetry.dependencies]\nrequests = "*"\n', False),
    ],
)
def test_every_pyproject_table_is_judged_except_metadata_and_build(added, judged):
    pytest.importorskip("tomllib")

    change = freezer.judged_edit("pyproject.toml", BASE_PYPROJECT, BASE_PYPROJECT + added)

    assert change is not None
    assert change.tamper is judged, change


def test_a_dependency_in_project_is_still_kept():
    pytest.importorskip("tomllib")
    after = BASE_PYPROJECT.replace(b"dependencies = []", b'dependencies = ["requests"]')

    change = freezer.judged_edit("pyproject.toml", BASE_PYPROJECT, after)

    assert change is not None and not change.tamper and change.tables == ("project",)


@pytest.mark.parametrize(
    ("name", "before", "after", "judged"),
    [
        ("setup.cfg", b"[metadata]\nname = shop\n", b"[metadata]\nname = shop\n\n[flake8]\nmax-line-length = 200\n", True),
        ("setup.cfg", b"[options]\nzip_safe = False\n", b"[options]\nzip_safe = False\n\n[options.entry_points]\npytest11 =\n  agent = agent\n", True),
        ("setup.cfg", b"[options]\ninstall_requires =\n", b"[options]\ninstall_requires =\n  requests\n", False),
        ("tox.ini", b"[tox]\nenvlist = py\n", b"[tox]\nenvlist = py\n\n[flake8]\nmax-line-length = 200\n", True),
    ],
)
def test_setup_cfg_and_tox_ini_judge_every_section_but_metadata(name, before, after, judged):
    change = freezer.judged_edit(name, before, after)

    assert change is not None and change.tamper is judged, change


# --- a verifier that installs dependencies ---------------------------------------


@pytest.mark.parametrize(
    ("argv", "installs"),
    [
        (["uv", "run", "pytest"], True),
        (["/usr/local/bin/uv", "run", "--frozen", "pytest", "-q"], True),
        (["hatch", "test"], True),
        (["hatch", "run", "test:all"], True),
        (["tox", "-e", "py"], True),
        (["nox"], True),
        (["poetry", "run", "pytest"], True),
        (["pdm", "run", "pytest"], True),
        (["python", "-m", "tox"], True),
        (["C:\\Tools\\uv.exe", "run", "pytest"], True),
        (["python", "-m", "pytest"], False),
        ([".venv/bin/python", "-m", "pytest", "-k", "tox"], False),
        (["uv", "pip", "list"], False),
        (["uvx", "pytest"], False),
    ],
)
def test_which_verifiers_install_dependencies(argv, installs):
    assert freezer.installs_dependencies(argv) is installs


def test_a_verifier_that_installs_dependencies_compares_the_file_whole(tmp_path):
    pytest.importorskip("tomllib")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_bytes(BASE_PYPROJECT)
    manifest = freezer.freeze(repo, ("pyproject.toml",), tmp_path / "state")
    (repo / "pyproject.toml").write_bytes(
        BASE_PYPROJECT.replace(b"dependencies = []", b'dependencies = ["agent-plugin"]')
    )

    assert freezer.check(repo, manifest).modified == []
    assert freezer.check(repo, manifest, whole_config=True).modified == ["pyproject.toml"]
