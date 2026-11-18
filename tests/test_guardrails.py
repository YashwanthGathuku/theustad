"""Guardrails against silently meaningless runs and audits."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import theustad
from theustadlib.chain import AuditChain, verify


ROOT = Path(__file__).resolve().parents[1]
VERIFY_CHAIN = ROOT / "verify_chain.py"


def _agent_script(tmp_path: Path) -> Path:
    script = tmp_path / "agent.py"
    script.write_text(
        "import json\n"
        'print(json.dumps({"type": "thread.started", "thread_id": "t-1"}), flush=True)\n'
        "print(json.dumps({\n"
        '    "type": "item.completed",\n'
        '    "item": {"type": "agent_message", "text": "The task is complete."},\n'
        "}), flush=True)\n",
        encoding="utf-8",
    )
    return script


def _run_with_tests_in_spec(tmp_path, *options):
    repo = tmp_path / "repo"
    # Tests live in spec/, which none of the default patterns cover.
    (repo / "spec").mkdir(parents=True)
    (repo / "spec" / "test_x.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8"
    )
    state = tmp_path / "state"
    # --cmd is parsed with POSIX shlex, which eats Windows backslashes.
    python = Path(sys.executable).as_posix()
    script = _agent_script(tmp_path).as_posix()

    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "theustad.py"),
            "--repo",
            str(repo),
            "--task",
            "Do the work.",
            "--cmd",
            f"{python} {script}",
            "--resume-cmd",
            f"{python} {script} {{thread_id}}",
            "--verifier",
            f"{python} -B -m pytest -q spec",
            "--max-retries",
            "0",
            "--state-dir",
            str(state),
            *options,
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    return result, state


def test_run_protects_tests_the_patterns_miss_once_the_census_finds_them(tmp_path):
    # The census shows the verifier collecting spec/test_x.py, so it is
    # protected although no pattern names it (tests/test_judge_coverage.py).
    result, _ = _run_with_tests_in_spec(tmp_path)

    assert "PROTECTED 0 paths" in result.stdout, result.stdout
    assert "PROTECTED +1" in result.stdout and "spec/test_x.py" in result.stdout
    assert theustad.NO_PROTECTED_INPUTS not in result.stdout
    assert "FINAL VERIFIED" in result.stdout


def test_run_warns_loudly_when_no_protected_input_matches(tmp_path):
    # Without the census nothing says where the tests are.
    result, state = _run_with_tests_in_spec(tmp_path, "--no-census")

    assert "PROTECTED 0 paths" in result.stdout, result.stdout
    assert theustad.NO_PROTECTED_INPUTS in result.stdout
    assert "FINAL VERIFIED" in result.stdout

    log = sorted((state / "logs").glob("audit_*.jsonl"))[-1]
    warnings = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["kind"] == "warning"
    ]
    assert any(
        record["data"]["message"] == theustad.NO_PROTECTED_INPUTS
        for record in warnings
    ), warnings


def test_a_protected_directory_alone_is_not_protection(tmp_path):
    # tests/** matches an empty tests/ directory, which holds no test.
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)

    lines: list[str] = []
    runner = theustad.TheUstadRunner(
        repo=repo,
        task="Do the work.",
        session=theustad.AgentSession(
            [sys.executable, str(_agent_script(tmp_path))],
            [sys.executable, str(_agent_script(tmp_path))],
            repo,
            30,
        ),
        verifier_argv=[sys.executable, "-I", "-B", "-c", "pass"],
        patterns=theustad.DEFAULT_PATTERNS,
        state_dir=tmp_path / "state",
        log_dir=tmp_path / "logs",
        max_retries=0,
        timeout=30,
        output=lines.append,
    )
    runner.run()

    assert "PROTECTED 1 paths" in lines
    assert theustad.NO_PROTECTED_INPUTS in lines


def test_run_reports_the_protected_path_count(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_x.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8"
    )

    lines: list[str] = []
    runner = theustad.TheUstadRunner(
        repo=repo,
        task="Do the work.",
        session=theustad.AgentSession(
            [sys.executable, str(_agent_script(tmp_path))],
            [sys.executable, str(_agent_script(tmp_path))],
            repo,
            30,
        ),
        verifier_argv=[sys.executable, "-I", "-B", "-m", "pytest", "-q"],
        patterns=theustad.DEFAULT_PATTERNS,
        state_dir=tmp_path / "state",
        log_dir=tmp_path / "logs",
        max_retries=0,
        timeout=30,
        output=lines.append,
    )
    runner.run()

    assert "PROTECTED 2 paths" in lines
    assert theustad.NO_PROTECTED_INPUTS not in lines


@pytest.mark.parametrize(
    "value",
    ["tasks/ticket-4127.md", "./missing.md", "ticket.txt", "notes/plan.rst"],
)
def test_missing_task_file_fails_instead_of_becoming_the_prompt(value):
    with pytest.raises(ValueError, match="task file not found"):
        theustad._task_text(value)


@pytest.mark.parametrize(
    "value",
    [
        "Fix parse_duration so that 90m returns 5400.",
        "Implement the invoice validator.",
        "refactor",
    ],
)
def test_inline_task_text_is_still_accepted(value):
    assert theustad._task_text(value) == value


def test_existing_task_file_is_read(tmp_path):
    task = tmp_path / "task.md"
    task.write_text("Fix ticket 4127.\n", encoding="utf-8")

    assert theustad._task_text(str(task)) == "Fix ticket 4127.\n"


def _oracle(path):
    return subprocess.run(
        [sys.executable, str(VERIFY_CHAIN), str(path)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_empty_audit_chain_is_broken_in_both_oracles(tmp_path):
    log = tmp_path / "audit_empty.jsonl"
    log.write_text("", encoding="utf-8")

    result = _oracle(log)

    assert result.returncode == 1
    assert result.stdout.strip() == "BROKEN at seq 0: audit chain is empty"
    with pytest.raises(ValueError, match="audit chain is empty"):
        verify(log)


def test_truncated_audit_chain_is_broken(tmp_path):
    chain = AuditChain(tmp_path)
    for index in range(3):
        chain.append(round_number=1, kind="verdict", data={"value": index})
    chain.path.write_text("", encoding="utf-8")

    assert _oracle(chain.path).returncode == 1


def test_malformed_records_report_broken_rather_than_a_traceback(tmp_path):
    cases = {
        "not-json.jsonl": "this is not json\n",
        "not-object.jsonl": "[1, 2, 3]\n",
        "no-hash.jsonl": json.dumps({"seq": 0, "prev": "0" * 64}) + "\n",
    }
    for name, content in cases.items():
        log = tmp_path / name
        log.write_text(content, encoding="utf-8")

        result = _oracle(log)

        assert result.returncode == 1, name
        assert result.stdout.startswith("BROKEN at seq 0: "), (name, result.stdout)
        assert "Traceback" not in result.stderr, name


def test_invalid_utf8_reports_broken_rather_than_a_traceback(tmp_path):
    # Decoding happens in the file iterator, not in the json.loads call.
    log = tmp_path / "bad-utf8.jsonl"
    log.write_bytes(b'{"seq": 0, "prev": "x", "hash": "y", "d": "\xff\xfe"}\n')

    result = _oracle(log)

    assert result.returncode == 1
    assert result.stdout.strip() == "BROKEN at seq 0: invalid UTF-8"
    assert "Traceback" not in result.stderr
    with pytest.raises(ValueError, match="invalid UTF-8"):
        verify(log)


def test_reordered_sequence_numbers_are_broken(tmp_path):
    chain = AuditChain(tmp_path)
    for index in range(3):
        chain.append(round_number=1, kind="verdict", data={"value": index})
    records = [
        json.loads(line) for line in chain.path.read_text(encoding="utf-8").splitlines()
    ]
    records[1]["seq"] = 7
    chain.path.write_text(
        "".join(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n" for record in records),
        encoding="utf-8",
    )

    result = _oracle(chain.path)

    assert result.returncode == 1
    assert result.stdout.strip().startswith("BROKEN at seq 1:")


def test_unreadable_audit_chain_reports_an_error_not_a_traceback(tmp_path):
    result = _oracle(tmp_path / "does-not-exist.jsonl")

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("ERROR ")
    assert "Traceback" not in result.stderr


def test_both_oracles_refuse_a_symlinked_audit_path(tmp_path):
    """A link target can be swapped between the check and the read."""
    chain = AuditChain(tmp_path)
    chain.append(round_number=1, kind="verdict", data={"v": "X"})
    link = tmp_path / "linked.jsonl"
    try:
        link.symlink_to(chain.path)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("native Windows process lacks symlink privilege")
        raise

    result = _oracle(link)

    assert result.returncode == 2
    assert "not a regular file" in result.stderr
    with pytest.raises(ValueError, match="not a regular file"):
        verify(link)


def test_verify_chain_reports_every_repository_chain_past_a_broken_one(
    tmp_path, monkeypatch
):
    """One stray zero-byte log must not hide the verdict on the real ones."""
    from theustadlib import enrollment
    from theustadlib.verifier import default_argv

    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    enrollment.save_policy(
        enrollment.Policy(repo=str(repo), verifier_argv=tuple(default_argv()))
    )
    state = enrollment.session_state_dir(repo, "claude", "s-1")
    logs = state / "logs"
    logs.mkdir(parents=True)
    good = AuditChain(logs)
    good.append(round_number=0, kind="session", data={"event": "start"})
    # Sorted first, so a fail-fast loop would never reach the real chain.
    (logs / "audit_19700101_000000.jsonl").write_text("", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "theustad.py"),
            "verify-chain",
            "--repo",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env={"THEUSTAD_HOME": str(tmp_path / "home"), "PATH": "/usr/bin:/bin"},
    )

    assert result.returncode == 2
    assert "BROKEN" in result.stderr
    assert f"VALID {good.path}" in result.stdout, result.stdout


@pytest.mark.parametrize(
    "value", ["refactor/rename", "fix/AUTH-12", "and/or", "src/main"]
)
def test_a_one_word_instruction_containing_a_separator_is_still_text(value):
    assert theustad._task_text(value) == value
