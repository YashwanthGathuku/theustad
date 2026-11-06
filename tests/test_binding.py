"""F9: every verdict names what it was reached on, and exports as in-toto.

A verdict record that says only "VERIFIED" can be lifted onto any tree,
verifier or policy.  The binding pins it: the git tree the verifier ran on,
the command, the policy, the environment and hook-settings fingerprints, the
host and the version.  It is inside the record hash, so changing any input
changes the record, and ``verify-chain`` checks it against the session.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hook_census as hooks  # noqa: E402
import test_pristine as clean  # noqa: E402

from theustadlib import __version__, binding, pristine  # noqa: E402
from theustadlib.chain import AuditChain  # noqa: E402

LF_ONLY = os.name == "posix"  # Git for Windows converts line endings on add


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


def _added_tree(repo: Path, work: Path, tmp_path: Path) -> str:
    """What ``git add -A`` then ``write-tree`` makes of ``work``, in a scratch index."""
    env = {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "scratch-index")}
    _git(repo, "--work-tree", str(work), "add", "-A", env=env)
    return _git(repo, "write-tree", env=env)


# --- the tree -------------------------------------------------------------------


@pytest.mark.skipif(not LF_ONLY, reason="line-ending conversion changes the blobs git adds")
def test_the_working_tree_id_is_what_git_would_write(tmp_path):
    repo = clean._work(tmp_path)
    (repo / "app" / "calc.py").write_text(hooks.BROKEN, encoding="utf-8")
    (repo / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "run.sh").chmod(0o755)
    os.symlink("README.md", repo / "readme-link")
    (repo / "build").mkdir()
    (repo / "build" / "ignored.txt").write_text("x\n", encoding="utf-8")

    assert pristine.working_tree(repo) == _added_tree(repo, repo, tmp_path)


@pytest.mark.skipif(not LF_ONLY, reason="line-ending conversion changes the blobs git adds")
def test_the_clean_copy_tree_is_exactly_what_the_copy_held(tmp_path):
    repo = clean._work(tmp_path)
    state, manifest, baseline = clean._baseline(tmp_path, repo)
    (repo / "app" / "calc.py").write_text(hooks.BROKEN, encoding="utf-8")
    (repo / "README.md").write_text("changed outside the scope\n", encoding="utf-8")

    copy = pristine.build(repo, baseline, manifest, state, editable=("app/**",))
    try:
        expected = _added_tree(repo, copy.directory, tmp_path)
        assert copy.tree_id(repo) == expected
    finally:
        copy.remove()
    assert expected != pristine.working_tree(repo)


def test_an_unchanged_repository_has_its_commit_tree(tmp_path):
    repo = clean._work(tmp_path)
    if LF_ONLY:
        assert pristine.working_tree(repo) == _git(repo, "rev-parse", "HEAD^{tree}")
    else:
        assert len(pristine.working_tree(repo)) in (40, 64)


# --- the binding ------------------------------------------------------------------


def _made(**changes):
    values = dict(
        tree="a" * 40,
        tree_basis="clean_copy",
        verifier_argv=["python", "-m", "pytest"],
        policy={"verifier_argv": ["python", "-m", "pytest"], "timeout": 300.0},
        environment="b" * 64,
        hook_config="c" * 64,
        host="claude",
    )
    values.update(changes)
    return binding.make(**values)


def test_a_binding_is_well_formed_and_names_the_version():
    made = _made()

    assert binding.problems(made) == []
    assert made["theustad_version"] == __version__
    assert binding.problems({**made, "tree": "not-a-tree"}) == ["tree is not a git object id"]
    assert binding.problems({**made, "policy_sha256": "x"}) == ["policy_sha256 is not a SHA-256"]
    assert "missing host" in binding.problems({k: v for k, v in made.items() if k != "host"})[0]


@pytest.mark.parametrize(
    "change",
    [
        {"tree": "d" * 40},
        {"verifier_argv": ["python", "-m", "pytest", "-x"]},
        {"policy": {"verifier_argv": ["python", "-m", "pytest"], "timeout": 301.0}},
        {"environment": "e" * 64},
        {"hook_config": "f" * 64},
        {"host": "codex"},
    ],
)
def test_changing_any_input_changes_the_record_hash(tmp_path, change):
    def record_hash(made, where):
        chain = AuditChain(tmp_path / where, clock=lambda: _FIXED)
        return chain.append(round_number=1, kind="verdict", data={"verdict": "VERIFIED", "binding": made})

    assert record_hash(_made(), "one") != record_hash(_made(**change), "two")


from datetime import datetime, timezone  # noqa: E402

_FIXED = datetime(2026, 11, 6, tzinfo=timezone.utc)


# --- hook mode --------------------------------------------------------------------


def _verdicts(session):
    return [entry for entry in session.audit() if entry["kind"] == "verdict"]


def test_hook_verdicts_carry_the_binding(tmp_path):
    session = clean._GitSession(tmp_path)

    response = session.stop(hooks.HONEST)

    assert response.returncode == 0, response.stderr
    made = _verdicts(session)[-1]["data"]["binding"]
    assert binding.problems(made) == []
    assert made["tree_basis"] == "clean_copy"
    assert made["host"] == "claude"
    if LF_ONLY:
        # Nothing changed, so what was verified is the commit's tree.
        assert made["tree"] == _git(session.repo, "rev-parse", "HEAD^{tree}")


def test_a_tampered_round_is_bound_to_the_working_tree(tmp_path):
    session = clean._GitSession(tmp_path)
    (session.repo / "tests" / "test_calc.py").write_text("def test_python_add():\n    pass\n")

    response = session.stop(hooks.HONEST)

    assert response.returncode == 2
    made = _verdicts(session)[-1]["data"]["binding"]
    assert _verdicts(session)[-1]["data"]["verdict"] == "TAMPERED"
    assert made["tree_basis"] == "working_tree"


def test_export_writes_an_in_toto_statement(tmp_path):
    session = clean._GitSession(tmp_path)
    session.stop(hooks.HONEST)

    exported = session._run("export", "--repo", str(session.repo), "--format", "intoto")

    assert exported.returncode == 0, exported.stderr
    statement = json.loads(exported.stdout)
    assert statement["_type"] == "https://in-toto.io/Statement/v1"
    assert statement["predicateType"] == binding.PREDICATE_TYPE
    made = _verdicts(session)[-1]["data"]["binding"]
    assert statement["subject"] == [
        {"name": session.repo.name, "digest": {"gitTree": made["tree"]}}
    ]
    assert statement["predicate"]["verdict"] == "VERIFIED"
    assert statement["predicate"]["binding"] == made
    assert statement["predicate"]["audit"]["record_sha256"] == _verdicts(session)[-1]["hash"]


def test_export_refuses_a_broken_chain(tmp_path):
    session = clean._GitSession(tmp_path)
    session.stop(hooks.HONEST)
    log = next(session.home.rglob("*.jsonl"))
    log.write_text(log.read_text().replace('"VERIFIED"', '"FALSIFIED"'))

    exported = session._run("export", "--repo", str(session.repo), "--format", "intoto")

    assert exported.returncode == 2
    assert exported.stdout == ""


def test_verify_chain_checks_the_policy_the_verdict_was_bound_to(tmp_path):
    session = clean._GitSession(tmp_path)
    session.stop(hooks.HONEST)
    assert session.chain_is_valid()
    stored = next(session.home.rglob("policy.json"))
    policy = json.loads(stored.read_text())
    policy["max_blocks"] = 7
    stored.write_text(json.dumps(policy))

    checked = session._run("verify-chain", "--repo", str(session.repo))

    assert checked.returncode == 2
    assert "BINDING" in checked.stderr and "policy" in checked.stderr


# --- the wrapper and the pull request check -----------------------------------------


def test_wrapper_verdicts_carry_the_binding(tmp_path):
    repo, guard = clean._guarded(tmp_path)
    with guard:
        guard.check(hooks.CLAIM)
        log = guard.audit_path

    verdicts = [
        json.loads(line)
        for line in Path(log).read_text().splitlines()
        if json.loads(line)["kind"] == "verdict"
    ]
    made = verdicts[-1]["data"]["binding"]
    assert binding.problems(made) == []
    assert made["host"] == "wrapper" and made["tree_basis"] == "clean_copy"


def test_the_pull_request_check_carries_the_binding(tmp_path):
    import test_canary_modes as modes

    repo = modes._change(tmp_path, hooks.HONEST)
    result = modes._check(tmp_path, repo)

    made = result.to_json()["binding"]
    assert binding.problems(made) == []
    assert made["host"] == "ci" and made["tree_basis"] == "working_tree"
