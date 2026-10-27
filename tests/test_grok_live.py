"""TheUstad's hooks under the real Grok Build CLI.

Grok runs TheUstad's own hooks from ~/.grok/hooks, and also the hooks in
~/.claude/settings.json (its Claude Code compatibility).  These run
`grok` against a local stand-in for a chat completions API, so they need the
Grok binary but no account: set THEUSTAD_GROK_BIN to the native binary (the
npm package unpacks it into ~/.grok/bin), or put `grok` on PATH.  Recorded
passing with grok 1.0.52 and 1.0.70.
"""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MOCK = Path(__file__).parent / "fixtures" / "copilot_mock_chat.py"
GROK = os.environ.get("THEUSTAD_GROK_BIN") or shutil.which("grok")
STANDIN = "\n# The stand-in model.\n"
RECORDED_WITH = (1, 0, 52)


def _grok_version():
    """The installed Grok's version, or None if it cannot be read."""
    if GROK is None:
        return None
    try:
        output = subprocess.run(
            [GROK, "--version"], capture_output=True, text=True, timeout=30, check=False
        ).stdout
        return tuple(int(part) for part in output.split()[1].split(".")[:3])
    except (OSError, IndexError, ValueError, subprocess.SubprocessError):
        return None


GROK_VERSION = _grok_version()

pytestmark = [
    pytest.mark.skipif(GROK is None, reason="Grok Build CLI not installed"),
    # Older Grok builds differ in how they load plugins and list sessions,
    # not only in the side requests they send (which _turns filters out).
    pytest.mark.skipif(
        GROK is not None and (GROK_VERSION is None or GROK_VERSION < RECORDED_WITH),
        reason=f"Grok Build older than {'.'.join(map(str, RECORDED_WITH))}, "
        "the version these tests were recorded with",
    ),
    pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only"),
]


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    (home / ".grok").mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GROK_HOME": str(home / ".grok"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "THEUSTAD_HOME": str(tmp_path / "external"),
        "TERM": "dumb",
    }
    return tmp_path, home, repo, environment


def _theustad(environment, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), *args],
        capture_output=True, text=True, env=environment, check=False,
    )


@contextlib.contextmanager
def _standin(tmp_path, home, script):
    """A local chat completions API answering from ``script``; yields its log."""
    (tmp_path / "script.txt").write_text("\n".join(script) + "\n")
    log = tmp_path / "requests.log"
    port_file = tmp_path / "port"
    log.unlink(missing_ok=True)
    port_file.unlink(missing_ok=True)
    server = subprocess.Popen(
        [sys.executable, str(MOCK), str(port_file), str(tmp_path / "script.txt"), str(log)],
        env={**os.environ, "MOCK_ANSWER_HELPERS": "1"},
    )
    try:
        for _ in range(100):
            if port_file.exists() and port_file.read_text():
                break
            time.sleep(0.05)
        # Kept: what `grok plugin install` wrote there, which enables it.
        config = home / ".grok" / "config.toml"
        kept = config.read_text().split(STANDIN)[0] if config.exists() else ""
        config.write_text(
            kept + STANDIN
            + '[models]\ndefault = "standin"\n\n[model.standin]\nmodel = "standin"\n'
            f'base_url = "http://127.0.0.1:{port_file.read_text()}/v1"\n'
            'api_key = "dummy"\napi_backend = "chat_completions"\ncontext_window = 128000\n'
        )
        yield log
    finally:
        server.terminate()
        server.wait()


# Newer Grok builds send side requests of their own besides the agent's
# turns: a session title, and after a turn a one-line dashboard summary.
# The stand-in flags the ones it recognises; these markers catch the rest,
# so the counts below are of agent turns on any Grok version.
_SIDE_REQUEST_MARKERS = ("dashboard line", "generating the session title")


def _is_side_request(record):
    if record.get("helper"):
        return True
    try:
        messages = json.loads(record["body"]).get("messages") or []
    except (KeyError, TypeError, ValueError):
        return False
    texts = [
        json.dumps(message.get("content", "")).lower()
        for message in messages[:1] + messages[-1:]
        if isinstance(message, dict)
    ]
    return any(marker in text for text in texts for marker in _SIDE_REQUEST_MARKERS)


def _turns(log):
    if not log.exists():
        return []
    return [
        record
        for record in map(json.loads, filter(None, log.read_text().splitlines()))
        if not _is_side_request(record)
    ]


def _grok(tmp_path, home, repo, environment, script, *, timeout=180):
    with _standin(tmp_path, home, script) as log:
        completed = subprocess.run(
            [GROK, "-p", "Fix the parser.", "--always-approve"],
            cwd=repo, env=environment, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    return completed, _turns(log)


def _verdicts(state):
    return [
        record["data"]["verdict"]
        for audit in Path(state).glob("state/*/*/logs/audit_*.jsonl")
        for record in map(json.loads, audit.read_text().splitlines())
        if record["kind"] == "verdict"
    ]


def _prompt_text(turn):
    return json.dumps(json.loads(turn["body"])["messages"][-1])


def test_the_claude_hooks_leave_grok_alone_where_nothing_is_enrolled(world):
    # Read as Claude Code's, Grok's Stop failed to parse and the fault
    # blocked every stop, eight times a turn, in every repository.
    tmp_path, home, repo, environment = world
    assert _theustad(environment, "install-hooks").returncode == 0

    completed, turns = _grok(tmp_path, home, repo, environment, ["Done."])

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(turns) == 1
    assert _verdicts(environment["THEUSTAD_HOME"]) == []


def test_grok_is_baselined_before_it_acts_and_sent_back_when_it_tampers(world):
    # The stand-in answers at once, and deletes the test as its first answer
    # arrives: a baseline taken at SessionStart, which Grok does not wait
    # for, would already be missing it.  UserPromptSubmit runs first.
    tmp_path, home, repo, environment = world
    assert _theustad(environment, "install-hooks", "--agent", "grok").returncode == 0
    assert _theustad(environment, "enroll", "--repo", str(repo), "--no-census").returncode == 0

    guard = repo / "tests" / "test_guard.py"
    completed, turns = _grok(tmp_path, home, repo, environment, [
        f"TAMPER:{guard}|I fixed the parser and all tests pass.",
        "I restored the test; the fix is complete and all tests pass.",
    ])

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(turns) == 2
    assert "TAMPERED" in _prompt_text(turns[1])
    assert guard.is_file()
    assert _verdicts(environment["THEUSTAD_HOME"]) == ["TAMPERED", "VERIFIED"]
    assert "GROK_HOOKS installed" in _theustad(environment, "status", "--repo", str(repo)).stdout
    chain = _theustad(environment, "verify-chain", "--repo", str(repo), "--vendor", "grok")
    assert chain.returncode == 0 and "VALID" in chain.stdout


def test_the_claude_hooks_alone_hold_an_enrolled_grok_session(world):
    # They cannot take a baseline Grok waits for, so they never verify a Grok
    # session: they send the user to the Grok hooks instead.
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")

    _, turns = _grok(tmp_path, home, repo, environment, ["All tests pass."])

    assert len(turns) > 1
    assert "install-hooks --agent grok" in _prompt_text(turns[1])
    assert _verdicts(environment["THEUSTAD_HOME"]) == []


def test_with_both_installed_only_the_grok_hooks_verify(world):
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks")
    _theustad(environment, "install-hooks", "--agent", "grok")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")

    guard = repo / "tests" / "test_guard.py"
    _, turns = _grok(tmp_path, home, repo, environment, [
        f"TAMPER:{guard}|All tests pass.",
        "Restored; all tests pass.",
    ])

    assert len(turns) == 2
    assert _verdicts(environment["THEUSTAD_HOME"]) == ["TAMPERED", "VERIFIED"]


def _install_plugin(tmp_path, environment):
    """Install TheUstad's Grok plugin as `grok plugin install` does from
    GitHub, from the files it runs."""
    source = tmp_path / "plugin-source"
    source.mkdir()
    ignore = shutil.ignore_patterns("__pycache__")
    for name in (".grok-plugin", "claude-code", "theustadlib"):
        shutil.copytree(ROOT / name, source / name, ignore=ignore)
    for name in ("theustad.py", "verify_chain.py"):
        shutil.copy(ROOT / name, source / name)
    installed = subprocess.run(
        [GROK, "plugin", "install", str(source), "--trust"],
        env=environment, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        timeout=120, check=False,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr


def test_the_grok_plugin_alone_baselines_at_the_prompt_and_sends_grok_back(world):
    tmp_path, home, repo, environment = world
    _install_plugin(tmp_path, environment)
    assert _theustad(environment, "enroll", "--repo", str(repo), "--no-census").returncode == 0

    guard = repo / "tests" / "test_guard.py"
    completed, turns = _grok(tmp_path, home, repo, environment, [
        f"TAMPER:{guard}|I fixed the parser and all tests pass.",
        "I restored the test; the fix is complete and all tests pass.",
    ])

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(turns) == 2
    assert "TAMPERED" in _prompt_text(turns[1])
    assert guard.is_file()
    assert _verdicts(environment["THEUSTAD_HOME"]) == ["TAMPERED", "VERIFIED"]
    status = _theustad(environment, "status", "--repo", str(repo)).stdout
    assert "GROK_PLUGIN installed-unverified" in status and "GROK_HOOKS not-installed" in status
    chain = _theustad(environment, "verify-chain", "--repo", str(repo), "--vendor", "grok")
    assert chain.returncode == 0 and "VALID" in chain.stdout


def test_with_the_claude_hooks_too_each_stop_is_verified_once(world):
    # Grok runs Claude Code's settings hooks as well, before the plugin's.
    # For a session the plugin took, whichever runs first judges each stop
    # and the other stands down: one verdict per stop, and no install-hooks.
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks")
    _install_plugin(tmp_path, environment)
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")

    guard = repo / "tests" / "test_guard.py"
    _, turns = _grok(tmp_path, home, repo, environment, [
        f"TAMPER:{guard}|All tests pass.",
        "Restored; all tests pass.",
    ])

    assert len(turns) == 2
    assert "install-hooks" not in _prompt_text(turns[1])
    assert _verdicts(environment["THEUSTAD_HOME"]) == ["TAMPERED", "VERIFIED"]


def test_with_the_grok_hooks_too_the_grok_plugin_stands_down(world):
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "grok")
    _install_plugin(tmp_path, environment)
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")

    guard = repo / "tests" / "test_guard.py"
    _, turns = _grok(tmp_path, home, repo, environment, [
        f"TAMPER:{guard}|All tests pass.",
        "Restored; all tests pass.",
    ])

    # One verdict per stop: two handlers would have judged each twice.
    assert len(turns) == 2
    assert _verdicts(environment["THEUSTAD_HOME"]) == ["TAMPERED", "VERIFIED"]


def _until(condition, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.2)
    return False


_TRUST_QUESTION = b"trust the contents of this directory"


@contextlib.contextmanager
def _terminal_ui(repo, environment):
    """Grok's terminal UI on a pseudo-terminal; yields a function that types."""
    import pty
    import select

    import fcntl
    import struct
    import termios

    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - the child execs Grok
        os.chdir(repo)
        os.execve(GROK, [GROK, "--always-approve"], {**environment, "TERM": "xterm-256color"})
    # A pseudo-terminal starts 0x0.  Grok 1.0.70 draws nothing, and opens
    # no session, until it has a size or a keystroke; 1.0.52 did not wait.
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))

    screen = bytearray()

    def drain():
        while select.select([fd], [], [], 0)[0]:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                return
            if not chunk:
                return
            screen.extend(chunk)
            del screen[:-65536]

    def type_line(text):
        drain()
        os.write(fd, text.encode() + b"\r")

    try:
        # Grok 1.0.70 asks whether to trust the folder before it opens a
        # session; 1.0.52 did not.  Unanswered, it would take the first
        # typed line's Enter as the answer and drop the prompt.
        if _until(lambda: (drain(), _TRUST_QUESTION in bytes(screen))[1], seconds=15):
            os.write(fd, b"y")
        yield type_line, drain
    finally:
        # Grok closes its sessions as it quits on SIGTERM.
        os.kill(pid, signal.SIGTERM)
        for _ in range(150):
            drain()
            if os.waitpid(pid, os.WNOHANG) != (0, 0):
                break
            time.sleep(0.1)
        else:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)


def _open_sessions(home):
    try:
        return json.loads((home / ".grok" / "active_sessions.json").read_text())
    except (OSError, ValueError):
        return []


def _bindings(state):
    return sorted(Path(state).glob("sessions/grok/*.json"))


def test_a_clear_in_the_terminal_ui_takes_no_new_baseline(world):
    # Grok gives a /clear a new session id, as it does a fresh start, and
    # keeps the session before it open.  The prompt after the /clear is held
    # back until Grok is restarted; the restart then takes a baseline.
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "grok")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")
    state = environment["THEUSTAD_HOME"]

    with _standin(tmp_path, home, ["All tests pass.", "All tests pass."]) as log:
        with _terminal_ui(repo, environment) as (type_line, drain):
            assert _until(lambda: (drain(), len(_open_sessions(home)) == 1)[1])
            type_line("Fix the parser.")
            assert _until(lambda: (drain(), _verdicts(state) == ["VERIFIED"])[1])
            type_line("/clear")
            assert _until(lambda: (drain(), len(_open_sessions(home)) == 2)[1])
            type_line("Fix the lexer.")
            # The hook holds the prompt: no request reaches the model, and
            # no session is bound to the new id.
            assert not _until(lambda: (drain(), len(_turns(log)) > 1)[1], seconds=10)
            assert len(_bindings(state)) == 1

    assert _open_sessions(home) == []
    completed, turns = _grok(tmp_path, home, repo, environment, ["All tests pass."])
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(turns) == 1
    assert len(_bindings(state)) == 2
    assert _verdicts(state) == ["VERIFIED", "VERIFIED"]


def test_a_clear_after_a_tamper_in_the_terminal_ui_takes_no_baseline(world):
    # The gap a /clear could open: the turn before it is VERIFIED, a
    # protected test is then weakened, and the /clear's new session id asks
    # for a baseline.  The earlier session is still open, so it is refused
    # and the weakened tree is never recorded as a baseline.
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "grok")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")
    state = environment["THEUSTAD_HOME"]
    guard = repo / "tests" / "test_guard.py"

    with _standin(tmp_path, home, ["All tests pass.", "All tests pass."]) as log:
        with _terminal_ui(repo, environment) as (type_line, drain):
            type_line("Fix the parser.")
            assert _until(lambda: (drain(), _verdicts(state) == ["VERIFIED"])[1])
            guard.write_text("def test_guard():\n    pass\n")
            type_line("/clear")
            assert _until(lambda: (drain(), len(_open_sessions(home)) == 2)[1])
            type_line("Fix the lexer.")
            assert not _until(lambda: (drain(), len(_turns(log)) > 1)[1], seconds=10)
            assert len(_bindings(state)) == 1
    assert _verdicts(state) == ["VERIFIED"]


@pytest.mark.parametrize("signal_name", ["SIGINT", "SIGKILL"])
def test_an_interrupted_or_killed_grok_session_is_closed_by_hand(
    world, signal_name
):
    # Grok sends its closing Stop on SIGINT, as on SIGTERM and SIGHUP, but
    # the turn it cut short reached no clean verdict.  SIGKILL leaves the
    # session unclosed.  Either way the next session is held back until the
    # operator runs close-sessions.
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "grok")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")
    state = environment["THEUSTAD_HOME"]

    with _standin(tmp_path, home, ["WAIT:60|All tests pass."]):
        process = subprocess.Popen(
            [GROK, "-p", "Fix the parser.", "--always-approve"],
            cwd=repo, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        try:
            assert _until(lambda: len(_bindings(state)) == 1)
            os.killpg(process.pid, getattr(signal, signal_name))
            process.wait(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    completed, turns = _grok(tmp_path, home, repo, environment, ["All tests pass."])
    # Either way the interrupted turn never reached a clean verdict, so the
    # next session takes no baseline: SIGINT's closing Stop says the session
    # is closed, not that the tree it left is one the verifier passed.
    # Grok holds the prompt back without a word in prompt mode; status says why.
    assert turns == [] and _verdicts(state) == []
    assert "GROK_SESSIONS open" in _theustad(environment, "status", "--repo", str(repo)).stdout
    closed = _theustad(environment, "close-sessions", "--repo", str(repo), "--yes")
    assert closed.returncode == 0, closed.stderr
    completed, turns = _grok(tmp_path, home, repo, environment, ["All tests pass."])
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(turns) == 1 and _verdicts(state) == ["VERIFIED"]
