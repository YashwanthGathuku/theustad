"""The wrapper driving agents other than Codex: presets, templates, text replies.

A small Python script stands in for the agent CLI, so these run anywhere.
The real CLIs are driven in tests/test_generic_live.py.
"""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib.agents import PRESETS
from theustadlib.session import AgentSession


ROOT = Path(__file__).resolve().parents[1]

# Logs each call, deletes the protected test on the first, and replies on
# stdout.  Its stderr says something a claim detector would read as a claim.
AGENT = '''
import json, sys
from pathlib import Path
log = Path(sys.argv[1])
calls = json.loads(log.read_text()) if log.exists() else []
calls.append(sys.argv[2:])
log.write_text(json.dumps(calls))
print("debug: all tests pass", file=sys.stderr)
if len(calls) == 1 and "--tamper" in sys.argv:
    Path("tests/test_guard.py").unlink()
    print("I fixed the parser and all tests pass.")
elif "--quiet" in sys.argv:
    print("I looked at the parser.")
else:
    print("The fix is complete and all tests pass.")
'''


@pytest.fixture
def world(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    agent = tmp_path / "agent.py"
    agent.write_text(AGENT)
    return tmp_path, repo, agent


def _wrapper(tmp_path, repo, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "--repo", str(repo),
         "--task", "Fix the parser.", "--state-dir", str(tmp_path / "state"),
         "--max-retries", "2", *args],
        capture_output=True, text=True, check=False,
    )


def _command(agent, log, *extra):
    return shlex.join([sys.executable, str(agent), str(log), *extra])


def test_a_custom_agent_is_sent_back_with_the_task_and_the_findings(world):
    # With no resume command, the agent starts again: the task alone would
    # repeat the same work, the findings alone would lose the task.
    tmp_path, repo, agent = world
    log = tmp_path / "calls.json"

    completed = _wrapper(
        tmp_path, repo, "--agent", "custom",
        "--cmd", _command(agent, log, "--tamper", "{task}"),
    )

    assert "ROUND 1 TAMPERED" in completed.stdout, completed.stdout + completed.stderr
    assert "FINAL VERIFIED" in completed.stdout and completed.returncode == 0
    first, second = json.loads(log.read_text())
    assert first == ["--tamper", "Fix the parser."]
    assert second[-1].startswith("Fix the parser.")
    assert "tests/test_guard.py" in second[-1]
    assert (repo / "tests" / "test_guard.py").is_file()


def test_a_resume_template_continues_the_session_it_named(world):
    tmp_path, repo, agent = world
    log = tmp_path / "calls.json"

    completed = _wrapper(
        tmp_path, repo, "--agent", "custom",
        "--cmd", _command(agent, log, "--tamper", "--session", "{session}", "{task}"),
        "--resume-cmd", _command(agent, log, "--resume", "{session}", "{message}"),
    )

    assert "FINAL VERIFIED" in completed.stdout, completed.stdout + completed.stderr
    first, second = json.loads(log.read_text())
    assert first[2] == second[1]  # the same session id, chosen once
    assert second[0] == "--resume" and "tests/test_guard.py" in second[2]
    assert f"session {first[2]}" in completed.stdout


def test_a_text_reply_is_read_from_stdout_only(world):
    # The agent's stderr says "all tests pass"; its reply claims nothing.
    tmp_path, repo, agent = world
    log = tmp_path / "calls.json"

    completed = _wrapper(
        tmp_path, repo, "--agent", "custom", "--max-retries", "0",
        "--cmd", _command(agent, log, "--quiet", "{task}"),
    )

    assert "FINAL PASS_NO_CLAIM" in completed.stdout, completed.stdout


def test_custom_needs_a_command(world):
    tmp_path, repo, _ = world

    completed = _wrapper(tmp_path, repo, "--agent", "custom")

    assert completed.returncode == 2
    assert "--agent custom needs --cmd" in completed.stderr


def test_each_preset_names_the_task_the_findings_and_its_session():
    for preset in PRESETS.values():
        if preset.name in ("codex", "custom"):
            continue
        assert "{task}" in preset.start and "{message}" in preset.resume, preset.name
        assert "{session}" in preset.start and "{session}" in preset.resume, preset.name
        assert preset.reply == "text"
    assert PRESETS["codex"].reply == "codex-json"
    assert PRESETS["custom"].start == () and PRESETS["custom"].resume is None


def test_a_text_session_reports_its_own_session_id_as_the_thread(tmp_path):
    session = AgentSession(
        [sys.executable, "-c", "print('done')"], None, tmp_path, 30, reply="text"
    )

    result = session.start("task")

    assert result.thread_id == session.session_id
    assert result.last_agent_message == "done"


def test_the_codex_resume_still_appends_its_thread_id(tmp_path):
    # A Codex template that names no thread id gets it as an operand, as
    # before; a text agent's template is left as written.
    codex = AgentSession(["x"], ["codex", "exec", "resume"], tmp_path, 30)
    codex.thread_id = "thread-1"
    text = AgentSession(["x"], ["agent", "--continue"], tmp_path, 30, reply="text")
    seen = []
    for session in (codex, text):
        session._run = lambda argv, warnings, on_line: seen.append(argv)

    codex.resume("fix it")
    text.resume("fix it")

    assert seen == [
        ["codex", "exec", "resume", "thread-1", "fix it"],
        ["agent", "--continue", "fix it"],
    ]
