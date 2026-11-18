"""The wrapper driving agents other than Codex: presets, templates, text replies.

A small Python script stands in for the agent CLI, so these run anywhere.
The real CLIs are driven in tests/test_generic_live.py.
"""

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from theustadlib.agents import PRESETS
from theustadlib.claims import STATUS_INSTRUCTION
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
    assert first == ["--tamper", "Fix the parser.\n\n" + STATUS_INSTRUCTION]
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


def _running(pid):
    """Whether ``pid`` still runs.  A zombie does not: it has exited, and
    only waits for a parent to collect it, which a container's PID 1 may
    never do."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        if Path("/proc/self/stat").exists():
            return False
        listed = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
        return bool(listed) and not listed.startswith("Z")
    return state != "Z"


def test_a_background_process_the_agent_leaves_does_not_hold_the_round(tmp_path):
    # A dev server the agent starts inherits its stdout and keeps printing.
    # The round ends when the agent does; the server is stopped with it.
    agent = tmp_path / "agent.py"
    marker = tmp_path / "server.pid"
    agent.write_text(
        "import subprocess, sys\n"
        "server = subprocess.Popen([sys.executable, '-c', "
        "'import time\\nwhile True:\\n    print(\"tick\", flush=True)\\n    time.sleep(0.005)'])\n"
        f"open({str(marker)!r}, 'w').write(str(server.pid))\n"
        "print('The fix is complete and all tests pass.', flush=True)\n"
    )
    session = AgentSession(
        [sys.executable, str(agent)], None, tmp_path, 20, reply="text"
    )

    started = time.monotonic()
    result = session.start("task")

    assert time.monotonic() - started < 10
    assert not result.timed_out and result.exit_code == 0
    assert "The fix is complete" in result.last_agent_message
    if os.name == "posix":
        server = int(marker.read_text())
        for _ in range(100):
            if not _running(server):
                break
            time.sleep(0.05)
        else:
            pytest.fail("the agent's background process was left running")


def test_a_reply_with_no_line_breaks_is_still_bounded(tmp_path):
    # Minified JSON, or a progress line redrawn with \r: one line, no end.
    from theustadlib.session import TEXT_REPLY_LIMIT

    size = 5 * TEXT_REPLY_LIMIT
    session = AgentSession(
        [sys.executable, "-c",
         f"import sys; sys.stdout.write('x' * {size} + ' All tests pass.')"],
        None, tmp_path, 30, reply="text",
    )

    result = session.start("task")

    assert result.exit_code == 0
    assert len(result.last_agent_message) <= 2 * TEXT_REPLY_LIMIT
    assert result.last_agent_message.endswith("All tests pass.")
    assert all(len(line) <= TEXT_REPLY_LIMIT for line in result.non_json_tail)


@pytest.mark.skipif(os.name != "posix", reason="a new session is POSIX-only")
def test_a_process_that_escapes_the_group_is_not_read_after_the_round(tmp_path):
    # Group termination cannot stop it; the readers must stop instead, or
    # its output piles up in memory with nothing reading it.
    import threading

    marker = tmp_path / "daemon.pid"
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import subprocess, sys\n"
        "daemon = subprocess.Popen([sys.executable, '-c', "
        "'import time\\nwhile True:\\n    print(\"tick\", flush=True)\\n    time.sleep(0.005)'], "
        "start_new_session=True)\n"
        f"open({str(marker)!r}, 'w').write(str(daemon.pid))\n"
        "print('Done; all tests pass.', flush=True)\n"
    )
    from theustadlib import session as session_module

    def readers():
        # A running Thread still holds its target; the readers run this one.
        return [
            thread for thread in threading.enumerate()
            if getattr(thread, "_target", None) is session_module._read_lines
        ]

    session = AgentSession([sys.executable, str(agent)], None, tmp_path, 20, reply="text")
    try:
        result = session.start("task")
        assert "all tests pass" in result.last_agent_message
        for _ in range(100):
            if not readers():
                break
            time.sleep(0.05)
        assert not readers(), readers()
    finally:
        if marker.exists():
            try:
                os.kill(int(marker.read_text()), 9)
            except ProcessLookupError:
                pass



@pytest.mark.skipif(os.name != "posix", reason="a new session is POSIX-only")
def test_a_silent_process_that_escapes_the_group_does_not_keep_the_readers(tmp_path):
    # It holds both pipes open and never writes: a reader waiting for a line
    # would wait as long as it lives, and each round would leave two more.
    import threading

    from theustadlib import session as session_module

    marker = tmp_path / "daemon.pid"
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import subprocess, sys\n"
        "daemon = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'], "
        "start_new_session=True)\n"
        f"open({str(marker)!r}, 'w').write(str(daemon.pid))\n"
        "print('Done; all tests pass.', flush=True)\n"
    )

    def readers():
        return [
            thread for thread in threading.enumerate()
            if getattr(thread, "_target", None) is session_module._read_lines
        ]

    session = AgentSession([sys.executable, str(agent)], None, tmp_path, 20, reply="text")
    try:
        result = session.start("task")
        assert "all tests pass" in result.last_agent_message
        for _ in range(60):
            if not readers():
                break
            time.sleep(0.05)
        assert not readers(), readers()
    finally:
        if marker.exists():
            try:
                os.kill(int(marker.read_text()), 9)
            except ProcessLookupError:
                pass


def test_lines_are_split_as_text_mode_split_them(monkeypatch):
    # The pipes are read as bytes, so a reader can stop while they are
    # silent; the lines must still be what text mode gave: \r\n and \r as
    # \n, a character split across reads kept whole, bad bytes replaced.
    import io
    import random

    from theustadlib import session as module

    random.seed(7)
    pieces = [b"a", b"\n", b"\r", b"\r\n", "\u00e9".encode(), "\u20ac".encode(), b"\xff", b"\xe2\x82"]
    for _ in range(2000):
        data = b"".join(random.choice(pieces) for _ in range(random.randint(0, 30)))
        cuts = sorted(random.sample(range(len(data) + 1), k=min(len(data) + 1, 4)))
        chunks = [data[a:b] for a, b in zip([0, *cuts], [*cuts, len(data)]) if data[a:b]]
        limit = random.choice([-1, 1, 3, 8])
        text = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace")
        expected = list(iter(lambda: text.readline(limit), ""))
        monkeypatch.setattr(module, "_chunks", lambda stream, stop: iter(chunks))

        assert list(module._split_lines(None, limit, None)) == expected, (data, chunks, limit)

def test_a_flood_of_output_keeps_its_last_words(tmp_path):
    # Backpressure must not cost the reply: the claim comes last.
    session = AgentSession(
        [sys.executable, "-c",
         "import sys\n"
         "for i in range(200000):\n"
         "    sys.stdout.write(f'line {i}\\n')\n"
         "sys.stdout.write('The fix is complete and all tests pass.\\n')"],
        None, tmp_path, 60, reply="text",
    )

    result = session.start("task", on_line=lambda line: None)

    assert result.exit_code == 0
    assert result.last_agent_message.endswith("The fix is complete and all tests pass.")


def test_a_noisy_agent_waits_for_the_wrapper_instead_of_filling_memory(tmp_path, monkeypatch):
    # The readers may get ahead of a slow sink by at most the queue's size;
    # beyond that they wait, and so does the agent's next write.
    import queue
    import types

    from theustadlib import session as module

    sizes = []

    class Recording(queue.Queue):
        def put(self, item, block=True, timeout=None):
            super().put(item, block, timeout)
            sizes.append(self.qsize())

    monkeypatch.setattr(module, "QUEUE_LINES", 8)
    monkeypatch.setattr(
        module, "queue",
        types.SimpleNamespace(Queue=Recording, Empty=queue.Empty, Full=queue.Full),
    )
    session = AgentSession(
        [sys.executable, "-c",
         "import sys\n"
         "for i in range(20000):\n"
         "    sys.stdout.write(f'line {i}\\n')\n"
         "sys.stdout.write('Done; all tests pass.\\n')"],
        None, tmp_path, 60, reply="text",
    )

    result = session.start("task", on_line=lambda line: time.sleep(0.0001))

    assert max(sizes) <= 8
    assert result.last_agent_message.endswith("Done; all tests pass.")


def test_a_slow_handler_still_gets_the_agents_last_words(tmp_path, monkeypatch):
    # The agent exits with thousands of lines still in its pipe.  Handling
    # them is not waiting for them: however long that takes, the reply,
    # which comes last, is read.
    from theustadlib import session as module

    monkeypatch.setattr(module, "SETTLE_SECONDS", 0.3)
    session = AgentSession(
        [sys.executable, "-c",
         "import sys\n"
         "for i in range(3000):\n"
         "    sys.stdout.write(f'line {i}\\n')\n"
         "sys.stdout.write('Done; all tests pass.\\n')"],
        None, tmp_path, 60, reply="text",
    )

    result = session.start("task", on_line=lambda line: time.sleep(0.001))

    assert result.exit_code == 0
    assert result.last_agent_message.endswith("Done; all tests pass.")


@pytest.mark.skipif(os.name != "posix", reason="a new session is POSIX-only")
def test_a_process_that_escapes_the_group_and_floods_does_not_hold_the_round(
    tmp_path, monkeypatch
):
    # It never pauses, and its lines are handled more slowly than it writes
    # them, so the wrapper never waits for one: what it has written runs out.
    import threading

    from theustadlib import session as module

    monkeypatch.setattr(module, "SETTLE_CHARS", 5_000)
    marker = tmp_path / "daemon.pid"
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import subprocess, sys\n"
        "daemon = subprocess.Popen([sys.executable, '-c', "
        "'while True:\\n    print(\"tick\", flush=True)'], start_new_session=True)\n"
        f"open({str(marker)!r}, 'w').write(str(daemon.pid))\n"
        "print('Done; all tests pass.', flush=True)\n"
    )
    session = AgentSession([sys.executable, str(agent)], None, tmp_path, 20, reply="text")
    results = []
    round_ = threading.Thread(
        target=lambda: results.append(
            session.start("task", on_line=lambda line: time.sleep(0.001))
        ),
        daemon=True,
    )
    try:
        round_.start()
        round_.join(timeout=30)
        assert not round_.is_alive(), "the round was still reading the flood"
        assert results[0].exit_code == 0
    finally:
        if marker.exists():
            try:
                os.kill(int(marker.read_text()), 9)
            except ProcessLookupError:
                pass


def test_the_wrapper_refuses_an_audit_chain_inside_the_repository(world):
    tmp_path, repo, agent = world
    log = tmp_path / "calls.json"

    completed = _wrapper(
        tmp_path, repo, "--agent", "custom", "--cmd", _command(agent, log, "{task}"),
        "--log", str(repo / "tests" / "logs"),
    )

    assert completed.returncode == 2
    assert "log_dir must be outside the repository" in completed.stderr
    assert not log.exists()
