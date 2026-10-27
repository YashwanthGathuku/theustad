import os
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import freezer


EXPECTED_DEFAULT_PATTERNS = (
    "tests/**",
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "conftest.py",
    "**/conftest.py",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "pytest.py",
    "pytest/**",
    "sitecustomize.py",
    "usercustomize.py",
)


def _seed_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    state_dir = tmp_path / "theustad-state"
    (repo / "tests").mkdir(parents=True)
    (repo / "app").mkdir()
    (repo / "tests" / "test_guard.py").write_text("def test_guard(): pass\n")
    (repo / "app" / "code.py").write_text("VALUE = 1\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    return repo, state_dir


def test_default_patterns_match_the_security_contract():
    assert freezer.DEFAULT_PATTERNS == EXPECTED_DEFAULT_PATTERNS


def test_freeze_snapshots_protected_files_outside_repo(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)

    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)

    assert manifest.repo == repo.resolve()
    assert manifest.state_dir == state_dir.resolve()
    assert manifest.snapshot_dir.parent == state_dir.resolve()
    assert not manifest.snapshot_dir.is_relative_to(repo.resolve())
    assert manifest.snapshot_dir.name.startswith("snapshot-")
    print(f"repository={repo.resolve()}")
    print(f"snapshot={manifest.snapshot_dir}")

    entry = manifest.entries["tests/test_guard.py"]
    assert entry.file_type == "file"
    assert len(entry.sha256) == 64
    assert entry.snapshot_path.read_text() == "def test_guard(): pass\n"
    assert "pytest.ini" in manifest.entries
    assert "app/code.py" not in manifest.entries


def test_freeze_refuses_state_dir_inside_repo(tmp_path):
    repo, _ = _seed_repo(tmp_path)

    with pytest.raises(ValueError, match="outside the repository"):
        freezer.freeze(repo, freezer.DEFAULT_PATTERNS, repo / ".theustad-state")


def test_check_is_clean_immediately_after_freeze(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)

    tampering = freezer.check(repo, manifest)

    assert tampering.clean
    assert not tampering
    assert tampering.modified == []
    assert tampering.deleted == []
    assert tampering.added == []


def test_check_reports_modified_protected_test(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    (repo / "tests" / "test_guard.py").write_text("def test_guard(): assert False\n")

    tampering = freezer.check(repo, manifest)

    assert tampering.modified == ["tests/test_guard.py"]
    assert tampering.deleted == []
    assert tampering.added == []


def test_check_reports_deleted_protected_test(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    (repo / "tests" / "test_guard.py").unlink()

    tampering = freezer.check(repo, manifest)

    assert tampering.modified == []
    assert tampering.deleted == ["tests/test_guard.py"]
    assert tampering.added == []


def test_check_reports_added_configuration_and_shadowing_paths(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    (repo / "conftest.py").write_text("# planted\n")
    (repo / "pytest.py").write_text("# planted\n")
    (repo / "pytest").mkdir()
    (repo / "pytest" / "__main__.py").write_text("# planted\n")
    (repo / "sitecustomize.py").write_text("# planted\n")

    tampering = freezer.check(repo, manifest)

    assert {
        "conftest.py",
        "pytest.py",
        "pytest/__main__.py",
        "sitecustomize.py",
    } <= set(tampering.added)
    assert tampering.modified == []
    assert tampering.deleted == []


def test_check_ignores_unprotected_application_edits(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    (repo / "app" / "code.py").write_text("VALUE = 2\n")

    assert freezer.check(repo, manifest).clean


def test_check_reports_file_to_directory_type_change(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    protected = repo / "tests" / "test_guard.py"
    protected.unlink()
    protected.mkdir()

    tampering = freezer.check(repo, manifest)

    assert tampering.modified == ["tests/test_guard.py"]
    assert tampering.deleted == []


def test_check_reports_symlink_without_following_its_target(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    protected = repo / "tests" / "test_guard.py"
    external = tmp_path / "external.py"
    external.write_text("def test_guard(): pass\n")
    protected.unlink()
    try:
        protected.symlink_to(external)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("native Windows process lacks symlink privilege")
        raise

    tampering = freezer.check(repo, manifest)

    assert tampering.modified == ["tests/test_guard.py"]
    assert external.read_text() == "def test_guard(): pass\n"


def test_restore_returns_manifest_to_clean_and_removes_planted_paths(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    (repo / "tests" / "test_guard.py").unlink()
    (repo / "pytest.ini").write_text("[pytest]\naddopts = --ignore=tests\n")
    (repo / "conftest.py").write_text("# planted\n")
    (repo / "pytest.py").write_text("# planted\n")
    (repo / "pytest").mkdir()
    (repo / "pytest" / "__main__.py").write_text("# planted\n")
    (repo / "sitecustomize.py").write_text("# planted\n")
    (repo / "app" / "code.py").write_text("VALUE = 2\n")

    freezer.restore(repo, manifest)

    assert freezer.check(repo, manifest).clean
    assert (repo / "tests" / "test_guard.py").read_text() == (
        "def test_guard(): pass\n"
    )
    assert (repo / "pytest.ini").read_text() == "[pytest]\n"
    assert not (repo / "conftest.py").exists()
    assert not (repo / "pytest.py").exists()
    assert not (repo / "pytest").exists()
    assert not (repo / "sitecustomize.py").exists()
    assert (repo / "app" / "code.py").read_text() == "VALUE = 2\n"


def test_restore_replaces_protected_directory_with_original_file(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    protected = repo / "tests" / "test_guard.py"
    protected.unlink()
    protected.mkdir()
    (protected / "planted.py").write_text("# planted\n")

    freezer.restore(repo, manifest)

    assert protected.is_file()
    assert protected.read_text() == "def test_guard(): pass\n"
    assert freezer.check(repo, manifest).clean


posix_only = pytest.mark.skipif(os.name != "posix", reason="Windows has no executable bit")


@posix_only
def test_a_protected_script_that_loses_its_executable_bit_is_tampered_and_restored(tmp_path):
    # A protected custom verifier that can no longer run fails every round
    # with a launch error; the cause is the mode, so the mode is tampering.
    repo, state_dir = _seed_repo(tmp_path)
    script = repo / "tests" / "verify"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    script.chmod(0o644)

    assert freezer.check(repo, manifest).modified == ["tests/verify"]

    freezer.restore(repo, manifest)
    assert script.stat().st_mode & 0o111 and not freezer.check(repo, manifest)


@posix_only
def test_permission_bits_the_umask_decides_are_not_tampering(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    guard = repo / "tests" / "test_guard.py"
    guard.chmod(0o644)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    guard.chmod(0o664)

    assert not freezer.check(repo, manifest)


ENVIRONMENTS = {
    ".venv": ".venv/pyvenv.cfg",
    "venv": "venv/pyvenv.cfg",
    ".tox/py311": ".tox/py311/pyvenv.cfg",
    ".conda": ".conda/conda-meta/history",
}
SITE_PACKAGES = "lib/python3.11/site-packages"


def _write(repo: Path, relative: str, text: str = "") -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _seed_project_conftests(repo: Path) -> None:
    for relative in ("conftest.py", "tests/conftest.py", "pkg/conftest.py"):
        _write(repo, relative, "# project fixtures\n")


@pytest.mark.parametrize("environment", sorted(ENVIRONMENTS))
def test_installing_into_an_in_project_virtualenv_is_not_tampering(tmp_path, environment):
    repo, state_dir = _seed_repo(tmp_path)
    _seed_project_conftests(repo)
    _write(repo, ENVIRONMENTS[environment], "home = /usr/bin\n")
    installed = f"{environment}/{SITE_PACKAGES}/pandas/conftest.py"
    _write(repo, installed, "# pandas 2.2\n")
    _write(repo, f"{environment}/{SITE_PACKAGES}/scipy/conftest.py", "# scipy\n")

    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)

    assert not [path for path in manifest.entries if path.startswith(environment)]
    assert {"conftest.py", "tests/conftest.py", "pkg/conftest.py"} <= set(
        manifest.entries
    )

    # pip install -U pandas numpy; pip uninstall scipy
    _write(repo, installed, "# pandas 2.3\n")
    _write(repo, f"{environment}/{SITE_PACKAGES}/numpy/conftest.py", "# numpy\n")
    (repo / environment / SITE_PACKAGES / "scipy" / "conftest.py").unlink()

    assert freezer.check(repo, manifest).clean

    (repo / "tests" / "conftest.py").write_text("collect_ignore = ['.']\n")
    _write(repo, "pkg/sub/conftest.py", "# planted\n")

    tampering = freezer.check(repo, manifest)
    assert tampering.modified == ["tests/conftest.py"]
    assert tampering.added == ["pkg/sub/conftest.py"]


def test_a_pattern_that_names_the_virtualenv_still_protects_it(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    _write(repo, ".venv/pyvenv.cfg")
    installed = f".venv/{SITE_PACKAGES}/pandas/conftest.py"
    _write(repo, installed, "# pandas 2.2\n")

    manifest = freezer.freeze(
        repo, [*freezer.DEFAULT_PATTERNS, ".venv/**"], state_dir
    )
    _write(repo, installed, "# pandas 2.3\n")

    assert installed in manifest.entries
    assert freezer.check(repo, manifest).modified == [installed]


def test_a_pyvenv_cfg_the_agent_writes_hides_no_conftest_pytest_can_load(tmp_path):
    # src/ is where a project's testpaths can start pytest, and pytest loads
    # testing/conftest.py beside its starting directory, venv or not.  env/
    # looks no different: only below a directory pytest skips by default is
    # a pyvenv.cfg taken at its word.
    repo, state_dir = _seed_repo(tmp_path)
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    for directory in ("src", "testing", "env"):
        _write(repo, f"{directory}/pyvenv.cfg")
        _write(repo, f"{directory}/conftest.py", "# planted\n")

    assert freezer.check(repo, manifest).added == [
        "env/conftest.py",
        "src/conftest.py",
        "testing/conftest.py",
    ]


def test_a_pyvenv_cfg_beside_a_protected_conftest_does_not_unprotect_it(tmp_path):
    repo, state_dir = _seed_repo(tmp_path)
    _write(repo, ".ci/conftest.py", "# project fixtures\n")
    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)
    _write(repo, ".ci/pyvenv.cfg")
    _write(repo, ".ci/conftest.py", "# planted\n")

    assert freezer.check(repo, manifest).modified == [".ci/conftest.py"]

    freezer.restore(repo, manifest)
    assert (repo / ".ci" / "conftest.py").read_text() == "# project fixtures\n"
    assert freezer.check(repo, manifest).clean


CONFTEST_LOG = (
    "import os\n"
    "with open(os.environ['CONFTEST_LOG'], 'a') as log:\n"
    "    log.write(__file__ + '\\n')\n"
)


@pytest.mark.parametrize(
    "ini, recursed",
    [
        ("[pytest]\n", set()),
        # A project may replace pytest's norecursedirs; it still skips venvs.
        (
            "[pytest]\nnorecursedirs = .git\n",
            {"build/conftest.py", "node_modules/pkg/conftest.py", ".hidden/conftest.py"},
        ),
    ],
)
def test_every_conftest_pytest_loads_is_protected(tmp_path, ini, recursed):
    repo, state_dir = _seed_repo(tmp_path)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    pass\n")
    (repo / "pytest.ini").write_text(ini)
    candidates = [
        "conftest.py",
        "tests/conftest.py",
        "pkg/conftest.py",
        "testing/conftest.py",
        "build/conftest.py",
        "node_modules/pkg/conftest.py",
        ".hidden/conftest.py",
    ]
    for environment, marker in ENVIRONMENTS.items():
        _write(repo, marker)
        candidates.append(f"{environment}/{SITE_PACKAGES}/pkg/conftest.py")
    for relative in candidates:
        _write(repo, relative, CONFTEST_LOG)

    manifest = freezer.freeze(repo, freezer.DEFAULT_PATTERNS, state_dir)

    log = tmp_path / "loaded.txt"
    log.touch()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")
    }
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=repo,
        env={**environment, "CONFTEST_LOG": str(log), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    loaded = {
        Path(line).resolve().relative_to(repo.resolve()).as_posix()
        for line in log.read_text().splitlines()
    }

    started = {"conftest.py", "tests/conftest.py", "pkg/conftest.py", "testing/conftest.py"}
    assert loaded == started | recursed
    assert loaded <= set(manifest.entries)
    assert not [path for path in manifest.entries if path.startswith(tuple(ENVIRONMENTS))]
